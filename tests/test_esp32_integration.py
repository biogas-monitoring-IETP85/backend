"""Tests for physical ESP32 HTTP polling, adapter mapping, SQLite migration, and device endpoints."""

from __future__ import annotations

import asyncio
import csv
import io
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings, build_esp32_data_url
from app.database import get_connection, init_db
from app.main import create_app
from app.services.auth import create_initial_admin, register_viewer_user
from app.services.esp32_poller import ESP32Poller


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    settings = Settings()
    settings.db_path = tmp_path / "esp32_test.db"
    settings.backup_dir = tmp_path / "backups"
    settings.device_keys = {"DIG-01": "key-dig01", "SIM-01": "key-sim01"}
    settings.auth_secret = "esp32-test-signing-secret-0123456789abcdef"
    settings.daily_backup_enabled = False
    settings.internet_check_enabled = False
    settings.esp32_poll_enabled = overrides.pop("esp32_poll_enabled", False)
    settings.esp32_url = overrides.pop("esp32_url", "http://192.168.1.105")
    settings.esp32_device_id = overrides.pop("esp32_device_id", "DIG-01")
    settings.esp32_poll_interval_s = overrides.pop("esp32_poll_interval_s", 60)
    settings.esp32_timeout_s = overrides.pop("esp32_timeout_s", 5.0)
    settings.initial_admin_email = ""
    settings.initial_admin_password = ""
    return settings


def _setup_users_and_headers(client: TestClient, db_path: Path) -> tuple[dict[str, str], dict[str, str]]:
    conn = get_connection(db_path)
    try:
        create_initial_admin(conn, "Admin User", "admin@aastu.edu.et", "AdminPass123")
        register_viewer_user(conn, "Viewer User", "viewer@aastu.edu.et", "ViewerPass123")
    finally:
        conn.close()

    admin_tok = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@aastu.edu.et", "password": "AdminPass123"},
    ).json()["access_token"]
    viewer_tok = client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@aastu.edu.et", "password": "ViewerPass123"},
    ).json()["access_token"]
    return (
        {"Authorization": f"Bearer {admin_tok}"},
        {"Authorization": f"Bearer {viewer_tok}"},
    )


def _mock_poller(settings: Settings, handler) -> ESP32Poller:
    transport = httpx.MockTransport(handler)
    return ESP32Poller(
        settings,
        client_factory=lambda timeout: httpx.AsyncClient(transport=transport, timeout=timeout),
    )


def test_url_normalization_avoids_duplicate_data_segment():
    assert build_esp32_data_url("http://192.168.1.105") == "http://192.168.1.105/data"
    assert build_esp32_data_url("http://192.168.1.105/") == "http://192.168.1.105/data"
    assert build_esp32_data_url("http://192.168.1.105/data") == "http://192.168.1.105/data"
    assert build_esp32_data_url("http://192.168.1.105/data/") == "http://192.168.1.105/data"


