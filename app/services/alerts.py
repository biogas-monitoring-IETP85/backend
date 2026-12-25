"""Mode-scoped alert evaluation and automatic clearing."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..database import get_all_config, utc_now_iso
from .analytics import STATUS_SENSOR_FAULT, STATUS_WARMING_UP, parse_utc


def _set_alert_active(
    conn: sqlite3.Connection,
    data_source: str,
    device_id: str,
    alert_type: str,
    details: str,
    now_iso: str,
    preserve_existing_details: bool = False,
) -> None:
    existing = conn.execute(
        """
        SELECT id FROM alerts
        WHERE data_source = ? AND device_id = ? AND alert_type = ? AND status = 'active'
        """,
        (data_source, device_id, alert_type),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO alerts (data_source, device_id, alert_type, start_time, clear_time, status, details)
            VALUES (?, ?, ?, ?, NULL, 'active', ?)
            """,
            (data_source, device_id, alert_type, now_iso, details),
        )
    elif not preserve_existing_details:
        conn.execute(
            "UPDATE alerts SET details = ? WHERE id = ?",
            (details, existing["id"]),
        )


def _clear_alert(
    conn: sqlite3.Connection,
    data_source: str,
    device_id: str,
    alert_type: str,
    now_iso: str,
) -> None:
    conn.execute(
        """
        UPDATE alerts
        SET status = 'cleared', clear_time = ?
        WHERE data_source = ? AND device_id = ? AND alert_type = ? AND status = 'active'
        """,
        (now_iso, data_source, device_id, alert_type),
    )


def set_controller_offline_alert(
    conn: sqlite3.Connection,
    data_source: str,
    device_id: str,
    details: str,
    now_iso: Optional[str] = None,
) -> None:
    """Activate controller_offline alert even before any reading is stored."""
    ts_iso = now_iso or utc_now_iso()
    _set_alert_active(
        conn,
        data_source,
        device_id,
        "controller_offline",
        details,
        ts_iso,
    )
    conn.commit()


