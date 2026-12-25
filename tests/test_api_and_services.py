"""Comprehensive SRS verification tests for API, validation, analytics, alerts, backup, and simulator."""

from __future__ import annotations

import csv
import io
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.database import (
    create_backup,
    daily_backup_exists_for_date,
    get_connection,
    init_db,
    restore_backup,
)
from app.main import create_app
from app.services.auth import create_initial_admin
from simulator.generate import generate_scenario
from simulator.replay import transform_for_replay


@pytest.fixture()
def test_ctx(tmp_path: Path):
    settings = Settings()
    settings.db_path = tmp_path / "test_biogas.db"
    settings.backup_dir = tmp_path / "backups"
    settings.device_keys = {"DIG-01": "key-dig01", "SIM-01": "key-sim01"}
    settings.auth_secret = "test-only-signing-secret-0123456789abcdef"
    settings.daily_backup_enabled = False
    settings.internet_check_enabled = False
    settings.esp32_poll_enabled = False

    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        create_initial_admin(conn, "Test Admin", "admin@test.local", "AdminPass123")
    finally:
        conn.close()

    app = create_app(settings)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": "admin@test.local", "password": "AdminPass123"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        yield client, settings, headers


def _reading(seq: int, **overrides):
    base = {
        "device_id": "DIG-01",
        "fw_version": "1.0.0",
        "seq": seq,
        "ts": "2026-12-05T09:30:00Z",
        "ts_source": "ntp",
        "uptime_s": 1000 + seq * 300,
        "data_source": "real",
        "reactor_temp": 33.4,
        "mq4_mv": 1480.0,
        "mq135_mv": 920.0,
        "status": 0,
    }
    base.update(overrides)
    return base


def test_auth_and_validation_error_codes(test_ctx):
    client, settings, admin_headers = test_ctx

    # 1. Missing or wrong API key -> 401 E_AUTH
    r = client.post("/api/v1/readings", json=_reading(1))
    assert r.status_code == 401
    assert r.json()["reason_code"] == "E_AUTH"

    r = client.post("/api/v1/readings", json=_reading(1), headers={"X-API-Key": "wrong"})
    assert r.status_code == 401
    assert r.json()["reason_code"] == "E_AUTH"

    # 2. Invalid data_source -> 400 E_SOURCE
    r = client.post(
        "/api/v1/readings",
        json=_reading(1, data_source="manual"),
        headers={"X-API-Key": "key-dig01"},
    )
    assert r.status_code == 400
    assert r.json()["reason_code"] == "E_SOURCE"

    # 3. Hard range violation -> 400 E_RANGE
    r = client.post(
        "/api/v1/readings",
        json=_reading(2, reactor_temp=125.0),
        headers={"X-API-Key": "key-dig01"},
    )
    assert r.status_code == 400
    assert r.json()["reason_code"] == "E_RANGE"

    # 4. Unit mismatch -> 400 E_UNIT
    r = client.post(
        "/api/v1/readings",
        json=_reading(3, units={"reactor_temp": "degF"}),
        headers={"X-API-Key": "key-dig01"},
    )
    assert r.status_code == 400
    assert r.json()["reason_code"] == "E_UNIT"

    # 5. Invalid timestamp -> 400 E_TS
    r = client.post(
        "/api/v1/readings",
        json=_reading(4, ts="2026-12-05 09:30:00"),  # missing UTC timezone
        headers={"X-API-Key": "key-dig01"},
    )
    assert r.status_code == 400
    assert r.json()["reason_code"] == "E_TS"

    # 6. Missing required field -> 400 E_SCHEMA
    bad = _reading(5)
    del bad["fw_version"]
    r = client.post("/api/v1/readings", json=bad, headers={"X-API-Key": "key-dig01"})
    assert r.status_code == 400
    assert r.json()["reason_code"] == "E_SCHEMA"

    # Rejected messages persisted & invalid_data alert triggered (>= 3 in 1h)
    rej = client.get("/api/v1/rejected", headers=admin_headers).json()["rejected_messages"]
    assert len(rej) == 5
    alerts = client.get("/api/v1/alerts?data_source=real", headers=admin_headers).json()["alerts"]
    assert any(a["alert_type"] == "invalid_data" and a["status"] == "active" for a in alerts)