def test_backward_compatible_migration_preserves_existing_records(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id TEXT NOT NULL,
            fw_version TEXT NOT NULL,
            seq INTEGER NOT NULL,
            ts TEXT,
            received_at TEXT NOT NULL,
            effective_ts TEXT NOT NULL,
            ts_source TEXT NOT NULL,
            uptime_s INTEGER NOT NULL,
            data_source TEXT NOT NULL CHECK (data_source IN ('real', 'simulated', 'replay')),
            reactor_temp REAL,
            mq4_mv REAL,
            mq135_mv REAL,
            status INTEGER NOT NULL,
            UNIQUE(device_id, data_source, seq)
        );
        INSERT INTO readings (
            device_id, fw_version, seq, ts, received_at, effective_ts,
            ts_source, uptime_s, data_source, reactor_temp, mq4_mv, mq135_mv, status
        ) VALUES (
            'SIM-01', '1.0.0-sim', 1, '2026-12-05T09:00:00Z', '2026-12-05T09:00:01Z',
            '2026-12-05T09:00:00Z', 'ntp', 3600, 'simulated', 32.5, 1400.0, 900.0, 0
        );
        """
    )
    conn.commit()
    conn.close()

    init_db(db_path)

    conn2 = get_connection(db_path)
    try:
        cols = {r["name"] for r in conn2.execute("PRAGMA table_info(readings)").fetchall()}
        assert {"temperature_valid", "samples", "mq4_trend_percent", "mq135_trend_percent"} <= cols
        rows = conn2.execute("SELECT * FROM readings").fetchall()
        assert len(rows) == 1
        assert rows[0]["device_id"] == "SIM-01"
        assert rows[0]["mq4_mv"] == 1400.0
    finally:
        conn2.close()


def test_esp32_poll_mapping_sequence_and_restart_continuity(tmp_path: Path):
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 32.50,
                "mq4_trend_percent": 45.2,
                "mq135_trend_percent": 60.3,
                "samples": 5,
            },
        )

    settings = _make_settings(tmp_path, esp32_url="http://192.168.1.105/data")
    poller1 = _mock_poller(settings, handler)
    app1 = create_app(settings, esp32_poller=poller1)

    with TestClient(app1) as client:
        admin_h, viewer_h = _setup_users_and_headers(client, settings.db_path)

        # Viewer cannot trigger manual poll or update config
        assert client.post("/api/v1/device/poll", headers=viewer_h).status_code == 403
        assert (
            client.put(
                "/api/v1/device/config",
                headers=viewer_h,
                json={"esp32_url": "http://192.168.1.120"},
            ).status_code
            == 403
        )

        # Admin triggers two polls with identical ESP32 payload -> monotonic seq 1 and 2
        p1 = client.post("/api/v1/device/poll", headers=admin_h)
        p2 = client.post("/api/v1/device/poll", headers=admin_h)
        assert p1.status_code == 200 and p1.json()["ok"] is True
        assert p2.status_code == 200 and p2.json()["ok"] is True
        assert p1.json()["reading"]["seq"] == 1
        assert p2.json()["reading"]["seq"] == 2
        assert requested_urls == [
            "http://192.168.1.105/data",
            "http://192.168.1.105/data",
        ]

        r = p2.json()["reading"]
        assert r["data_source"] == "real"
        assert r["reactor_temp"] == 32.5
        assert r["temperature_valid"] is True
        assert r["mq4_trend_percent"] == 45.2
        assert r["mq135_trend_percent"] == 60.3
        assert r["mq4_mv"] is None
        assert r["mq135_mv"] is None
        assert r["samples"] == 5
        assert r["ts"] is None
        assert r["ts_source"] == "unsynchronized"
        assert r["effective_ts"] == r["received_at"]

        # Dashboard, history, summary report, and CSV expose ONLY actual ESP32 attributes
        dash = client.get("/api/v1/dashboard/current?data_source=real", headers=viewer_h).json()
        assert dash["has_messages"] is True
        assert dash["offline"] is False
        assert dash["led_state"] is None
        assert dash["decoded_status"] == []
        assert dash["gas_warming_up"] is False
        assert dash["config"]["temp_alarm_min_c"] == 30.0
        assert dash["config"]["temp_alarm_max_c"] == 35.0
        assert dash["latest_reading"]["mq4_trend_percent"] == 45.2

        hist = client.get("/api/v1/readings/history?data_source=real", headers=viewer_h).json()
        assert hist["count"] == 2
        assert hist["reporting_interval_s"] == 60

        summary = client.get("/api/v1/reports/summary?data_source=real&period=daily", headers=viewer_h).json()
        assert summary["gas_trend_stats"]["unit"] == "%"
        assert summary["gas_trend_stats"]["mq4_trend_percent"]["mean"] == 45.2
        assert summary["gas_trend_stats"]["mq135_trend_percent"]["mean"] == 60.3

        csv_text = client.get("/api/v1/export/csv?data_source=real", headers=viewer_h).text
        csv_rows = list(csv.reader(io.StringIO(csv_text)))
        assert "mq4_trend_percent (%)" in csv_rows[0]
        assert "mq135_trend_percent (%)" in csv_rows[0]
        assert "mq4_mv (relative_trend)" not in csv_rows[0]
        assert "mq135_mv (relative_trend)" not in csv_rows[0]
        assert len(csv_rows) == 3

        status = client.get("/api/v1/device/status", headers=viewer_h).json()
        assert status["status"] == "ONLINE"
        assert status["connected"] is True
        assert status["last_error"] is None

    # Simulate backend restart with a fresh poller & app instance on the same SQLite DB
    poller2 = _mock_poller(settings, handler)
    app2 = create_app(settings, esp32_poller=poller2)
    with TestClient(app2) as client2:
        login = client2.post(
            "/api/v1/auth/login",
            json={"email": "admin@aastu.edu.et", "password": "AdminPass123"},
        )
        admin_h2 = {"Authorization": f"Bearer {login.json()['access_token']}"}
        p3 = client2.post("/api/v1/device/poll", headers=admin_h2)
        assert p3.status_code == 200
        assert p3.json()["reading"]["seq"] == 3


def test_esp32_invalid_and_null_temperature_and_sensor_fault_alerts(tmp_path: Path):
    responses = [
        # 1. temperature_valid=false with numeric temperature_c -> stored as reactor_temp=None
        {
            "temperature_valid": False,
            "temperature_c": 85.0,
            "mq4_trend_percent": 40.0,
            "mq135_trend_percent": 50.0,
            "samples": 5,
        },
        # 2. temperature_c=null
        {
            "temperature_valid": True,
            "temperature_c": None,
            "mq4_trend_percent": 41.0,
            "mq135_trend_percent": 51.0,
            "samples": 5,
        },
        # 3. Third consecutive invalid reading -> triggers sensor_disconnected alert
        {
            "temperature_valid": False,
            "temperature_c": None,
            "mq4_trend_percent": 42.0,
            "mq135_trend_percent": 52.0,
            "samples": 5,
        },
        # 4. Valid reading -> clears sensor_disconnected alert
        {
            "temperature_valid": True,
            "temperature_c": 33.1,
            "mq4_trend_percent": 43.0,
            "mq135_trend_percent": 53.0,
            "samples": 5,
        },
    ]
    idx = {"i": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        body = responses[idx["i"]]
        idx["i"] += 1
        return httpx.Response(200, json=body)

    settings = _make_settings(tmp_path)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)

    with TestClient(app) as client:
        admin_h, _ = _setup_users_and_headers(client, settings.db_path)

        r1 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r1["temperature_valid"] is False
        assert r1["reactor_temp"] is None
        assert r1["status"] == 1

        r2 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r2["temperature_valid"] is False
        assert r2["reactor_temp"] is None

        # After 2 faults, device is still ONLINE (connected) with SENSOR_FAULT status
        st2 = client.get("/api/v1/device/status", headers=admin_h).json()
        assert st2["connected"] is True
        assert st2["connection_status"] == "ONLINE"
        assert st2["status"] == "SENSOR_FAULT"
        assert st2["sensor_fault"] is True

        # 3rd fault activates sensor_disconnected alert
        client.post("/api/v1/device/poll", headers=admin_h)
        alerts = client.get("/api/v1/alerts?data_source=real", headers=admin_h).json()["alerts"]
        assert any(a["alert_type"] == "sensor_disconnected" and a["status"] == "active" for a in alerts)
        assert not any(a["alert_type"] == "controller_offline" and a["status"] == "active" for a in alerts)

        # 4th poll recovers -> sensor_disconnected clears
        r4 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r4["temperature_valid"] is True
        assert r4["reactor_temp"] == 33.1
        st4 = client.get("/api/v1/device/status", headers=admin_h).json()
        assert st4["status"] == "ONLINE"
        assert st4["sensor_fault"] is False
        alerts_after = client.get(
            "/api/v1/alerts?data_source=real&include_cleared=true", headers=admin_h
        ).json()["alerts"]
        disc = [a for a in alerts_after if a["alert_type"] == "sensor_disconnected"]
        assert disc and disc[0]["status"] == "cleared"


def test_esp32_failures_offline_and_recovery(tmp_path: Path):
    mode = {"state": "timeout"}

    def handler(request: httpx.Request) -> httpx.Response:
        state = mode["state"]
        if state == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if state == "refused":
            raise httpx.ConnectError("connection refused", request=request)
        if state == "http500":
            return httpx.Response(500, text="internal error")
        if state == "malformed":
            return httpx.Response(200, content=b"{bad json", headers={"Content-Type": "application/json"})
        return httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 31.8,
                "mq4_trend_percent": 39.5,
                "mq135_trend_percent": 55.1,
                "samples": 5,
            },
        )

    settings = _make_settings(tmp_path)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)

    with TestClient(app) as client:
        admin_h, _ = _setup_users_and_headers(client, settings.db_path)

        # Before first reading: timeout sets OFFLINE + controller_offline (NOT sensor_disconnected)
        res_to = client.post("/api/v1/device/poll", headers=admin_h).json()
        assert res_to["ok"] is False
        assert "timed out" in res_to["error"].lower()
        st = client.get("/api/v1/device/status", headers=admin_h).json()
        assert st["status"] == "OFFLINE"
        assert st["connected"] is False

        alerts = client.get("/api/v1/alerts?data_source=real", headers=admin_h).json()["alerts"]
        off_alerts = [a for a in alerts if a["alert_type"] == "controller_offline" and a["status"] == "active"]
        assert off_alerts and "timed out" in off_alerts[0]["details"].lower()
        assert not any(a["alert_type"] == "sensor_disconnected" for a in alerts)

        # Connection refused
        mode["state"] = "refused"
        res_ref = client.post("/api/v1/device/poll", headers=admin_h).json()
        assert res_ref["ok"] is False
        assert "unable to reach" in res_ref["error"].lower()

        # HTTP 500
        mode["state"] = "http500"
        res_500 = client.post("/api/v1/device/poll", headers=admin_h).json()
        assert res_500["ok"] is False
        assert "HTTP 500" in res_500["error"]

        # Malformed JSON -> recorded in rejected_messages without crashing
        mode["state"] = "malformed"
        res_bad = client.post("/api/v1/device/poll", headers=admin_h).json()
        assert res_bad["ok"] is False
        assert "malformed" in res_bad["error"].lower()
        rej = client.get("/api/v1/rejected", headers=admin_h).json()["rejected_messages"]
        assert len(rej) == 1

        # Recovery -> ONLINE, controller_offline cleared, last_error cleared
        mode["state"] = "ok"
        res_ok = client.post("/api/v1/device/poll", headers=admin_h).json()
        assert res_ok["ok"] is True
        st_ok = client.get("/api/v1/device/status", headers=admin_h).json()
        assert st_ok["status"] == "ONLINE"
        assert st_ok["connected"] is True
        assert st_ok["last_error"] is None
        alerts_after = client.get(
            "/api/v1/alerts?data_source=real&include_cleared=true", headers=admin_h
        ).json()["alerts"]
        off = [a for a in alerts_after if a["alert_type"] == "controller_offline"]
        assert off and off[0]["status"] == "cleared"


def test_background_startup_poll_disabled_and_config_update(tmp_path: Path):
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 34.0,
                "mq4_trend_percent": 48.0,
                "mq135_trend_percent": 58.0,
                "samples": 5,
            },
        )

    # 1. When polling is disabled, startup makes zero background requests
    s_disabled = _make_settings(tmp_path / "disabled", esp32_poll_enabled=False)
    p_disabled = _mock_poller(s_disabled, handler)
    with TestClient(create_app(s_disabled, esp32_poller=p_disabled)):
        assert calls["count"] == 0

    # 2. When polling is enabled, startup executes an immediate initial poll promptly
    s_enabled = _make_settings(tmp_path / "enabled", esp32_poll_enabled=True, esp32_poll_interval_s=60)
    p_enabled = _mock_poller(s_enabled, handler)
    with TestClient(create_app(s_enabled, esp32_poller=p_enabled)) as client:
        admin_h, _ = _setup_users_and_headers(client, s_enabled.db_path)
        assert calls["count"] >= 1

        # Admin updates device config (validates URL, persists interval)
        bad_cfg = client.put(
            "/api/v1/device/config",
            headers=admin_h,
            json={"esp32_url": "ftp://invalid"},
        )
        assert bad_cfg.status_code == 400

        upd = client.put(
            "/api/v1/device/config",
            headers=admin_h,
            json={
                "esp32_url": "http://192.168.1.150/data",
                "poll_interval_seconds": 30,
                "polling_enabled": False,
            },
        )
        assert upd.status_code == 200
        cfg = upd.json()["config"]
        assert cfg["esp32_url"] == "http://192.168.1.150"
        assert cfg["data_endpoint"] == "http://192.168.1.150/data"
        assert cfg["poll_interval_seconds"] == 30
        assert cfg["polling_enabled"] is False


def test_overlapping_manual_poll_returns_409(tmp_path: Path):
    settings = _make_settings(tmp_path)
    poller = _mock_poller(
        settings,
        lambda _req: httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 32.0,
                "mq4_trend_percent": 40.0,
                "mq135_trend_percent": 50.0,
                "samples": 5,
            },
        ),
    )
    app = create_app(settings, esp32_poller=poller)

    async def _run_conflict_check():
        await poller._poll_lock.acquire()
        try:
            with TestClient(app) as client:
                admin_h, _ = _setup_users_and_headers(client, settings.db_path)
                resp = client.post("/api/v1/device/poll", headers=admin_h)
                assert resp.status_code == 409
        finally:
            poller._poll_lock.release()

    asyncio.run(_run_conflict_check())


def test_esp32_live_sensor_object_payload_schema(tmp_path: Path):
    payloads = [
        {
            "temperature": 38.50,
            "light": "green",
            "min": 15,
            "max": 40,
            "sensor1": {"name": "MQ-4 (methane)", "value": 84.5, "unit": "%", "volts": 4.22},
            "sensor2": {"name": "MQ-135 (air quality)", "value": 61.2, "unit": "%", "volts": 3.06},
        },
        {
            "temperature": None,
            "light": "red",
            "min": 15,
            "max": 40,
            "sensor1": {"name": "MQ-4 (methane)", "value": 100.0, "unit": "%", "volts": 6.29},
            "sensor2": {"name": "MQ-135 (air quality)", "value": 100.0, "unit": "%", "volts": 6.29},
        },
    ]
    idx = {"i": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        body = payloads[idx["i"]]
        idx["i"] += 1
        return httpx.Response(200, json=body)

    settings = _make_settings(tmp_path)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)
    with TestClient(app) as client:
        admin_h, _ = _setup_users_and_headers(client, settings.db_path)
        res = client.post("/api/v1/device/poll", headers=admin_h)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        r = body["reading"]
        assert r["reactor_temp"] == 38.5
        assert r["temperature_valid"] is True
        assert r["mq4_trend_percent"] == 84.5
        assert r["mq135_trend_percent"] == 61.2
        assert r["mq4_volts"] == 4.22
        assert r["mq135_volts"] == 3.06
        assert r["esp32_temp_min"] == 15.0
        assert r["esp32_temp_max"] == 40.0
        assert r["samples"] is None

        # Dashboard temperature limits automatically sync with ESP32 min/max (15-40 C)
        dash = client.get("/api/v1/dashboard/current?data_source=real", headers=admin_h).json()
        assert dash["config"]["temp_alarm_min_c"] == 15.0
        assert dash["config"]["temp_alarm_max_c"] == 40.0

        # Null temperature in live schema maps to temperature_valid=False + SENSOR_FAULT
        res2 = client.post("/api/v1/device/poll", headers=admin_h)
        r2 = res2.json()["reading"]
        assert r2["reactor_temp"] is None
        assert r2["temperature_valid"] is False
        assert r2["status"] == 1
        assert r2["mq4_volts"] == 6.29


def test_ds18b20_calibration_and_proposal_process_alerts(tmp_path: Path):
    payloads = [
        # Poll 1-3: below 25 C & saturated volts (> 5V) to test delayed_onset + gas_sensor_saturated + calibration
        {
            "temperature": 22.0,
            "light": "green",
            "min": 15,
            "max": 40,
            "sensor1": {"name": "MQ-4 (methane)", "value": 100.0, "unit": "%", "volts": 6.29},
            "sensor2": {"name": "MQ-135 (air quality)", "value": 100.0, "unit": "%", "volts": 6.29},
        },
        {
            "temperature": 22.0,
            "light": "green",
            "min": 15,
            "max": 40,
            "sensor1": {"name": "MQ-4 (methane)", "value": 100.0, "unit": "%", "volts": 6.29},
            "sensor2": {"name": "MQ-135 (air quality)", "value": 100.0, "unit": "%", "volts": 6.29},
        },
        {
            "temperature": 22.0,
            "light": "green",
            "min": 15,
            "max": 40,
            "sensor1": {"name": "MQ-4 (methane)", "value": 100.0, "unit": "%", "volts": 6.29},
            "sensor2": {"name": "MQ-135 (air quality)", "value": 100.0, "unit": "%", "volts": 6.29},
        },
    ]
    idx = {"i": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        body = payloads[min(idx["i"], len(payloads) - 1)]
        idx["i"] += 1
        return httpx.Response(200, json=body)

    settings = _make_settings(tmp_path)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)
    with TestClient(app) as client:
        admin_h, _ = _setup_users_and_headers(client, settings.db_path)

        # Unapproved calibration: raw temperature stored directly
        r1 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r1["reactor_temp"] == 22.0

        # Approve DS18B20 water-bath linear calibration: 1.05 * 22.0 + 0.5 = 23.6
        cfg_res = client.put(
            "/api/v1/config",
            headers=admin_h,
            json={
                "updated_by": "test_admin",
                "updates": {
                    "temp_cal_gain": 1.05,
                    "temp_cal_offset": 0.5,
                    "temp_cal_approved": True,
                    "seeding_date": "2025-01-01T00:00:00Z",
                    "stage_duration_days": 26,
                },
            },
        )
        assert cfg_res.status_code == 200

        r2 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r2["reactor_temp"] == 23.6

        # Third poll completes 3-consecutive window for delayed_onset (<25C), gas_sensor_saturated (>5V), and failed_startup (Day 20+)
        r3 = client.post("/api/v1/device/poll", headers=admin_h).json()["reading"]
        assert r3["reactor_temp"] == 23.6

        alerts = client.get("/api/v1/alerts?data_source=real", headers=admin_h).json()["alerts"]
        active_types = {a["alert_type"] for a in alerts if a["status"] == "active"}
        assert "delayed_onset" in active_types
        assert "gas_sensor_saturated" in active_types
        assert "failed_startup" in active_types

        # Logging positive manual gas bag clears failed_startup on next poll/alert eval
        man_res = client.post(
            "/api/v1/manual-readings",
            headers=admin_h,
            json={"reading_type": "gas_bag_volume", "value": 4.8, "operator": "Lead"},
        )
        assert man_res.status_code == 201
        alerts_after = client.get("/api/v1/alerts?data_source=real", headers=admin_h).json()["alerts"]
        active_after = {a["alert_type"] for a in alerts_after if a["status"] == "active"}
        assert "failed_startup" not in active_after


def test_in_app_demo_simulated_and_replay_controls_isolate_real_data(tmp_path: Path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 33.0,
                "mq4_trend_percent": 40.0,
                "mq135_trend_percent": 50.0,
                "samples": 5,
            },
        )

    settings = _make_settings(tmp_path)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)
    with TestClient(app) as client:
        admin_h, viewer_h = _setup_users_and_headers(client, settings.db_path)

        # Seed one REAL ESP32 reading
        assert client.post("/api/v1/device/poll", headers=admin_h).status_code == 200

        # Viewer cannot trigger demo loads
        assert (
            client.post("/api/v1/demo/simulated", headers=viewer_h, json={"scenario": "normal"}).status_code
            == 403
        )
        assert client.post("/api/v1/demo/replay", headers=viewer_h).status_code == 403

        # Admin loads simulated overheating scenario
        sim_res = client.post(
            "/api/v1/demo/simulated",
            headers=admin_h,
            json={"scenario": "out_of_range", "count": 10},
        )
        assert sim_res.status_code == 200
        assert sim_res.json()["inserted_count"] == 10
        sim_dash = client.get("/api/v1/dashboard/current?data_source=simulated", headers=admin_h).json()
        assert sim_dash["latest_reading"]["reactor_temp"] == 48.5
        assert sim_dash["latest_reading"]["mq4_trend_percent"] == 30.0
        assert sim_dash["latest_reading"]["mq4_volts"] == 1.5
        assert sim_dash["latest_reading"]["mq135_trend_percent"] == 19.0
        assert sim_dash["latest_reading"]["mq135_volts"] == 0.95

        # Admin loads replay recorded batch
        rep_res = client.post("/api/v1/demo/replay", headers=admin_h)
        assert rep_res.status_code == 200
        assert rep_res.json()["inserted_count"] >= 4
        rep_hist = client.get("/api/v1/readings/history?data_source=replay", headers=admin_h).json()
        assert len(rep_hist["readings"]) >= 4

        # Demo clear rejects 'real' and preserves REAL readings when clearing 'simulated'
        assert client.delete("/api/v1/demo/real", headers=admin_h).status_code == 422
        assert client.delete("/api/v1/demo/simulated", headers=admin_h).status_code == 200
        assert client.get("/api/v1/dashboard/current?data_source=simulated", headers=admin_h).json()["has_messages"] is False
        assert client.get("/api/v1/dashboard/current?data_source=real", headers=admin_h).json()["latest_reading"]["reactor_temp"] == 33.0


def test_enable_polling_via_put_device_config_from_disabled_state(tmp_path: Path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "temperature_valid": True,
                "temperature_c": 31.0,
                "mq4_trend_percent": 35.0,
                "mq135_trend_percent": 45.0,
                "samples": 5,
            },
        )

    settings = _make_settings(tmp_path, esp32_poll_enabled=False)
    poller = _mock_poller(settings, handler)
    app = create_app(settings, esp32_poller=poller)
    with TestClient(app) as client:
        admin_h, _ = _setup_users_and_headers(client, settings.db_path)
        res = client.put(
            "/api/v1/device/config",
            headers=admin_h,
            json={
                "esp32_url": "http://10.28.95.221",
                "device_id": "DIG-01",
                "poll_interval_seconds": 60,
                "timeout_seconds": 5,
                "polling_enabled": True,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["config"]["esp32_url"] == "http://10.28.95.221"
        assert body["config"]["polling_enabled"] is True