def evaluate_alerts_for_device(
    conn: sqlite3.Connection,
    data_source: str,
    device_id: str,
    now_utc: Optional[datetime] = None,
    poller_offline: Optional[bool] = None,
) -> None:
    """
    Evaluate all baseline alert rules strictly scoped to (data_source, device_id).
    """
    now_dt = now_utc or datetime.now(timezone.utc)
    now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    config = get_all_config(conn)

    sensor_fault_n = int(config.get("sensor_fault_consecutive") or 3)
    temp_oor_n = int(config.get("temp_out_of_range_consecutive") or 3)
    reporting_s = int(config.get("reporting_interval_s") or 300)
    offline_mult = int(config.get("offline_intervals_threshold") or 3)
    invalid_threshold = int(config.get("invalid_msg_threshold_per_hour") or 3)

    recent_rows = conn.execute(
        """
        SELECT * FROM readings
        WHERE data_source = ? AND device_id = ?
        ORDER BY effective_ts DESC, seq DESC
        LIMIT ?
        """,
        (data_source, device_id, max(sensor_fault_n, temp_oor_n, 5)),
    ).fetchall()
    recent = [dict(r) for r in recent_rows]

    # 1. Sensor disconnected alert: 3 consecutive null sensor + SENSOR_FAULT bit
    if len(recent) >= sensor_fault_n:
        window = recent[:sensor_fault_n]
        disconnected = all(
            (r["status"] & STATUS_SENSOR_FAULT) != 0
            and (
                r["reactor_temp"] is None
                or (
                    (r["status"] & STATUS_WARMING_UP) == 0
                    and (r["mq4_mv"] is None or r["mq135_mv"] is None)
                )
            )
            for r in window
        )
        if disconnected:
            _set_alert_active(
                conn,
                data_source,
                device_id,
                "sensor_disconnected",
                f"Null sensor reading with SENSOR_FAULT bit in {sensor_fault_n} consecutive messages",
                now_iso,
            )
        else:
            _clear_alert(conn, data_source, device_id, "sensor_disconnected", now_iso)
    elif recent:
        _clear_alert(conn, data_source, device_id, "sensor_disconnected", now_iso)

    # 2. Temperature out of range: active when limits are configured
    t_min = config.get("temp_alarm_min_c")
    t_max = config.get("temp_alarm_max_c")
    if t_min is not None and t_max is not None:
        t_min_f = float(t_min)
        t_max_f = float(t_max)
        valid_temps = [r["reactor_temp"] for r in recent if r["reactor_temp"] is not None]
        if len(valid_temps) >= temp_oor_n:
            oor_window = valid_temps[:temp_oor_n]
            if all(t < t_min_f or t > t_max_f for t in oor_window):
                _set_alert_active(
                    conn,
                    data_source,
                    device_id,
                    "temp_out_of_range",
                    f"{temp_oor_n} consecutive readings outside [{t_min_f}, {t_max_f}] degC",
                    now_iso,
                )
            else:
                _clear_alert(conn, data_source, device_id, "temp_out_of_range", now_iso)
    else:
        _clear_alert(conn, data_source, device_id, "temp_out_of_range", now_iso)

    # 3. Controller offline: active poller failure or no message for > 3 reporting intervals
    if poller_offline is True:
        _set_alert_active(
            conn,
            data_source,
            device_id,
            "controller_offline",
            "ESP32 did not respond on Wi-Fi (/data)",
            now_iso,
            preserve_existing_details=True,
        )
    elif recent:
        latest_rx = parse_utc(recent[0]["received_at"])
        offline_limit_s = reporting_s * offline_mult
        age_s = (now_dt - latest_rx).total_seconds()
        if age_s > offline_limit_s:
            _set_alert_active(
                conn,
                data_source,
                device_id,
                "controller_offline",
                f"No message received for {int(age_s)}s (threshold {offline_limit_s}s)",
                now_iso,
            )
        else:
            _clear_alert(conn, data_source, device_id, "controller_offline", now_iso)

    # 4. Invalid data alert: >= 3 rejected messages from device within 1 hour
    one_hour_ago = (now_dt - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    rej_rows = conn.execute(
        """
        SELECT reason_code FROM rejected_messages
        WHERE device_id = ? AND (data_source = ? OR data_source IS NULL) AND received_at >= ?
        ORDER BY received_at DESC
        """,
        (device_id, data_source, one_hour_ago),
    ).fetchall()
    if len(rej_rows) >= invalid_threshold:
        codes = sorted({r["reason_code"] for r in rej_rows})
        _set_alert_active(
            conn,
            data_source,
            device_id,
            "invalid_data",
            f"{len(rej_rows)} rejected messages in last hour (codes: {', '.join(codes)})",
            now_iso,
        )
    else:
        _clear_alert(conn, data_source, device_id, "invalid_data", now_iso)

    conn.commit()


def evaluate_all_devices_offline_and_invalid(
    conn: sqlite3.Connection,
    data_source: str,
    now_utc: Optional[datetime] = None,
    offline_devices: Optional[set[str]] = None,
) -> None:
    rows = conn.execute(
        "SELECT DISTINCT device_id FROM readings WHERE data_source = ?",
        (data_source,),
    ).fetchall()
    seen: set[str] = set()
    for row in rows:
        dev_id = row["device_id"]
        seen.add(dev_id)
        evaluate_alerts_for_device(
            conn,
            data_source,
            dev_id,
            now_utc=now_utc,
            poller_offline=True if (offline_devices and dev_id in offline_devices) else None,
        )
    if offline_devices:
        for dev_id in offline_devices - seen:
            evaluate_alerts_for_device(
                conn,
                data_source,
                dev_id,
                now_utc=now_utc,
                poller_offline=True,
            )


def update_internet_lost_alert(
    conn: sqlite3.Connection, is_internet_ok: bool, data_source: str = "real"
) -> None:
    """Optional internet-lost alert, distinct from local ESP32 link."""
    now_iso = utc_now_iso()
    if not is_internet_ok:
        _set_alert_active(
            conn,
            data_source,
            "SERVER",
            "internet_lost",
            "Server laptop external internet connectivity check failed (local link unaffected)",
            now_iso,
        )
    else:
        _clear_alert(conn, data_source, "SERVER", "internet_lost", now_iso)
    conn.commit()
