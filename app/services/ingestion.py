"""Ingestion pipeline: API key verification, validation, deduplication, and persistence."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..config import Settings
from ..database import utc_now_iso
from .alerts import evaluate_alerts_for_device
from .validation import PayloadValidationError, redact_payload, validate_reading_payload


class AuthError(Exception):
    pass


def authenticate_device(
    settings: Settings, device_id: str, api_key: str | None
) -> None:
    if not api_key:
        raise AuthError("Missing X-API-Key header")
    expected = settings.device_keys.get(device_id)
    if expected is None or api_key != expected:
        raise AuthError(f"Invalid API key for device '{device_id}'")


def ingest_readings(
    conn: sqlite3.Connection,
    settings: Settings,
    body: Any,
    api_key: str | None,
) -> dict[str, Any]:
    """
    Process a single reading object or list of reading objects.
    Raises AuthError on 401 or PayloadValidationError on 400.
    """
    items = body if isinstance(body, list) else [body]
    if not items:
        raise PayloadValidationError("E_SCHEMA", "Batch list cannot be empty")

    # Authenticate each item's device_id before validating/inserting
    if not api_key:
        raise AuthError("Missing X-API-Key header")

    now_iso = utc_now_iso()
    validated_items: list[dict[str, Any]] = []

    for item in items:
        dev_id = item.get("device_id") if isinstance(item, dict) else None
        if isinstance(dev_id, str) and dev_id.strip():
            authenticate_device(settings, dev_id.strip(), api_key)
        else:
            # Verify header matches at least one configured key before reporting E_SCHEMA
            if api_key not in settings.device_keys.values():
                raise AuthError("Invalid X-API-Key header")

        try:
            normalized = validate_reading_payload(item)
            validated_items.append(normalized)
        except PayloadValidationError as exc:
            parsed_source = (
                item.get("data_source")
                if isinstance(item, dict) and item.get("data_source") in ("real", "simulated", "replay")
                else None
            )
            conn.execute(
                """
                INSERT INTO rejected_messages (device_id, data_source, received_at, payload, reason_code, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    dev_id.strip() if isinstance(dev_id, str) and dev_id.strip() else None,
                    parsed_source,
                    now_iso,
                    redact_payload(item),
                    exc.reason_code,
                    exc.detail,
                ),
            )
            conn.commit()
            if isinstance(dev_id, str) and dev_id.strip():
                evaluate_alerts_for_device(conn, parsed_source or "real", dev_id.strip())
            raise

    accepted = 0
    duplicates = 0
    results: list[dict[str, Any]] = []
    touched_pairs: set[tuple[str, str]] = set()

    for rec in validated_items:
        effective_ts = rec["ts"] if rec["ts"] is not None else now_iso
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO readings (
                device_id, fw_version, seq, ts, received_at, effective_ts,
                ts_source, uptime_s, data_source, reactor_temp, mq4_mv, mq135_mv, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec["device_id"],
                rec["fw_version"],
                rec["seq"],
                rec["ts"],
                now_iso,
                effective_ts,
                rec["ts_source"],
                rec["uptime_s"],
                rec["data_source"],
                rec["reactor_temp"],
                rec["mq4_mv"],
                rec["mq135_mv"],
                rec["status"],
            ),
        )
        if cursor.rowcount == 0:
            duplicates += 1
            outcome = "duplicate"
        else:
            accepted += 1
            outcome = "accepted"
        results.append(
            {
                "device_id": rec["device_id"],
                "seq": rec["seq"],
                "outcome": outcome,
                "effective_ts": effective_ts,
            }
        )
        touched_pairs.add((rec["data_source"], rec["device_id"]))

    conn.commit()
    for ds, dev_id in touched_pairs:
        evaluate_alerts_for_device(conn, ds, dev_id)

    return {
        "status": "ok",
        "accepted": accepted,
        "duplicates": duplicates,
        "results": results,
    }
