"""Daily/weekly summaries, test-run reports, and provenance-preserving CSV exports."""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..database import get_all_config
from .analytics import decode_status_bits, detect_gaps, parse_utc


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_summary_report(
    conn: sqlite3.Connection,
    data_source: str,
    period: str = "daily",
    anchor_date: Optional[str] = None,
    reporting_interval_s_override: Optional[int] = None,
) -> dict[str, Any]:
    """Generate daily or weekly summary."""
    if anchor_date:
        end_dt = parse_utc(f"{anchor_date}T23:59:59Z")
    else:
        end_dt = datetime.now(timezone.utc)

    days = 7 if period == "weekly" else 1
    start_dt = (end_dt - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        start_dt = end_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    start_iso = _iso(start_dt)
    end_iso = _iso(end_dt)

    rows = conn.execute(
        """
        SELECT * FROM readings
        WHERE data_source = ? AND effective_ts >= ? AND effective_ts <= ?
        ORDER BY effective_ts ASC, seq ASC
        """,
        (data_source, start_iso, end_iso),
    ).fetchall()
    readings = [dict(r) for r in rows]

    temps = [float(r["reactor_temp"]) for r in readings if r["reactor_temp"] is not None]
    invalid_temp_count = sum(
        1
        for r in readings
        if r.get("temperature_valid") == 0 or r.get("reactor_temp") is None
    )
    mq4_pcts = [
        float(r["mq4_trend_percent"])
        for r in readings
        if r.get("mq4_trend_percent") is not None
    ]
    mq135_pcts = [
        float(r["mq135_trend_percent"])
        for r in readings
        if r.get("mq135_trend_percent") is not None
    ]
    config = get_all_config(conn)
    reporting_s = int(reporting_interval_s_override or config.get("reporting_interval_s") or 300)
    gaps = detect_gaps(readings, reporting_s)

    alert_rows = conn.execute(
        """
        SELECT * FROM alerts
        WHERE data_source = ? AND start_time >= ? AND start_time <= ?
        ORDER BY start_time DESC
        """,
        (data_source, start_iso, end_iso),
    ).fetchall()

    manual_rows = conn.execute(
        """
        SELECT * FROM manual_readings
        WHERE recorded_at >= ? AND recorded_at <= ?
        ORDER BY recorded_at DESC
        """,
        (start_iso, end_iso),
    ).fetchall()

    return {
        "data_source": data_source,
        "period": period,
        "start": start_iso,
        "end": end_iso,
        "message_count": len(readings),
        "temperature_stats": {
            "min_c": round(min(temps), 2) if temps else None,
            "max_c": round(max(temps), 2) if temps else None,
            "mean_c": round(sum(temps) / len(temps), 2) if temps else None,
            "valid_samples": len(temps),
            "invalid_samples": invalid_temp_count,
            "unit": "degC",
        },
        "gas_trend_stats": {
            "mq4_trend_percent": {
                "min": round(min(mq4_pcts), 1) if mq4_pcts else None,
                "max": round(max(mq4_pcts), 1) if mq4_pcts else None,
                "mean": round(sum(mq4_pcts) / len(mq4_pcts), 1) if mq4_pcts else None,
                "samples": len(mq4_pcts),
            },
            "mq135_trend_percent": {
                "min": round(min(mq135_pcts), 1) if mq135_pcts else None,
                "max": round(max(mq135_pcts), 1) if mq135_pcts else None,
                "mean": round(sum(mq135_pcts) / len(mq135_pcts), 1) if mq135_pcts else None,
                "samples": len(mq135_pcts),
            },
            "unit": "%",
            "note": "Normalized relative sensor trends only; not calibrated CH4 or H2S concentrations.",
        },
        "data_gaps": gaps,
        "gap_count": len(gaps),
        "alerts": [dict(a) for a in alert_rows],
        "operator_logs": [dict(m) for m in manual_rows],
    }


def build_test_run_report(
    conn: sqlite3.Connection,
    data_source: str,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
    reporting_interval_s_override: Optional[int] = None,
) -> dict[str, Any]:
    """Generate test-run report with uptime and manual-vs-sensor temperature comparison."""
    now = datetime.now(timezone.utc)
    end_dt = parse_utc(end_iso) if end_iso else now
    start_dt = parse_utc(start_iso) if start_iso else (end_dt - timedelta(days=7))
    s_iso = _iso(start_dt)
    e_iso = _iso(end_dt)

    rows = conn.execute(
        """
        SELECT * FROM readings
        WHERE data_source = ? AND effective_ts >= ? AND effective_ts <= ?
        ORDER BY effective_ts ASC, seq ASC
        """,
        (data_source, s_iso, e_iso),
    ).fetchall()
    readings = [dict(r) for r in rows]

    config = get_all_config(conn)
    reporting_s = int(reporting_interval_s_override or config.get("reporting_interval_s") or 300)

    uptime_pct: Optional[float] = None
    expected_msgs: Optional[int] = None
    if len(readings) >= 2:
        span_s = max(
            float(reporting_s),
            (parse_utc(readings[-1]["effective_ts"]) - parse_utc(readings[0]["effective_ts"])).total_seconds(),
        )
        expected_msgs = max(1, int(span_s / reporting_s) + 1)
        uptime_pct = round(min(100.0, (len(readings) / expected_msgs) * 100.0), 2)
    elif len(readings) == 1:
        expected_msgs = 1
        uptime_pct = 100.0

    # Compare manual_temp entries against nearest sensor reading within +/- reporting_s
    manual_temps = conn.execute(
        """
        SELECT * FROM manual_readings
        WHERE reading_type = 'manual_temp' AND value IS NOT NULL
          AND recorded_at >= ? AND recorded_at <= ?
        ORDER BY recorded_at ASC
        """,
        (s_iso, e_iso),
    ).fetchall()

    comparisons: list[dict[str, Any]] = []
    for m in manual_temps:
        m_dt = parse_utc(m["recorded_at"])
        nearest = None
        best_diff = float("inf")
        for r in readings:
            if r["reactor_temp"] is None:
                continue
            r_dt = parse_utc(r["effective_ts"])
            diff = abs((r_dt - m_dt).total_seconds())
            if diff <= reporting_s and diff < best_diff:
                best_diff = diff
                nearest = r
        comparisons.append(
            {
                "recorded_at": m["recorded_at"],
                "manual_temp_c": m["value"],
                "sensor_temp_c": nearest["reactor_temp"] if nearest else None,
                "delta_c": round(float(m["value"]) - float(nearest["reactor_temp"]), 2)
                if nearest
                else None,
                "operator": m["operator"],
            }
        )

    return {
        "data_source": data_source,
        "start": s_iso,
        "end": e_iso,
        "received_messages": len(readings),
        "expected_messages": expected_msgs,
        "estimated_uptime_percent": uptime_pct,
        "manual_vs_sensor_temperature": comparisons,
    }


def export_readings_csv(
    conn: sqlite3.Connection,
    data_source: str,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
) -> str:
    """Export CSV strictly filtered by data_source with data_source and units in every row."""
    clauses = ["data_source = ?"]
    params: list[Any] = [data_source]
    if start_iso:
        clauses.append("effective_ts >= ?")
        params.append(start_iso)
    if end_iso:
        clauses.append("effective_ts <= ?")
        params.append(end_iso)

    sql = f"""
        SELECT device_id, fw_version, seq, ts, received_at, effective_ts,
               ts_source, uptime_s, data_source, reactor_temp, mq4_mv, mq135_mv,
               temperature_valid, samples, mq4_trend_percent, mq135_trend_percent,
               mq4_volts, mq135_volts, status
        FROM readings
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_ts ASC, seq ASC
    """
    rows = conn.execute(sql, params).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    if data_source == "real":
        writer.writerow(
            [
                "data_source",
                "device_id",
                "seq",
                "received_at",
                "effective_ts",
                "temperature_valid",
                "temperature_c (degC)",
                "mq4_trend_percent (%)",
                "mq4_volts (V)",
                "mq135_trend_percent (%)",
                "mq135_volts (V)",
                "samples",
            ]
        )
        for row in rows:
            tv = row["temperature_valid"]
            tv_str = "" if tv is None else ("true" if bool(tv) else "false")
            writer.writerow(
                [
                    row["data_source"],
                    row["device_id"],
                    row["seq"],
                    row["received_at"],
                    row["effective_ts"],
                    tv_str,
                    row["reactor_temp"] if row["reactor_temp"] is not None else "",
                    row["mq4_trend_percent"] if row["mq4_trend_percent"] is not None else "",
                    row["mq4_volts"] if row["mq4_volts"] is not None else "",
                    row["mq135_trend_percent"] if row["mq135_trend_percent"] is not None else "",
                    row["mq135_volts"] if row["mq135_volts"] is not None else "",
                    row["samples"] if row["samples"] is not None else "",
                ]
            )
        return buf.getvalue()

    writer.writerow(
        [
            "data_source",
            "device_id",
            "fw_version",
            "seq",
            "ts",
            "received_at",
            "effective_ts",
            "ts_source",
            "uptime_s",
            "reactor_temp_degC",
            "mq4_mv (relative_trend)",
            "mq135_mv (relative_trend)",
            "temperature_valid",
            "samples",
            "mq4_trend_percent (%)",
            "mq135_trend_percent (%)",
            "status",
            "status_flags",
        ]
    )
    for row in rows:
        flags = "|".join(item["name"] for item in decode_status_bits(row["status"]))
        tv = row["temperature_valid"]
        tv_str = "" if tv is None else ("true" if bool(tv) else "false")
        writer.writerow(
            [
                row["data_source"],
                row["device_id"],
                row["fw_version"],
                row["seq"],
                row["ts"] if row["ts"] is not None else "",
                row["received_at"],
                row["effective_ts"],
                row["ts_source"],
                row["uptime_s"],
                row["reactor_temp"] if row["reactor_temp"] is not None else "",
                row["mq4_mv"] if row["mq4_mv"] is not None else "",
                row["mq135_mv"] if row["mq135_mv"] is not None else "",
                tv_str,
                row["samples"] if row["samples"] is not None else "",
                row["mq4_trend_percent"] if row["mq4_trend_percent"] is not None else "",
                row["mq135_trend_percent"] if row["mq135_trend_percent"] is not None else "",
                row["status"],
                flags,
            ]
        )
    return buf.getvalue()
