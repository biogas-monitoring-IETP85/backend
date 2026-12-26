"""SQLite persistence, schema initialization, integrity check, backup & restore."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import load_data_dictionary

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS readings (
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
    temperature_valid INTEGER,
    samples INTEGER,
    mq4_trend_percent REAL,
    mq135_trend_percent REAL,
    mq4_volts REAL,
    mq135_volts REAL,
    esp32_temp_min REAL,
    esp32_temp_max REAL,
    status INTEGER NOT NULL,
    UNIQUE(device_id, data_source, seq)
);

CREATE INDEX IF NOT EXISTS idx_readings_source_ts
    ON readings (data_source, effective_ts);
CREATE INDEX IF NOT EXISTS idx_readings_device_source_seq
    ON readings (device_id, data_source, seq);

CREATE TABLE IF NOT EXISTS rejected_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT,
    data_source TEXT,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_rejected_device_time
    ON rejected_messages (device_id, received_at);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    data_source TEXT NOT NULL CHECK (data_source IN ('real', 'simulated', 'replay')),
    device_id TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    start_time TEXT NOT NULL,
    clear_time TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'cleared')),
    details TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_source_status
    ON alerts (data_source, status, start_time);

CREATE TABLE IF NOT EXISTS feed_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_time TEXT NOT NULL,
    event_type TEXT NOT NULL,
    feed_mass_kg REAL,
    description TEXT,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS manual_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    reading_type TEXT NOT NULL,
    value REAL,
    unit TEXT,
    operator TEXT NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS configuration (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS configuration_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'viewer')),
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _migrate_readings_table(conn: sqlite3.Connection) -> None:
    """Backward-compatible migration adding ESP32 firmware columns to existing readings tables."""
    existing_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(readings)").fetchall()
    }
    migrations = (
        ("temperature_valid", "INTEGER"),
        ("samples", "INTEGER"),
        ("mq4_trend_percent", "REAL"),
        ("mq135_trend_percent", "REAL"),
        ("mq4_volts", "REAL"),
        ("mq135_volts", "REAL"),
        ("esp32_temp_min", "REAL"),
        ("esp32_temp_max", "REAL"),
    )
    for col_name, col_type in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE readings ADD COLUMN {col_name} {col_type}")


def init_db(db_path: Path) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _migrate_readings_table(conn)
        _seed_default_config(conn)
        conn.commit()
    finally:
        conn.close()


def _seed_default_config(conn: sqlite3.Connection) -> None:
    defaults = load_data_dictionary()["baseline_defaults"]
    now = utc_now_iso()
    initial_config: dict[str, Any] = {
        "sampling_interval_s": defaults["sampling_interval_s"],
        "reporting_interval_s": defaults["reporting_interval_s"],
        "dashboard_refresh_s": defaults["dashboard_refresh_s"],
        "offline_intervals_threshold": defaults["offline_intervals_threshold"],
        "sensor_fault_consecutive": defaults["sensor_fault_consecutive"],
        "temp_out_of_range_consecutive": defaults["temp_out_of_range_consecutive"],
        "invalid_msg_threshold_per_hour": defaults["invalid_msg_threshold_per_hour"],
        # Default temperature band matches ESP32 firmware (30.0 - 35.0 degC)
        "temp_alarm_min_c": 30.0,
        "temp_alarm_max_c": 35.0,
        "temp_rate_limit_c_per_h": None,
        "seeding_date": None,
        "stage_name": "starter",
        "stage_duration_days": defaults["starter_stage_days"],
        "feed_mass_kg": None,
        "volatile_solids_fraction": None,
        "specific_gas_yield_l_per_kg_vs": None,
        "retention_time_days": None,
        "temp_cal_gain": 1.0,
        "temp_cal_offset": 0.0,
        "temp_cal_approved": False,
    }
    for key, value in initial_config.items():
        existing = conn.execute(
            "SELECT key FROM configuration WHERE key = ?", (key,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO configuration (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
                (key, json.dumps(value), now, "system_default"),
            )


def get_all_config(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM configuration ORDER BY key").fetchall()
    result: dict[str, Any] = {}
    for row in rows:
        result[row["key"]] = json.loads(row["value"])
    return result


def update_config_values(
    conn: sqlite3.Connection, updates: dict[str, Any], updated_by: str
) -> dict[str, Any]:
    now = utc_now_iso()
    for key, new_val in updates.items():
        serialized = json.dumps(new_val)
        row = conn.execute(
            "SELECT value FROM configuration WHERE key = ?", (key,)
        ).fetchone()
        old_val = row["value"] if row is not None else None
        if old_val == serialized:
            continue
        conn.execute(
            """
            INSERT INTO configuration (key, value, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (key, serialized, now, updated_by),
        )
        conn.execute(
            """
            INSERT INTO configuration_history (key, old_value, new_value, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?)
            """,
            (key, old_val, serialized, now, updated_by),
        )
    conn.commit()
    return get_all_config(conn)


def check_integrity(db_path: Path) -> bool:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        return row is not None and row[0] == "ok"
    finally:
        conn.close()


def daily_backup_exists_for_date(backup_dir: Path, date_compact: str) -> bool:
    """Return True if a daily backup already exists on disk for the given YYYYMMDD UTC date."""
    if not backup_dir.is_dir():
        return False
    return any(backup_dir.glob(f"biogas_daily_{date_compact}T*.db"))


def prune_old_backups(backup_dir: Path, max_backups: int) -> list[str]:
    """Remove only the oldest .db backups exceeding max_backups when max_backups > 0."""
    if max_backups <= 0 or not backup_dir.is_dir():
        return []
    files = sorted(backup_dir.glob("*.db"), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    removed: list[str] = []
    for old_file in files[max_backups:]:
        old_file.unlink(missing_ok=True)
        removed.append(old_file.name)
    return removed


def create_backup(
    db_path: Path, backup_dir: Path, tag: str = "manual", max_backups: int = 0
) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = backup_dir / f"biogas_{tag}_{ts_slug}.db"

    src_conn = sqlite3.connect(str(db_path))
    dst_conn = sqlite3.connect(str(dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    if not check_integrity(dest):
        raise RuntimeError(f"Backup integrity check failed for {dest}")
    if max_backups > 0:
        prune_old_backups(backup_dir, max_backups)
    return dest


def restore_backup(backup_path: Path, db_path: Path) -> None:
    if not backup_path.is_file():
        raise FileNotFoundError(f"Backup file not found: {backup_path}")
    if not check_integrity(backup_path):
        raise ValueError(f"Backup failed integrity check: {backup_path}")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Remove sidecar WAL/SHM files before restoring clean backup
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(backup_path, db_path)
    if not check_integrity(db_path):
        raise RuntimeError("Restored database failed integrity check")