def test_duplicate_idempotency_and_unsynced_ts_fallback(test_ctx):
    client, _, admin_headers = test_ctx

    # Unsynchronized timestamp fallback
    payload = _reading(10, ts=None, ts_source="unsynchronized", status=4)
    r1 = client.post("/api/v1/readings", json=payload, headers={"X-API-Key": "key-dig01"})
    assert r1.status_code == 200
    assert r1.json()["accepted"] == 1

    # Duplicate resend -> 200 acknowledged without duplicate row
    r2 = client.post("/api/v1/readings", json=payload, headers={"X-API-Key": "key-dig01"})
    assert r2.status_code == 200
    assert r2.json()["duplicates"] == 1
    assert r2.json()["accepted"] == 0

    hist = client.get("/api/v1/readings/history?data_source=real", headers=admin_headers).json()
    assert hist["count"] == 1
    row = hist["readings"][0]
    assert row["ts"] is None
    assert row["ts_source"] == "unsynchronized"
    assert row["received_at"] == row["effective_ts"]


def test_mode_isolation_and_csv_export(test_ctx):
    client, _, admin_headers = test_ctx

    # Post one REAL reading and one SIMULATED reading
    assert (
        client.post(
            "/api/v1/readings",
            json=_reading(1, data_source="real", reactor_temp=33.0),
            headers={"X-API-Key": "key-dig01"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/readings",
            json=_reading(1, device_id="SIM-01", data_source="simulated", reactor_temp=49.0),
            headers={"X-API-Key": "key-sim01"},
        ).status_code
        == 200
    )

    # Trigger sensor_disconnected ONLY in simulated mode
    for seq in (2, 3, 4):
        ts = f"2026-12-05T09:{30 + seq * 5:02d}:00Z"
        r = client.post(
            "/api/v1/readings",
            json=_reading(
                seq,
                device_id="SIM-01",
                data_source="simulated",
                ts=ts,
                reactor_temp=None,
                status=1,
            ),
            headers={"X-API-Key": "key-sim01"},
        )
        assert r.status_code == 200

    real_alerts = client.get("/api/v1/alerts?data_source=real", headers=admin_headers).json()["alerts"]
    sim_alerts = client.get("/api/v1/alerts?data_source=simulated", headers=admin_headers).json()["alerts"]
    assert not any(a["alert_type"] == "sensor_disconnected" for a in real_alerts)
    assert any(a["alert_type"] == "sensor_disconnected" and a["status"] == "active" for a in sim_alerts)

    # Clear alert automatically when valid reading resumes
    client.post(
        "/api/v1/readings",
        json=_reading(5, device_id="SIM-01", data_source="simulated", ts="2026-12-05T09:55:00Z"),
        headers={"X-API-Key": "key-sim01"},
    )
    sim_alerts_after = client.get(
        "/api/v1/alerts?data_source=simulated&include_cleared=true",
        headers=admin_headers,
    ).json()["alerts"]
    disc = [a for a in sim_alerts_after if a["alert_type"] == "sensor_disconnected"]
    assert disc and disc[0]["status"] == "cleared" and disc[0]["clear_time"] is not None

    # CSV export isolates modes and includes data_source in every row
    csv_resp = client.get("/api/v1/export/csv?data_source=real", headers=admin_headers)
    assert csv_resp.status_code == 200
    rows = list(csv.reader(io.StringIO(csv_resp.text)))
    assert len(rows) == 2  # header + 1 real row
    assert rows[1][0] == "real"


def test_gap_detection_6h_trend_and_1h_roc(test_ctx):
    client, _, admin_headers = test_ctx

    # Batch send 75 readings (6h 10m at 5-min intervals) with linear +0.5 degC/h slope
    start = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
    batch = []
    for i in range(75):
        ts = (start + timedelta(minutes=5 * i)).isoformat().replace("+00:00", "Z")
        temp = 30.0 + 0.5 * (i * 5.0 / 60.0)
        batch.append(_reading(i + 1, ts=ts, reactor_temp=round(temp, 3)))

    r = client.post("/api/v1/readings", json=batch, headers={"X-API-Key": "key-dig01"})
    assert r.status_code == 200
    assert r.json()["accepted"] == 75

    cur = client.get("/api/v1/dashboard/current?data_source=real", headers=admin_headers).json()
    assert cur["temp_trend_6h"]["available"] is True
    assert abs(cur["temp_trend_6h"]["slope_c_per_hour"] - 0.5) < 0.02
    assert cur["temp_rate_of_change_1h"]["available"] is True
    assert abs(cur["temp_rate_of_change_1h"]["rate_c_per_hour"] - 0.5) < 0.05

    # Introduce a 25-minute gap and verify 1h RoC is withheld across gap
    after_gap_ts = (start + timedelta(minutes=5 * 74 + 25)).isoformat().replace("+00:00", "Z")
    r_gap = client.post(
        "/api/v1/readings",
        json=_reading(76, ts=after_gap_ts, reactor_temp=33.5),
        headers={"X-API-Key": "key-dig01"},
    )
    assert r_gap.status_code == 200

    hist = client.get("/api/v1/readings/history?data_source=real", headers=admin_headers).json()
    assert len(hist["gaps"]) == 1
    cur2 = client.get("/api/v1/dashboard/current?data_source=real", headers=admin_headers).json()
    assert cur2["temp_rate_of_change_1h"]["available"] is False


def test_manual_entries_gas_estimate_and_reports(test_ctx):
    client, _, admin_headers = test_ctx

    # Without Chemical Eng. params, daily gas estimate is unavailable
    cur0 = client.get("/api/v1/dashboard/current?data_source=real", headers=admin_headers).json()
    assert cur0["daily_gas_estimate"]["available"] is False
    assert cur0["retention_countdown"]["available"] is False

    # Record seeding, feed mass, manual temp, manual gas bag, and config
    client.post(
        "/api/v1/feed-events",
        headers=admin_headers,
        json={
            "event_type": "seeding",
            "event_time": "2026-12-01T08:00:00Z",
            "feed_mass_kg": 3.5,
            "operator": "Yordanos",
            "description": "1:1 cow dung slurry",
        },
    )
    client.put(
        "/api/v1/config",
        headers=admin_headers,
        json={
            "updated_by": "Yordanos",
            "updates": {
                "volatile_solids_fraction": 0.14,
                "specific_gas_yield_l_per_kg_vs": 300.0,
                "retention_time_days": 26.0,
                "temp_alarm_min_c": 28.0,
                "temp_alarm_max_c": 38.0,
            },
        },
    )
    client.post(
        "/api/v1/manual-readings",
        headers=admin_headers,
        json={
            "recorded_at": "2026-12-05T09:30:00Z",
            "reading_type": "gas_bag_volume",
            "value": 8.4,
            "operator": "Tsion",
            "notes": "Measured using water displacement",
        },
    )
    client.post(
        "/api/v1/manual-readings",
        headers=admin_headers,
        json={
            "recorded_at": "2026-12-05T09:31:00Z",
            "reading_type": "manual_temp",
            "value": 33.1,
            "operator": "Eyuel",
        },
    )
    client.post(
        "/api/v1/readings",
        json=_reading(1, ts="2026-12-05T09:30:00Z", reactor_temp=33.4),
        headers={"X-API-Key": "key-dig01"},
    )

    cur1 = client.get("/api/v1/dashboard/current?data_source=real", headers=admin_headers).json()
    assert cur1["daily_gas_estimate"]["available"] is True
    assert cur1["daily_gas_estimate"]["label"] == "ESTIMATE"
    assert cur1["manual_gas_bag"]["value"] == 8.4
    assert cur1["retention_countdown"]["available"] is True

    rep = client.get(
        "/api/v1/reports/test-run?data_source=real&start=2026-12-05T00:00:00Z&end=2026-12-06T00:00:00Z",
        headers=admin_headers,
    ).json()
    assert len(rep["manual_vs_sensor_temperature"]) == 1
    assert rep["manual_vs_sensor_temperature"][0]["delta_c"] == -0.3


def test_backup_and_restore(test_ctx):
    client, settings, admin_headers = test_ctx
    client.post(
        "/api/v1/readings",
        json=_reading(1, reactor_temp=32.9),
        headers={"X-API-Key": "key-dig01"},
    )
    b_path = create_backup(settings.db_path, settings.backup_dir, tag="pre_demo")
    assert b_path.is_file()

    # Mutate live DB after backup
    client.post(
        "/api/v1/readings",
        json=_reading(2, reactor_temp=34.1),
        headers={"X-API-Key": "key-dig01"},
    )
    assert client.get("/api/v1/readings/history?data_source=real", headers=admin_headers).json()["count"] == 2

    # Restore backup and verify count reverts cleanly to 1
    restore_backup(b_path, settings.db_path)
    assert client.get("/api/v1/readings/history?data_source=real", headers=admin_headers).json()["count"] == 1


def test_simulator_and_replay_helpers(test_ctx):
    client, _, admin_headers = test_ctx
    start_dt = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    sim_msgs = generate_scenario("warmup", "SIM-01", 3, 100, start_dt)
    assert all(m["data_source"] == "simulated" and m["status"] == 32 for m in sim_msgs)

    r = client.post("/api/v1/readings", json=sim_msgs, headers={"X-API-Key": "key-sim01"})
    assert r.status_code == 200
    assert r.json()["accepted"] == 3

    cur = client.get("/api/v1/dashboard/current?data_source=simulated", headers=admin_headers).json()
    assert cur["gas_warming_up"] is True

    # Replay keeps original ts and forces data_source='replay'
    sample_file = BACKEND_DIR / "simulator" / "scenarios" / "sample_replay.jsonl"
    replay_msgs = [
        transform_for_replay(json.loads(line))
        for line in sample_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(m["data_source"] == "replay" for m in replay_msgs)
    assert replay_msgs[0]["ts"] == "2026-12-05T08:00:00Z"

    r2 = client.post("/api/v1/readings", json=replay_msgs, headers={"X-API-Key": "key-sim01"})
    assert r2.status_code == 200
    assert r2.json()["accepted"] == 4


def test_frontend_dashboard_served(test_ctx):
    client, _, _ = test_ctx
    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert '<div id="root"></div>' in html_resp.text

    # Verify CORS header when frontend runs on a separate local port
    cors_resp = client.get("/api/v1/health", headers={"Origin": "http://localhost:3000"})
    assert cors_resp.status_code == 200
    assert cors_resp.headers.get("access-control-allow-origin") == "http://localhost:3000"

    # Local development mode keeps /docs, /redoc, and /openapi.json enabled
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_esp32_dig01_hardware_payload_compatibility(test_ctx):
    """Verify exact JSON shapes emitted by firmware/src/main.cpp ingest and render cleanly."""
    client, _, admin_headers = test_ctx

    # 1. Cold-boot ESP32 payload: NTP unsynced (4) + restarted (16) + warming up (32) = status 52
    boot_payload = {
        "device_id": "DIG-01",
        "fw_version": "1.0.0",
        "seq": 1,
        "ts": None,
        "ts_source": "unsynchronized",
        "uptime_s": 300,
        "data_source": "real",
        "reactor_temp": 32.15,
        "mq4_mv": None,
        "mq135_mv": None,
        "status": 52,
    }
    r1 = client.post("/api/v1/readings", json=boot_payload, headers={"X-API-Key": "key-dig01"})
    assert r1.status_code == 200
    assert r1.json()["accepted"] == 1

    cur1 = client.get(
        "/api/v1/dashboard/current?data_source=real&device_id=DIG-01",
        headers=admin_headers,
    ).json()
    assert cur1["has_messages"] is True
    assert cur1["offline"] is False
    assert cur1["gas_warming_up"] is True
    assert cur1["led_state"] == "WARNING"
    assert cur1["latest_reading"]["reactor_temp"] == 32.15

    # 2. Normal NTP-synced operating payload after warm-up (chronologically after boot message)
    live_ts = (
        (datetime.now(timezone.utc) + timedelta(minutes=5))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    live_payload = {
        "device_id": "DIG-01",
        "fw_version": "1.0.0",
        "seq": 2,
        "ts": live_ts,
        "ts_source": "ntp",
        "uptime_s": 173100,
        "data_source": "real",
        "reactor_temp": 33.42,
        "mq4_mv": 1480.0,
        "mq135_mv": 920.0,
        "status": 0,
    }
    r2 = client.post("/api/v1/readings", json=live_payload, headers={"X-API-Key": "key-dig01"})
    assert r2.status_code == 200

    cur2 = client.get(
        "/api/v1/dashboard/current?data_source=real&device_id=DIG-01",
        headers=admin_headers,
    ).json()
    assert cur2["gas_warming_up"] is False
    assert cur2["led_state"] == "NORMAL"
    assert cur2["latest_reading"]["mq4_mv"] == 1480.0
    assert cur2["latest_reading"]["mq135_mv"] == 920.0


def test_production_root_health_cors_and_backup_retention(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PORT", "10000")
    monkeypatch.delenv("BIOGAS_PORT", raising=False)
    monkeypatch.setenv("FRONTEND_DIST_DIR", "")
    monkeypatch.setenv(
        "BIOGAS_CORS_ORIGINS",
        "*,https://biogas-frontend.vercel.app,http://localhost:3000",
    )
    monkeypatch.setenv("BIOGAS_MAX_BACKUPS", "2")

    settings = Settings()
    settings.db_path = tmp_path / "render_persist" / "biogas.db"
    settings.backup_dir = tmp_path / "render_persist" / "backups"
    settings.device_keys = {"DIG-01": "prod-key"}
    settings.daily_backup_enabled = False
    settings.internet_check_enabled = False
    settings.esp32_poll_enabled = False

    assert settings.port == 10000
    assert settings.reload is False
    assert settings.frontend_dist_dir is None
    assert "*" not in settings.cors_origins
    assert "https://biogas-frontend.vercel.app" in settings.cors_origins

    init_db(settings.db_path)
    app = create_app(settings)
    with TestClient(app) as client:
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.json()["status"] == "ok"

        # Production mode disables interactive API documentation routes
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        health_resp = client.get(
            "/api/v1/health",
            headers={"Origin": "https://biogas-frontend.vercel.app"},
        )
        assert health_resp.status_code == 200
        assert (
            health_resp.headers.get("access-control-allow-origin")
            == "https://biogas-frontend.vercel.app"
        )
        assert health_resp.headers.get("access-control-allow-credentials") != "true"

    # Backup retention keeps newest 2 in temp dir and skips duplicate daily date detection
    today_compact = datetime.now(timezone.utc).strftime("%Y%m%d")
    for idx in range(3):
        b = create_backup(
            settings.db_path,
            settings.backup_dir,
            tag=f"daily" if idx == 0 else f"manual{idx}",
            max_backups=settings.max_backups,
        )
        assert b.is_file()
    assert len(list(settings.backup_dir.glob("*.db"))) == 2
    assert isinstance(daily_backup_exists_for_date(settings.backup_dir, today_compact), bool)
