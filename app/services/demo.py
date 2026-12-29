"""In-app Admin helpers to load or clear SIMULATED and REPLAY demo datasets without touching REAL data."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config import BACKEND_ROOT
from ..database import utc_now_iso
from .alerts import evaluate_alerts_for_device
from .validation import validate_reading_payload

if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from simulator.generate import generate_scenario  # noqa: E402
from simulator.replay import transform_for_replay  # noqa: E402

SAMPLE_REPLAY_PATH = BACKEND_ROOT / "simulator" / "scenarios" / "sample_replay.jsonl"


def clear_demo_source(conn: sqlite3.Connection, data_source: str) -> None:
    """Clear readings, alerts, and rejected messages for 'simulated' or 'replay' only."""
    if data_source not in ("simulated", "replay"):
        raise ValueError("Only 'simulated' or 'replay' data can be cleared via demo controls.")
    conn.execute("DELETE FROM readings WHERE data_source = ?", (data_source,))
    conn.execute("DELETE FROM alerts WHERE data_source = ?", (data_source,))
    conn.execute("DELETE FROM rejected_messages WHERE data_source = ?", (data_source,))
    conn.commit()


def _insert_validated_demo_batch(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
    data_source: str,
) -> int:
    now_iso = utc_now_iso()
    inserted = 0
    touched_devices: set[str] = set()

    for raw in records:
        norm = validate_reading_payload(raw)
        effective_ts = norm["ts"] if norm["ts"] is not None else now_iso
        mq4_volts = round(norm["mq4_mv"] / 1000.0, 3) if norm["mq4_mv"] is not None else None
        mq135_volts = round(norm["mq135_mv"] / 1000.0, 3) if norm["mq135_mv"] is not None else None
        mq4_pct = (
            round(min(100.0, max(0.0, (mq4_volts / 5.0) * 100.0)), 1)
            if mq4_volts is not None
            else None
        )
        mq135_pct = (
            round(min(100.0, max(0.0, (mq135_volts / 5.0) * 100.0)), 1)
            if mq135_volts is not None
            else None
        )
        temp_valid = 1 if norm["reactor_temp"] is not None else 0
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO readings (
                device_id, fw_version, seq, ts, received_at, effective_ts,
                ts_source, uptime_s, data_source, reactor_temp, mq4_mv, mq135_mv,
                temperature_valid, mq4_trend_percent, mq135_trend_percent, mq4_volts, mq135_volts,
                status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                norm["device_id"],
                norm["fw_version"],
                norm["seq"],
                norm["ts"],
                now_iso,
                effective_ts,
                norm["ts_source"],
                norm["uptime_s"],
                data_source,
                norm["reactor_temp"],
                norm["mq4_mv"],
                norm["mq135_mv"],
                temp_valid,
                mq4_pct,
                mq135_pct,
                mq4_volts,
                mq135_volts,
                norm["status"],
            ),
        )
        if cur.rowcount > 0:
            inserted += 1
        touched_devices.add(norm["device_id"])

    conn.commit()
    for dev_id in touched_devices:
        evaluate_alerts_for_device(conn, data_source, dev_id)
    return inserted


def seed_simulated_scenario(
    conn: sqlite3.Connection,
    scenario: str = "normal",
    count: int = 36,
    replace: bool = True,
) -> dict[str, Any]:
    """Generate and persist a synthetic scenario tagged strictly as data_source='simulated'."""
    if replace:
        clear_demo_source(conn, "simulated")

    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM readings WHERE data_source = 'simulated' AND device_id = 'SIM-01'"
    ).fetchone()
    start_seq = int(row["max_seq"]) + 1
    start_dt = datetime.now(timezone.utc) - timedelta(minutes=5 * count)
    messages = generate_scenario(scenario, "SIM-01", count, start_seq, start_dt)
    inserted = _insert_validated_demo_batch(conn, messages, "simulated")
    return {
        "ok": True,
        "data_source": "simulated",
        "scenario": scenario,
        "inserted_count": inserted,
    }


def seed_replay_dataset(
    conn: sqlite3.Connection,
    replace: bool = True,
    jsonl_path: Path = SAMPLE_REPLAY_PATH,
) -> dict[str, Any]:
    """Load the recorded sample_replay.jsonl batch tagged strictly as data_source='replay'."""
    if not jsonl_path.is_file():
        raise FileNotFoundError(f"Replay dataset not found: {jsonl_path.name}")
    if replace:
        clear_demo_source(conn, "replay")

    lines = [ln.strip() for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    records = [transform_for_replay(json.loads(ln)) for ln in lines]
    inserted = _insert_validated_demo_batch(conn, records, "replay")
    return {
        "ok": True,
        "data_source": "replay",
        "source_file": jsonl_path.name,
        "inserted_count": inserted,
    }
