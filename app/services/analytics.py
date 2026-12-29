"""Analytics, status decoding, gap detection, and retention calculations."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ..config import load_data_dictionary

STATUS_SENSOR_FAULT = 1 << 0
STATUS_SENT_LATE = 1 << 1
STATUS_TIME_UNSYNCED = 1 << 2
STATUS_STORAGE_FAULT = 1 << 3
STATUS_CONTROLLER_RESTARTED = 1 << 4
STATUS_WARMING_UP = 1 << 5


def parse_utc(ts_str: str) -> datetime:
    if ts_str.endswith("Z"):
        ts_str = ts_str[:-1] + "+00:00"
    return datetime.fromisoformat(ts_str).astimezone(timezone.utc)


def decode_status_bits(status: int) -> list[dict[str, Any]]:
    bit_defs = load_data_dictionary()["status_bits"]
    active: list[dict[str, Any]] = []
    for bit_idx_str, info in sorted(bit_defs.items(), key=lambda x: int(x[0])):
        mask = int(info["mask"])
        if (status & mask) != 0:
            active.append(
                {
                    "bit": int(bit_idx_str),
                    "mask": mask,
                    "name": info["name"],
                    "description": info["description"],
                }
            )
    return active


def compute_led_state(
    status: Optional[int],
    offline: bool,
    has_active_critical_alert: bool = False,
) -> str:
    """Mirror firmware LED priority rule: ERROR > WARNING > NORMAL."""
    if status is None or has_active_critical_alert:
        return "ERROR"
    if (status & STATUS_SENSOR_FAULT) != 0 or (status & STATUS_STORAGE_FAULT) != 0:
        return "ERROR"
    if offline or (status & STATUS_WARMING_UP) != 0 or (status & STATUS_TIME_UNSYNCED) != 0:
        return "WARNING"
    return "NORMAL"


def detect_gaps(
    readings: list[dict[str, Any]], reporting_interval_s: int
) -> list[dict[str, Any]]:
    """Detect intervals exceeding 1.5 * reporting_interval_s so charts never interpolate across gaps."""
    if len(readings) < 2:
        return []
    threshold_s = max(reporting_interval_s * 1.5, reporting_interval_s + 30)
    gaps: list[dict[str, Any]] = []
    prev_dt = parse_utc(readings[0]["effective_ts"])
    for r in readings[1:]:
        curr_dt = parse_utc(r["effective_ts"])
        delta_s = (curr_dt - prev_dt).total_seconds()
        if delta_s > threshold_s:
            gaps.append(
                {
                    "start": prev_dt.isoformat().replace("+00:00", "Z"),
                    "end": curr_dt.isoformat().replace("+00:00", "Z"),
                    "duration_s": round(delta_s, 1),
                }
            )
        prev_dt = curr_dt
    return gaps


def compute_6h_temp_trend(
    readings: list[dict[str, Any]], reporting_interval_s: int
) -> dict[str, Any]:
    """
    Straight-line OLS fit over the previous 6 hours.
    Withheld until >= 6 hours of valid, non-gapped temperature data exist.
    """
    valid = [
        (parse_utc(r["effective_ts"]), float(r["reactor_temp"]))
        for r in readings
        if r.get("reactor_temp") is not None
    ]
    if len(valid) < 2:
        return {"available": False, "slope_c_per_hour": None, "reason": "Insufficient temperature history (< 6 hours)"}

    latest_dt = valid[-1][0]
    cutoff = latest_dt.timestamp() - 6 * 3600
    window = [(dt, temp) for dt, temp in valid if dt.timestamp() >= cutoff]

    if len(window) < 6:
        return {"available": False, "slope_c_per_hour": None, "reason": "Insufficient valid points in 6-hour window"}

    span_s = (window[-1][0] - window[0][0]).total_seconds()
    # Require at least 6 hours minus one reporting interval of span
    min_span_s = max(0, 6 * 3600 - reporting_interval_s)
    if span_s < min_span_s:
        return {"available": False, "slope_c_per_hour": None, "reason": "At least 6 hours of data required"}

    # Check for major gaps inside the 6-hour window
    max_allowed_gap = max(reporting_interval_s * 3.0, 900.0)
    for i in range(1, len(window)):
        if (window[i][0] - window[i - 1][0]).total_seconds() > max_allowed_gap:
            return {"available": False, "slope_c_per_hour": None, "reason": "Withheld due to data gap in 6-hour window"}

    t0 = window[0][0].timestamp()
    xs = [(dt.timestamp() - t0) / 3600.0 for dt, _ in window]
    ys = [temp for _, temp in window]

    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-9:
        return {"available": False, "slope_c_per_hour": None, "reason": "Zero time variance"}

    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / denom
    direction = "rising" if slope > 0.05 else ("falling" if slope < -0.05 else "steady")
    return {
        "available": True,
        "slope_c_per_hour": round(slope, 3),
        "direction": direction,
        "points_used": len(window),
        "reason": None,
    }


def compute_1h_temp_rate_of_change(
    readings: list[dict[str, Any]], reporting_interval_s: int
) -> dict[str, Any]:
    """
    (current_temp - temp_1h_earlier) / 1 hour.
    Withheld if no reading near 1h ago or if a data gap occurred in the last hour.
    """
    if len(readings) < 2:
        return {"available": False, "rate_c_per_hour": None, "reason": "Insufficient data for 1-hour rate"}

    latest = readings[-1]
    if latest.get("reactor_temp") is None:
        return {"available": False, "rate_c_per_hour": None, "reason": "Current temperature unavailable"}

    curr_dt = parse_utc(latest["effective_ts"])
    curr_temp = float(latest["reactor_temp"])
    target_ts = curr_dt.timestamp() - 3600.0
    tolerance_s = max(float(reporting_interval_s), 300.0)

    # Locate closest reading around 1 hour earlier
    best_idx = None
    best_diff = float("inf")
    for idx, r in enumerate(readings[:-1]):
        if r.get("reactor_temp") is None:
            continue
        dt = parse_utc(r["effective_ts"])
        diff = abs(dt.timestamp() - target_ts)
        if diff <= tolerance_s and diff < best_diff:
            best_diff = diff
            best_idx = idx

    if best_idx is None:
        return {"available": False, "rate_c_per_hour": None, "reason": "No valid reading 1 hour earlier"}

    # Verify continuity (no gap > 2 * reporting_interval_s between best_idx and latest)
    max_gap_s = max(reporting_interval_s * 2.0, 180.0)
    prev_dt = parse_utc(readings[best_idx]["effective_ts"])
    for r in readings[best_idx + 1 :]:
        if r.get("reactor_temp") is None:
            return {"available": False, "rate_c_per_hour": None, "reason": "Withheld across missing temperature value"}
        dt = parse_utc(r["effective_ts"])
        if (dt - prev_dt).total_seconds() > max_gap_s:
            return {"available": False, "rate_c_per_hour": None, "reason": "Withheld across data gap"}
        prev_dt = dt

    earlier_dt = parse_utc(readings[best_idx]["effective_ts"])
    earlier_temp = float(readings[best_idx]["reactor_temp"])
    dt_hours = (curr_dt - earlier_dt).total_seconds() / 3600.0
    if dt_hours <= 0:
        return {"available": False, "rate_c_per_hour": None, "reason": "Invalid interval"}

    rate = (curr_temp - earlier_temp) / dt_hours
    return {"available": True, "rate_c_per_hour": round(rate, 3), "reason": None}


def compute_daily_gas_estimate(config: dict[str, Any]) -> dict[str, Any]:
    """
    Compute M_feed * f_VS * Y / RT.
    Strictly labelled ESTIMATE and withheld if required inputs are missing.
    """
    m_feed = config.get("feed_mass_kg")
    f_vs = config.get("volatile_solids_fraction")
    y_yield = config.get("specific_gas_yield_l_per_kg_vs")
    rt = config.get("retention_time_days")

    missing = [
        name
        for name, val in (
            ("feed_mass_kg", m_feed),
            ("volatile_solids_fraction", f_vs),
            ("specific_gas_yield_l_per_kg_vs", y_yield),
            ("retention_time_days", rt),
        )
        if val is None or float(val) <= 0
    ]
    if missing:
        return {
            "available": False,
            "label": "ESTIMATE",
            "daily_l_per_day": None,
            "unit": "L/day",
            "formula_version": "M_feed * f_VS * Y / RT (v1)",
            "missing_parameters": missing,
        }

    estimate = (float(m_feed) * float(f_vs) * float(y_yield)) / float(rt)
    return {
        "available": True,
        "label": "ESTIMATE",
        "daily_l_per_day": round(estimate, 2),
        "unit": "L/day",
        "formula_version": "M_feed * f_VS * Y / RT (v1)",
        "parameters": {
            "feed_mass_kg": float(m_feed),
            "volatile_solids_fraction": float(f_vs),
            "specific_gas_yield_l_per_kg_vs": float(y_yield),
            "retention_time_days": float(rt),
        },
        "missing_parameters": [],
    }


def compute_retention_countdown(config: dict[str, Any], now_utc: datetime) -> dict[str, Any]:
    """Return retention countdown or explicit missing-data state when unconfigured."""
    seeding_date = config.get("seeding_date")
    stage_days = config.get("stage_duration_days")
    stage_name = config.get("stage_name") or "unconfigured"
    if not seeding_date or stage_days is None:
        return {
            "available": False,
            "stage_name": stage_name,
            "stage_duration_days": stage_days,
            "elapsed_days": None,
            "days_remaining": None,
            "reason": "Seeding date or stage duration not yet configured",
        }

    try:
        start_dt = parse_utc(str(seeding_date))
    except ValueError:
        return {
            "available": False,
            "stage_name": stage_name,
            "stage_duration_days": stage_days,
            "elapsed_days": None,
            "days_remaining": None,
            "reason": "Invalid seeding_date format",
        }

    elapsed = max(0.0, (now_utc - start_dt).total_seconds() / 86400.0)
    remaining = max(0.0, float(stage_days) - elapsed)
    return {
        "available": True,
        "stage_name": stage_name,
        "seeding_date": seeding_date,
        "stage_duration_days": float(stage_days),
        "elapsed_days": round(elapsed, 2),
        "days_remaining": round(remaining, 2),
        "reason": None,
    }


def compute_days_since_feeding(
    latest_feed_event: Optional[dict[str, Any]], now_utc: datetime
) -> dict[str, Any]:
    """Days since latest feed event."""
    if not latest_feed_event:
        return {"available": False, "days": None, "last_event_time": None}
    event_dt = parse_utc(latest_feed_event["event_time"])
    days = max(0.0, (now_utc - event_dt).total_seconds() / 86400.0)
    return {
        "available": True,
        "days": round(days, 2),
        "last_event_time": latest_feed_event["event_time"],
        "event_type": latest_feed_event["event_type"],
    }
