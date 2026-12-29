"""FastAPI routes for device ingestion, dashboard views, manual entries, reports, and backups."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from ..config import Settings
from ..database import (
    create_backup,
    get_all_config,
    get_connection,
    restore_backup,
    update_config_values,
    utc_now_iso,
)
from ..schemas import (
    ConfigUpdateRequest,
    DataSource,
    DemoSource,
    DeviceConfigUpdateRequest,
    FeedEventCreate,
    LoginRequest,
    ManualReadingCreate,
    RegisterRequest,
    SimulatedDemoRequest,
)
from ..services.alerts import evaluate_all_devices_offline_and_invalid, update_internet_lost_alert
from ..services.demo import clear_demo_source, seed_replay_dataset, seed_simulated_scenario
from ..services.analytics import (
    STATUS_WARMING_UP,
    compute_1h_temp_rate_of_change,
    compute_6h_temp_trend,
    compute_daily_gas_estimate,
    compute_days_since_feeding,
    compute_led_state,
    compute_retention_countdown,
    decode_status_bits,
    detect_gaps,
    parse_utc,
)
from ..services.auth import (
    authenticate_user,
    check_auth_rate_limit,
    clear_auth_failures,
    create_access_token,
    get_current_auth,
    get_current_user,
    get_signing_secret,
    normalize_email,
    record_auth_failure,
    register_viewer_user,
    require_admin,
    revoke_token,
)
from ..services.esp32_poller import ESP32Poller, PollInProgressError, serialize_reading_row
from ..services.ingestion import AuthError, ingest_readings
from ..services.reports import build_summary_report, build_test_run_report, export_readings_csv
from ..services.validation import PayloadValidationError

router = APIRouter(prefix="/api/v1")


def get_db(request: Request) -> Generator[sqlite3.Connection, None, None]:
    settings: Settings = request.app.state.settings
    conn = get_connection(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _check_internet(settings: Settings) -> Optional[bool]:
    if not settings.internet_check_enabled:
        return None
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(settings.internet_check_url)
            return resp.status_code < 500
    except Exception:
        return False


@router.get("/health")
def health_check(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    internet_ok = _check_internet(settings)
    if internet_ok is not None:
        update_internet_lost_alert(conn, internet_ok)
    return {
        "status": "ok",
        "server_time_utc": utc_now_iso(),
        "internet_check_enabled": settings.internet_check_enabled,
        "internet_connected": internet_ok,
    }


@router.post("/auth/register", status_code=201)
def auth_register(
    payload: RegisterRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"register:{client_ip}"
    check_auth_rate_limit(rate_key, max_attempts=10, window_s=300)

    if payload.password != payload.confirm_password:
        record_auth_failure(rate_key)
        raise HTTPException(status_code=400, detail="Passwords do not match.")

    try:
        user = register_viewer_user(conn, payload.full_name, payload.email, payload.password)
    except LookupError as exc:
        record_auth_failure(rate_key)
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        record_auth_failure(rate_key)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {"user": user}


@router.post("/auth/login")
def auth_login(
    payload: LoginRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"login:{client_ip}:{normalize_email(payload.email)}"
    check_auth_rate_limit(rate_key, max_attempts=8, window_s=300)

    user = authenticate_user(conn, payload.email, payload.password)
    if user is None:
        record_auth_failure(rate_key)
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    clear_auth_failures(rate_key)
    token, exp = create_access_token(
        user, get_signing_secret(settings), ttl_hours=settings.session_ttl_hours
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": datetime.fromtimestamp(exp, tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "user": user,
    }


@router.post("/auth/logout")
def auth_logout(auth: dict[str, Any] = Depends(get_current_auth)) -> dict[str, str]:
    revoke_token(auth["token_payload"])
    return {"status": "ok"}


@router.get("/auth/me")
def auth_me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    return {"user": user}


@router.post("/readings")
async def post_readings(
    request: Request,
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    conn: sqlite3.Connection = Depends(get_db),
) -> JSONResponse:
    settings: Settings = request.app.state.settings
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "status": "rejected",
                "reason_code": "E_SCHEMA",
                "detail": "Malformed JSON body",
            },
        )

    try:
        result = ingest_readings(conn, settings, body, x_api_key)
        return JSONResponse(status_code=200, content=result)
    except AuthError as exc:
        return JSONResponse(
            status_code=401,
            content={"status": "unauthorized", "reason_code": "E_AUTH", "detail": str(exc)},
        )
    except PayloadValidationError as exc:
        return JSONResponse(
            status_code=400,
            content={"status": "rejected", "reason_code": exc.reason_code, "detail": exc.detail},
        )


def _offline_polled_devices(request: Request, data_source: str) -> set[str]:
    poller: Optional[ESP32Poller] = getattr(request.app.state, "esp32_poller", None)
    if (
        data_source == "real"
        and poller is not None
        and poller.polling_enabled
        and poller.connection_status == "OFFLINE"
    ):
        return {poller.device_id}
    return set()


def _effective_reporting_interval_s(
    request: Request,
    data_source: str,
    config: dict[str, Any],
    readings: Optional[list[dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> int:
    poller: Optional[ESP32Poller] = getattr(request.app.state, "esp32_poller", None)
    if data_source == "real" and poller is not None:
        has_esp32_http_rows = bool(
            readings and any(r.get("fw_version") == "esp32-http-1.0" for r in readings)
        )
        if not has_esp32_http_rows and conn is not None:
            row = conn.execute(
                "SELECT 1 FROM readings WHERE data_source = 'real' AND fw_version = 'esp32-http-1.0' LIMIT 1"
            ).fetchone()
            has_esp32_http_rows = row is not None
        if poller.polling_enabled or has_esp32_http_rows:
            return int(poller.poll_interval_seconds)
    return int(config.get("reporting_interval_s") or 300)


@router.get("/dashboard/current", dependencies=[Depends(get_current_user)])
def get_dashboard_current(
    request: Request,
    data_source: DataSource = Query(default="real"),
    device_id: Optional[str] = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    now_utc = datetime.now(timezone.utc)
    poller: Optional[ESP32Poller] = getattr(request.app.state, "esp32_poller", None)
    offline_polled = _offline_polled_devices(request, data_source)
    evaluate_all_devices_offline_and_invalid(
        conn, data_source, now_utc=now_utc, offline_devices=offline_polled
    )
    internet_ok = _check_internet(settings)
    if internet_ok is not None:
        update_internet_lost_alert(conn, internet_ok, data_source=data_source)

    config = get_all_config(conn)
    offline_mult = int(config.get("offline_intervals_threshold") or 3)

    if device_id:
        latest_row = conn.execute(
            """
            SELECT * FROM readings
            WHERE data_source = ? AND device_id = ?
            ORDER BY effective_ts DESC, seq DESC
            LIMIT 1
            """,
            (data_source, device_id),
        ).fetchone()
    else:
        latest_row = conn.execute(
            """
            SELECT * FROM readings
            WHERE data_source = ?
            ORDER BY effective_ts DESC, seq DESC
            LIMIT 1
            """,
            (data_source,),
        ).fetchone()

    latest = serialize_reading_row(latest_row)
    active_device = (
        latest["device_id"]
        if latest
        else (device_id or (poller.device_id if poller is not None else "DIG-01"))
    )

    # Fetch recent readings for 6h trend & 1h RoC
    history_rows = conn.execute(
        """
        SELECT * FROM readings
        WHERE data_source = ? AND device_id = ?
        ORDER BY effective_ts ASC, seq ASC
        """,
        (data_source, active_device),
    ).fetchall()
    history = [serialize_reading_row(r) for r in history_rows if r is not None]
    reporting_s = _effective_reporting_interval_s(request, data_source, config, history)

    offline = True
    last_message_age_s: Optional[int] = None
    if latest:
        rx_dt = parse_utc(latest["received_at"])
        last_message_age_s = max(0, int((now_utc - rx_dt).total_seconds()))
        offline = last_message_age_s > (reporting_s * offline_mult)
        if active_device in offline_polled:
            offline = True
        elif (
            data_source == "real"
            and poller is not None
            and poller.polling_enabled
            and active_device == poller.device_id
            and poller.connection_status == "ONLINE"
        ):
            offline = False

    active_alerts = [
        dict(r)
        for r in conn.execute(
            """
            SELECT * FROM alerts
            WHERE data_source = ? AND status = 'active'
            ORDER BY start_time DESC
            """,
            (data_source,),
        ).fetchall()
    ]

    has_critical_alert = any(
        a["alert_type"] in ("sensor_disconnected", "temp_out_of_range", "invalid_data")
        for a in active_alerts
    )

    is_real_esp32 = data_source == "real"
    decoded_bits = [] if is_real_esp32 else (decode_status_bits(latest["status"]) if latest else [])
    warming_up = False if is_real_esp32 else bool(latest and (latest["status"] & STATUS_WARMING_UP) != 0)
    # Physical LED on the ESP32 is driven locally (30-35 C) and not remotely measured
    led_state = (
        None
        if is_real_esp32
        else (compute_led_state(latest["status"], offline, has_critical_alert) if latest else "WARNING")
    )

    latest_feed = conn.execute(
        "SELECT * FROM feed_events ORDER BY event_time DESC, id DESC LIMIT 1"
    ).fetchone()
    latest_manual_gas = conn.execute(
        """
        SELECT * FROM manual_readings
        WHERE reading_type = 'gas_bag_volume'
        ORDER BY recorded_at DESC, id DESC
        LIMIT 1
        """
    ).fetchone()

    return {
        "data_source": data_source,
        "server_time_utc": utc_now_iso(),
        "device_id": active_device,
        "has_messages": latest is not None,
        "offline": offline,
        "last_message_age_s": last_message_age_s,
        "led_state": led_state,
        "latest_reading": latest,
        "decoded_status": decoded_bits,
        "gas_warming_up": warming_up,
        "temp_trend_6h": compute_6h_temp_trend(history, reporting_s),
        "temp_rate_of_change_1h": compute_1h_temp_rate_of_change(history, reporting_s),
        "daily_gas_estimate": compute_daily_gas_estimate(config),
        "manual_gas_bag": dict(latest_manual_gas) if latest_manual_gas else None,
        "retention_countdown": compute_retention_countdown(config, now_utc),
        "days_since_feeding": compute_days_since_feeding(
            dict(latest_feed) if latest_feed else None, now_utc
        ),
        "active_alerts": active_alerts,
        "internet_connected": internet_ok,
        "config": config,
    }


@router.get("/readings/history", dependencies=[Depends(get_current_user)])
def get_readings_history(
    request: Request,
    data_source: DataSource = Query(default="real"),
    start: Optional[str] = Query(default=None),
    end: Optional[str] = Query(default=None),
    device_id: Optional[str] = Query(default=None),
    limit: int = Query(default=2000, ge=1, le=20000),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    clauses = ["data_source = ?"]
    params: list[Any] = [data_source]
    if device_id:
        clauses.append("device_id = ?")
        params.append(device_id)
    if start:
        clauses.append("effective_ts >= ?")
        params.append(start)
    if end:
        clauses.append("effective_ts <= ?")
        params.append(end)

    rows = conn.execute(
        f"""
        SELECT * FROM readings
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_ts ASC, seq ASC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    readings = [serialize_reading_row(r) for r in rows if r is not None]
    config = get_all_config(conn)
    reporting_s = _effective_reporting_interval_s(request, data_source, config, readings)
    gaps = detect_gaps(readings, reporting_s)

    return {
        "data_source": data_source,
        "count": len(readings),
        "reporting_interval_s": reporting_s,
        "readings": readings,
        "gaps": gaps,
    }


