"""Payload validation against contracts/data_dictionary.json."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any

from ..config import load_data_dictionary


class PayloadValidationError(Exception):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_number(val: Any) -> bool:
    if isinstance(val, bool):
        return False
    if not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def parse_iso_utc(ts_str: str) -> datetime:
    if not isinstance(ts_str, str) or not ts_str.strip():
        raise PayloadValidationError("E_TS", "Timestamp must be a non-empty ISO 8601 UTC string")
    raw = ts_str.strip()
    if raw.endswith("Z"):
        normalized = raw[:-1] + "+00:00"
    elif "+" in raw[10:] or "-" in raw[10:]:
        normalized = raw
    else:
        raise PayloadValidationError("E_TS", "Timestamp must include UTC timezone ('Z' or '+00:00')")
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise PayloadValidationError("E_TS", f"Invalid ISO 8601 timestamp '{ts_str}'") from exc
    if dt.tzinfo is None or dt.utcoffset() != timezone.utc.utcoffset(None):
        raise PayloadValidationError("E_TS", f"Timestamp '{ts_str}' must be UTC")
    return dt.astimezone(timezone.utc)


def redact_payload(payload: Any) -> str:
    """Serialize payload safely for rejected_messages without exposing credentials."""
    if isinstance(payload, dict):
        sanitized = {
            k: ("***REDACTED***" if "key" in k.lower() or "secret" in k.lower() or "pass" in k.lower() else v)
            for k, v in payload.items()
        }
        return json.dumps(sanitized)
    return json.dumps(payload)


def validate_reading_payload(raw: Any) -> dict[str, Any]:
    """Validate one reading payload and return normalized record dict or raise PayloadValidationError."""
    if not isinstance(raw, dict):
        raise PayloadValidationError("E_SCHEMA", "Reading payload must be a JSON object")

    dd = load_data_dictionary()
    required = dd["required_fields"]
    fields = dd["fields"]
    expected_units = dd["expected_units"]

    # Check optional unit declarations first
    if "units" in raw and raw["units"] is not None:
        units = raw["units"]
        if not isinstance(units, dict):
            raise PayloadValidationError("E_UNIT", "'units' field must be an object")
        for field_name, expected_unit in expected_units.items():
            if field_name in units and units[field_name] != expected_unit:
                raise PayloadValidationError(
                    "E_UNIT",
                    f"Unit mismatch for '{field_name}': got '{units[field_name]}', expected '{expected_unit}'",
                )

    # Check required fields
    missing = [f for f in required if f not in raw]
    if missing:
        raise PayloadValidationError("E_SCHEMA", f"Missing required fields: {', '.join(missing)}")

    # Validate data_source
    data_source = raw["data_source"]
    if not isinstance(data_source, str) or data_source not in dd["data_sources"]:
        raise PayloadValidationError(
            "E_SOURCE",
            f"Invalid data_source '{data_source}'; expected one of {dd['data_sources']}",
        )

    # Validate device_id & fw_version
    for str_field in ("device_id", "fw_version"):
        val = raw[str_field]
        if not isinstance(val, str) or not val.strip():
            raise PayloadValidationError("E_SCHEMA", f"Field '{str_field}' must be a non-empty string")
        if len(val) > fields[str_field]["max_length"]:
            raise PayloadValidationError("E_SCHEMA", f"Field '{str_field}' exceeds max length")

    # Validate seq & uptime_s
    seq = raw["seq"]
    if not _is_strict_int(seq):
        raise PayloadValidationError("E_SCHEMA", "Field 'seq' must be an integer")
    if seq < fields["seq"]["min"]:
        raise PayloadValidationError("E_RANGE", f"Field 'seq' ({seq}) must be >= {fields['seq']['min']}")

    uptime_s = raw["uptime_s"]
    if not _is_strict_int(uptime_s):
        raise PayloadValidationError("E_SCHEMA", "Field 'uptime_s' must be an integer")
    if uptime_s < fields["uptime_s"]["min"]:
        raise PayloadValidationError("E_RANGE", f"Field 'uptime_s' ({uptime_s}) must be >= 0")

    # Validate status bitmask (0..63)
    status = raw["status"]
    if not _is_strict_int(status):
        raise PayloadValidationError("E_SCHEMA", "Field 'status' must be an integer")
    if status < 0 or status > 63:
        raise PayloadValidationError("E_RANGE", f"Field 'status' ({status}) outside 0..63")

    # Validate ts & ts_source
    ts_source = raw["ts_source"]
    if not isinstance(ts_source, str) or ts_source not in dd["ts_sources"]:
        raise PayloadValidationError(
            "E_TS", f"Invalid ts_source '{ts_source}'; expected one of {dd['ts_sources']}"
        )

    ts = raw["ts"]
    normalized_ts: str | None = None
    if ts is None:
        if ts_source == "ntp":
            raise PayloadValidationError("E_TS", "ts_source='ntp' requires a non-null UTC timestamp")
    else:
        if not isinstance(ts, str):
            raise PayloadValidationError("E_TS", "Field 'ts' must be an ISO 8601 UTC string or null")
        dt = parse_iso_utc(ts)
        normalized_ts = dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")

    # Validate numeric nullable sensor measurements against hard ranges
    numeric_values: dict[str, float | None] = {}
    for num_field in ("reactor_temp", "mq4_mv", "mq135_mv"):
        val = raw[num_field]
        if val is None:
            numeric_values[num_field] = None
            continue
        if not _is_strict_number(val):
            raise PayloadValidationError("E_SCHEMA", f"Field '{num_field}' must be a number or null")
        fval = float(val)
        fmin = float(fields[num_field]["hard_min"])
        fmax = float(fields[num_field]["hard_max"])
        if fval < fmin or fval > fmax:
            raise PayloadValidationError(
                "E_RANGE",
                f"Field '{num_field}' ({fval}) outside hard range [{fmin}, {fmax}]",
            )
        numeric_values[num_field] = fval

    return {
        "device_id": raw["device_id"].strip(),
        "fw_version": raw["fw_version"].strip(),
        "seq": seq,
        "ts": normalized_ts,
        "ts_source": ts_source,
        "uptime_s": uptime_s,
        "data_source": data_source,
        "reactor_temp": numeric_values["reactor_temp"],
        "mq4_mv": numeric_values["mq4_mv"],
        "mq135_mv": numeric_values["mq135_mv"],
        "status": status,
    }
