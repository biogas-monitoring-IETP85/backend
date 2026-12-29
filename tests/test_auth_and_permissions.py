"""Authentication, Viewer registration, Admin setup, and RBAC permission tests."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings
from app.database import get_connection, init_db
from app.main import create_app
from app.services import auth as auth_service
from app.services.auth import bootstrap_initial_admin, create_initial_admin, verify_password


@pytest.fixture()
def auth_ctx(tmp_path: Path):
    settings = Settings()
    settings.db_path = tmp_path / "auth_test.db"
    settings.backup_dir = tmp_path / "backups"
    settings.device_keys = {"DIG-01": "key-dig01", "SIM-01": "key-sim01"}
    settings.auth_secret = "unit-test-signing-secret-0123456789abcdef"
    settings.daily_backup_enabled = False
    settings.internet_check_enabled = False
    settings.esp32_poll_enabled = False

    init_db(settings.db_path)
    app = create_app(settings)
    with TestClient(app) as client:
        yield client, settings


def test_viewer_registration_duplicate_rejection_and_role_enforcement(auth_ctx):
    client, settings = auth_ctx

    # 1. Public registration creates a Viewer account (even if role='admin' is injected)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Viewer Student",
            "email": "Viewer@AASTU.edu.et",
            "password": "Password123",
            "confirm_password": "Password123",
            "role": "admin",
        },
    )
    assert reg.status_code == 201
    user = reg.json()["user"]
    assert user["email"] == "viewer@aastu.edu.et"
    assert user["role"] == "viewer"
    assert "password_hash" not in user

    # 2. Password stored as salted scrypt hash, never plaintext
    conn = get_connection(settings.db_path)
    try:
        row = conn.execute(
            "SELECT password_hash, role FROM users WHERE email = ?",
            ("viewer@aastu.edu.et",),
        ).fetchone()
        assert row is not None
        assert row["password_hash"].startswith("scrypt$")
        assert "Password123" not in row["password_hash"]
        assert row["role"] == "viewer"
    finally:
        conn.close()

    # 3. Duplicate email rejected
    dup = client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Duplicate User",
            "email": "viewer@aastu.edu.et",
            "password": "Password123",
            "confirm_password": "Password123",
        },
    )
    assert dup.status_code == 409


def test_login_logout_and_unauthenticated_rejection(auth_ctx):
    client, _ = auth_ctx
    client.post(
        "/api/v1/auth/register",
        json={
            "full_name": "Viewer One",
            "email": "v1@aastu.edu.et",
            "password": "Password123",
            "confirm_password": "Password123",
        },
    )

    # Unauthenticated protected GET/POST/PUT routes return 401
    for method, url in (
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/dashboard/current"),
        ("GET", "/api/v1/readings/history"),
        ("GET", "/api/v1/alerts"),
        ("GET", "/api/v1/reports/summary"),
        ("GET", "/api/v1/export/csv"),
        ("GET", "/api/v1/backups"),
        ("PUT", "/api/v1/config"),
        ("POST", "/api/v1/feed-events"),
        ("POST", "/api/v1/manual-readings"),
        ("POST", "/api/v1/backups"),
        ("POST", "/api/v1/backups/restore?filename=x.db"),
    ):
        assert client.request(method, url).status_code == 401

    # Wrong password -> 401
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "v1@aastu.edu.et", "password": "WrongPassword1"},
    )
    assert bad_login.status_code == 401

    # Valid login -> 200 + token works on /auth/me
    ok_login = client.post(
        "/api/v1/auth/login",
        json={"email": "v1@aastu.edu.et", "password": "Password123"},
    )
    assert ok_login.status_code == 200
    token = ok_login.json()["access_token"]
    assert ok_login.json()["user"]["role"] == "viewer"
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200

    # Logout revokes token -> subsequent requests rejected with 401
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401
    assert client.get("/api/v1/dashboard/current", headers=headers).status_code == 401


def test_viewer_and_admin_rbac_and_initial_admin_uniqueness(auth_ctx):
    client, settings = auth_ctx

    # Create initial Admin once; duplicate initial Admin blocked
    conn = get_connection(settings.db_path)
    try:
        admin = create_initial_admin(conn, "Lab Lead", "admin@aastu.edu.et", "AdminPass123")
        assert admin["role"] == "admin"
        with pytest.raises(RuntimeError):
            create_initial_admin(conn, "Second Admin", "admin2@aastu.edu.et", "AdminPass123")
    finally:
        conn.close()

    # Register Viewer
    assert (
        client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Viewer Two",
                "email": "v2@aastu.edu.et",
                "password": "ViewerPass123",
                "confirm_password": "ViewerPass123",
            },
        ).status_code
        == 201
    )

    viewer_token = client.post(
        "/api/v1/auth/login",
        json={"email": "v2@aastu.edu.et", "password": "ViewerPass123"},
    ).json()["access_token"]
    viewer_headers = {"Authorization": f"Bearer {viewer_token}"}

    admin_token = client.post(
        "/api/v1/auth/login",
        json={"email": "admin@aastu.edu.et", "password": "AdminPass123"},
    ).json()["access_token"]
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    # ESP32 device ingestion stays independent (no user token required, X-API-Key enforced)
    dev_resp = client.post(
        "/api/v1/readings",
        json={
            "device_id": "DIG-01",
            "fw_version": "1.0.0",
            "seq": 1,
            "ts": "2026-12-24T05:00:00Z",
            "ts_source": "ntp",
            "uptime_s": 120,
            "data_source": "real",
            "reactor_temp": 33.8,
            "mq4_mv": 1410.0,
            "mq135_mv": 890.0,
            "status": 0,
        },
        headers={"X-API-Key": "key-dig01"},
    )
    assert dev_resp.status_code == 200

    # Viewer CAN read dashboard, history, alerts, reports, CSV export
    for read_url in (
        "/api/v1/dashboard/current?data_source=real",
        "/api/v1/readings/history?data_source=real",
        "/api/v1/alerts?data_source=real",
        "/api/v1/feed-events",
        "/api/v1/manual-readings",
        "/api/v1/config",
        "/api/v1/reports/summary?data_source=real&period=daily",
        "/api/v1/reports/test-run?data_source=real",
        "/api/v1/export/csv?data_source=real",
    ):
        assert client.get(read_url, headers=viewer_headers).status_code == 200

    # Viewer CANNOT call Admin/write/backup/restore/rejected routes -> 403 Forbidden
    for method, url, body in (
        ("PUT", "/api/v1/config", {"updated_by": "v2", "updates": {"stage_duration_days": 20}}),
        ("POST", "/api/v1/feed-events", {"event_type": "feeding", "operator": "v2"}),
        ("POST", "/api/v1/manual-readings", {"reading_type": "daily_log", "operator": "v2"}),
        ("GET", "/api/v1/backups", None),
        ("POST", "/api/v1/backups", None),
        ("POST", "/api/v1/backups/restore?filename=missing.db", None),
        ("GET", "/api/v1/rejected", None),
    ):
        r = client.request(method, url, json=body, headers=viewer_headers) if body else client.request(method, url, headers=viewer_headers)
        assert r.status_code == 403

    # Admin CAN perform configuration, feed events, manual readings, and backups
    assert (
        client.put(
            "/api/v1/config",
            headers=admin_headers,
            json={"updated_by": "admin@aastu.edu.et", "updates": {"temp_alarm_min_c": 29.0}},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/feed-events",
            headers=admin_headers,
            json={"event_type": "feeding", "feed_mass_kg": 1.5, "operator": "admin"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/manual-readings",
            headers=admin_headers,
            json={"reading_type": "gas_bag_volume", "value": 9.2, "operator": "admin"},
        ).status_code
        == 201
    )
    b_res = client.post("/api/v1/backups?tag=pre_demo", headers=admin_headers)
    assert b_res.status_code == 200
    b_name = b_res.json()["backup_file"]
    assert client.get("/api/v1/backups", headers=admin_headers).status_code == 200
    assert (
        client.post(f"/api/v1/backups/restore?filename={b_name}", headers=admin_headers).status_code
        == 200
    )


def test_expired_token_rejected_with_401(auth_ctx, monkeypatch):
    client, _ = auth_ctx
    assert (
        client.post(
            "/api/v1/auth/register",
            json={
                "full_name": "Expiry Test Viewer",
                "email": "expiry@aastu.edu.et",
                "password": "Password123",
                "confirm_password": "Password123",
            },
        ).status_code
        == 201
    )

    t0 = 1_798_000_000
    monkeypatch.setattr(auth_service.time, "time", lambda: t0)
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "expiry@aastu.edu.et", "password": "Password123"},
    )
    assert login_resp.status_code == 200
    expired_token = login_resp.json()["access_token"]
    old_headers = {"Authorization": f"Bearer {expired_token}"}

    # Valid before 24-hour expiration
    assert client.get("/api/v1/auth/me", headers=old_headers).status_code == 200

    # Advance clock past 24 hours -> expired token must be rejected with 401 Unauthorized
    monkeypatch.setattr(auth_service.time, "time", lambda: t0 + 24 * 3600 + 1)
    me_expired = client.get("/api/v1/auth/me", headers=old_headers)
    assert me_expired.status_code == 401
    dash_expired = client.get("/api/v1/dashboard/current", headers=old_headers)
    assert dash_expired.status_code == 401

    # Fresh login at current time still issues a working token
    fresh_login = client.post(
        "/api/v1/auth/login",
        json={"email": "expiry@aastu.edu.et", "password": "Password123"},
    )
    assert fresh_login.status_code == 200
    fresh_headers = {"Authorization": f"Bearer {fresh_login.json()['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=fresh_headers).status_code == 200


def _make_bootstrap_settings(tmp_path: Path, email: str = "", password: str = "") -> Settings:
    settings = Settings()
    settings.db_path = tmp_path / "bootstrap_test.db"
    settings.backup_dir = tmp_path / "backups"
    settings.device_keys = {"DIG-01": "key-dig01"}
    settings.auth_secret = "unit-test-signing-secret-0123456789abcdef"
    settings.daily_backup_enabled = False
    settings.internet_check_enabled = False
    settings.esp32_poll_enabled = False
    settings.initial_admin_email = email
    settings.initial_admin_password = password
    return settings


def test_env_bootstrap_creates_initial_admin_with_scrypt_hash_once(tmp_path: Path, caplog):
    secret_pw = "InitialAdmin99!"
    settings = _make_bootstrap_settings(
        tmp_path,
        email="Bootstrap.Admin@AASTU.edu.et",
        password=secret_pw,
    )

    with caplog.at_level(logging.INFO, logger="biogas.auth"):
        with TestClient(create_app(settings)) as client:
            # Verify login succeeds as admin and can access admin routes
            login_resp = client.post(
                "/api/v1/auth/login",
                json={"email": "bootstrap.admin@aastu.edu.et", "password": secret_pw},
            )
            assert login_resp.status_code == 200
            body = login_resp.json()
            assert body["user"]["role"] == "admin"
            assert body["user"]["email"] == "bootstrap.admin@aastu.edu.et"

            admin_headers = {"Authorization": f"Bearer {body['access_token']}"}
            assert client.get("/api/v1/backups", headers=admin_headers).status_code == 200

            # Viewer self-registration still creates only a viewer
            v_reg = client.post(
                "/api/v1/auth/register",
                json={
                    "full_name": "Public Viewer",
                    "email": "viewer.boot@aastu.edu.et",
                    "password": "ViewerPass123",
                    "confirm_password": "ViewerPass123",
                    "role": "admin",
                },
            )
            assert v_reg.status_code == 201
            assert v_reg.json()["user"]["role"] == "viewer"

    # Stored password is a scrypt hash, never plaintext
    conn = get_connection(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT email, password_hash, role FROM users WHERE role = 'admin'"
        ).fetchall()
        assert len(rows) == 1
        stored_hash = rows[0]["password_hash"]
        assert stored_hash != secret_pw
        assert stored_hash.startswith("scrypt$")
        assert verify_password(secret_pw, stored_hash) is True
    finally:
        conn.close()

    # Repeated bootstrap / startup calls do not create duplicates or overwrite hash
    assert bootstrap_initial_admin(settings) == "already_exists"
    with TestClient(create_app(settings)):
        pass

    conn = get_connection(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT email, password_hash, role FROM users WHERE role = 'admin'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["password_hash"] == stored_hash
    finally:
        conn.close()

    assert secret_pw not in caplog.text
    assert stored_hash not in caplog.text


def test_env_bootstrap_missing_variable_skips_safely(tmp_path: Path, caplog):
    # Email only -> no admin created, safe error logged
    s_email_only = _make_bootstrap_settings(tmp_path / "e_only", email="only@aastu.edu.et", password="")
    (tmp_path / "e_only").mkdir(parents=True, exist_ok=True)
    with caplog.at_level(logging.ERROR, logger="biogas.auth"):
        with TestClient(create_app(s_email_only)):
            pass
    assert "BIOGAS_INITIAL_ADMIN_EMAIL and BIOGAS_INITIAL_ADMIN_PASSWORD" in caplog.text

    conn = get_connection(s_email_only.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] == 0
    finally:
        conn.close()

    # Password only -> no admin created, password never logged
    secret_pw = "MissingEmailPass123"
    s_pw_only = _make_bootstrap_settings(tmp_path / "p_only", email="", password=secret_pw)
    (tmp_path / "p_only").mkdir(parents=True, exist_ok=True)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="biogas.auth"):
        with TestClient(create_app(s_pw_only)):
            pass
    assert "BIOGAS_INITIAL_ADMIN_EMAIL and BIOGAS_INITIAL_ADMIN_PASSWORD" in caplog.text
    assert secret_pw not in caplog.text

    conn = get_connection(s_pw_only.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] == 0
    finally:
        conn.close()


def test_env_bootstrap_preserves_existing_admin_credentials(tmp_path: Path):
    settings = _make_bootstrap_settings(
        tmp_path,
        email="new.attacker@aastu.edu.et",
        password="OverridePassword99",
    )
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        create_initial_admin(conn, "Original Admin", "orig.admin@aastu.edu.et", "OriginalPass123")
        orig_hash = conn.execute(
            "SELECT password_hash FROM users WHERE role = 'admin'"
        ).fetchone()["password_hash"]
    finally:
        conn.close()

    # Startup with different bootstrap env vars must leave original Admin completely unchanged
    with TestClient(create_app(settings)) as client:
        assert (
            client.post(
                "/api/v1/auth/login",
                json={"email": "new.attacker@aastu.edu.et", "password": "OverridePassword99"},
            ).status_code
            == 401
        )
        orig_login = client.post(
            "/api/v1/auth/login",
            json={"email": "orig.admin@aastu.edu.et", "password": "OriginalPass123"},
        )
        assert orig_login.status_code == 200
        assert orig_login.json()["user"]["role"] == "admin"

    conn = get_connection(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT email, password_hash, role FROM users WHERE role = 'admin'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["email"] == "orig.admin@aastu.edu.et"
        assert rows[0]["password_hash"] == orig_hash
        assert rows[0]["role"] == "admin"
    finally:
        conn.close()


def test_env_bootstrap_rejects_invalid_credentials_safely(tmp_path: Path, caplog):
    # Invalid email
    s_bad_email = _make_bootstrap_settings(tmp_path / "bad_email", email="not-an-email", password="ValidPassword1")
    (tmp_path / "bad_email").mkdir(parents=True, exist_ok=True)
    with caplog.at_level(logging.ERROR, logger="biogas.auth"):
        with TestClient(create_app(s_bad_email)):
            pass
    assert "ValidPassword1" not in caplog.text
    conn = get_connection(s_bad_email.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] == 0
    finally:
        conn.close()

    # Weak password (no digit, short)
    weak_pw = "weakpw"
    s_weak_pw = _make_bootstrap_settings(tmp_path / "weak_pw", email="admin@aastu.edu.et", password=weak_pw)
    (tmp_path / "weak_pw").mkdir(parents=True, exist_ok=True)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="biogas.auth"):
        with TestClient(create_app(s_weak_pw)):
            pass
    assert weak_pw not in caplog.text
    conn = get_connection(s_weak_pw.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] == 0
    finally:
        conn.close()