@router.get("/alerts", dependencies=[Depends(get_current_user)])
def get_alerts(
    request: Request,
    data_source: DataSource = Query(default="real"),
    include_cleared: bool = Query(default=True),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    evaluate_all_devices_offline_and_invalid(
        conn, data_source, offline_devices=_offline_polled_devices(request, data_source)
    )
    if include_cleared:
        rows = conn.execute(
            "SELECT * FROM alerts WHERE data_source = ? ORDER BY start_time DESC, id DESC",
            (data_source,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM alerts
            WHERE data_source = ? AND status = 'active'
            ORDER BY start_time DESC, id DESC
            """,
            (data_source,),
        ).fetchall()
    return {"data_source": data_source, "alerts": [dict(r) for r in rows]}


@router.get("/rejected", dependencies=[Depends(require_admin)])
def get_rejected_messages(
    limit: int = Query(default=50, ge=1, le=500),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM rejected_messages ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"rejected_messages": [dict(r) for r in rows]}


@router.get("/feed-events", dependencies=[Depends(get_current_user)])
def list_feed_events(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM feed_events ORDER BY event_time DESC, id DESC"
    ).fetchall()
    return {"feed_events": [dict(r) for r in rows]}


@router.post("/feed-events", status_code=201, dependencies=[Depends(require_admin)])
def create_feed_event(
    payload: FeedEventCreate, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    now = utc_now_iso()
    event_time = payload.event_time or now
    cur = conn.execute(
        """
        INSERT INTO feed_events (event_time, event_type, feed_mass_kg, description, operator, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            event_time,
            payload.event_type,
            payload.feed_mass_kg,
            payload.description,
            payload.operator,
            now,
        ),
    )
    if payload.event_type == "seeding":
        update_config_values(conn, {"seeding_date": event_time}, payload.operator)
    if payload.feed_mass_kg is not None:
        update_config_values(conn, {"feed_mass_kg": payload.feed_mass_kg}, payload.operator)
    conn.commit()
    row = conn.execute(
        "SELECT * FROM feed_events WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return {"feed_event": dict(row)}


@router.get("/manual-readings", dependencies=[Depends(get_current_user)])
def list_manual_readings(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM manual_readings ORDER BY recorded_at DESC, id DESC"
    ).fetchall()
    return {"manual_readings": [dict(r) for r in rows]}


@router.post("/manual-readings", status_code=201, dependencies=[Depends(require_admin)])
def create_manual_reading(
    payload: ManualReadingCreate, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    now = utc_now_iso()
    recorded_at = payload.recorded_at or now
    default_units = {
        "gas_bag_volume": "L",
        "manual_temp": "degC",
        "manual_ph": "pH",
        "daily_log": "note",
    }
    unit = payload.unit or default_units[payload.reading_type]
    cur = conn.execute(
        """
        INSERT INTO manual_readings (recorded_at, reading_type, value, unit, operator, notes, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            recorded_at,
            payload.reading_type,
            payload.value,
            unit,
            payload.operator,
            payload.notes,
            now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM manual_readings WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return {"manual_reading": dict(row)}


@router.get("/config", dependencies=[Depends(get_current_user)])
def get_configuration(conn: sqlite3.Connection = Depends(get_db)) -> dict[str, Any]:
    history = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM configuration_history ORDER BY id DESC LIMIT 50"
        ).fetchall()
    ]
    return {"config": get_all_config(conn), "history": history}


@router.put("/config", dependencies=[Depends(require_admin)])
def put_configuration(
    payload: ConfigUpdateRequest, conn: sqlite3.Connection = Depends(get_db)
) -> dict[str, Any]:
    updated = update_config_values(conn, payload.updates, payload.updated_by)
    return {"config": updated}


@router.get("/reports/summary", dependencies=[Depends(get_current_user)])
def get_summary_report(
    request: Request,
    data_source: DataSource = Query(default="real"),
    period: str = Query(default="daily", pattern="^(daily|weekly)$"),
    date: Optional[str] = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    config = get_all_config(conn)
    effective_s = _effective_reporting_interval_s(request, data_source, config, conn=conn)
    return build_summary_report(
        conn,
        data_source,
        period=period,
        anchor_date=date,
        reporting_interval_s_override=effective_s,
    )


@router.get("/reports/test-run", dependencies=[Depends(get_current_user)])
def get_test_run_report(
    request: Request,
    data_source: DataSource = Query(default="real"),
    start: Optional[str] = Query(default=None),
    end: Optional[str] = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    config = get_all_config(conn)
    effective_s = _effective_reporting_interval_s(request, data_source, config, conn=conn)
    return build_test_run_report(
        conn,
        data_source,
        start_iso=start,
        end_iso=end,
        reporting_interval_s_override=effective_s,
    )


@router.get("/export/csv", dependencies=[Depends(get_current_user)])
def get_export_csv(
    data_source: DataSource = Query(default="real"),
    start: Optional[str] = Query(default=None),
    end: Optional[str] = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    csv_text = export_readings_csv(conn, data_source, start_iso=start, end_iso=end)
    filename = f"biogas_{data_source}_export.csv"
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/backups", dependencies=[Depends(require_admin)])
def list_backups(request: Request) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(settings.backup_dir.glob("*.db"), reverse=True)
    return {
        "backups": [
            {
                "filename": f.name,
                "size_bytes": f.stat().st_size,
                "modified_at": datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
            }
            for f in files
        ]
    }


@router.post("/backups", dependencies=[Depends(require_admin)])
def trigger_backup(
    request: Request,
    tag: str = Query(default="manual", pattern="^(manual|daily|pre_demo)$"),
) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    dest = create_backup(
        settings.db_path,
        settings.backup_dir,
        tag=tag,
        max_backups=settings.max_backups,
    )
    return {"status": "ok", "backup_file": dest.name, "integrity_verified": True}


@router.post("/backups/restore", dependencies=[Depends(require_admin)])
def trigger_restore(
    request: Request,
    filename: str = Query(min_length=1),
) -> JSONResponse:
    settings: Settings = request.app.state.settings
    target = (settings.backup_dir / Path(filename).name).resolve()
    if target.parent != settings.backup_dir.resolve() or not target.is_file():
        return JSONResponse(status_code=404, content={"detail": "Backup file not found"})
    restore_backup(target, settings.db_path)
    return JSONResponse(
        status_code=200,
        content={"status": "restored", "backup_file": target.name, "integrity_verified": True},
    )


def _get_poller(request: Request) -> ESP32Poller:
    poller: Optional[ESP32Poller] = getattr(request.app.state, "esp32_poller", None)
    if poller is None:
        raise HTTPException(status_code=503, detail="ESP32 poller service is unavailable.")
    return poller


@router.get("/device/status", dependencies=[Depends(get_current_user)])
def get_device_status(request: Request) -> dict[str, Any]:
    return _get_poller(request).get_status()


@router.post("/device/poll")
async def trigger_device_poll(
    request: Request,
    _admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    poller = _get_poller(request)
    try:
        return await poller.poll_once(trigger="manual", fail_if_busy=True)
    except PollInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/device/config", dependencies=[Depends(get_current_user)])
def get_device_config(request: Request) -> dict[str, Any]:
    return _get_poller(request).get_config()


@router.put("/device/config")
async def update_device_config(
    payload: DeviceConfigUpdateRequest,
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    poller = _get_poller(request)
    try:
        updated = poller.update_config(
            updated_by=admin["email"],
            esp32_url=payload.esp32_url,
            polling_enabled=payload.polling_enabled,
            poll_interval_seconds=payload.poll_interval_seconds,
            timeout_seconds=payload.timeout_seconds,
            device_id=payload.device_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"config": updated, "status": poller.get_status()}


@router.post("/demo/simulated", dependencies=[Depends(require_admin)])
def load_simulated_demo(
    payload: SimulatedDemoRequest,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    return seed_simulated_scenario(
        conn,
        scenario=payload.scenario,
        count=payload.count,
        replace=payload.replace,
    )


@router.post("/demo/replay", dependencies=[Depends(require_admin)])
def load_replay_demo(
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    try:
        return seed_replay_dataset(conn, replace=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/demo/{data_source}", dependencies=[Depends(require_admin)])
def reset_demo_mode(
    data_source: DemoSource,
    conn: sqlite3.Connection = Depends(get_db),
) -> dict[str, Any]:
    clear_demo_source(conn, data_source)
    return {"ok": True, "data_source": data_source, "cleared": True}
