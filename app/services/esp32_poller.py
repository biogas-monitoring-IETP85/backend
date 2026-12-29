"""ESP32 HTTP polling service, payload adapter, and connection state tracker."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import httpx

from ..config import Settings, build_esp32_data_url, normalize_esp32_base_url, validate_esp32_base_url
from ..database import get_all_config, get_connection, update_config_values, utc_now_iso
from .alerts import evaluate_alerts_for_device, set_controller_offline_alert
from .analytics import STATUS_SENSOR_FAULT
from .validation import PayloadValidationError, redact_payload

logger = logging.getLogger("biogas.esp32_poller")

ESP32_FW_VERSION = "esp32-http-1.0"
ESP32_REQUIRED_FIELDS = (
    "temperature_valid",
    "temperature_c",
    "mq4_trend_percent",
    "mq135_trend_percent",
    "samples",
)


class PollInProgressError(RuntimeError):
    """Raised when a manual poll is requested while another poll is active."""


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_strict_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def serialize_reading_row(row: sqlite3.Row | dict[str, Any] | None) -> Optional[dict[str, Any]]:
    """Convert SQLite reading row into API dict with proper boolean temperature_valid."""
    if row is None:
        return None
    item = dict(row)
    tv = item.get("temperature_valid")
    if tv is not None:
        item["temperature_valid"] = bool(tv)
    return item


def _validate_temp_value(val: Any, field_name: str) -> Optional[float]:
    if val is None:
        return None
    if not _is_strict_number(val):
        raise PayloadValidationError("E_SCHEMA", f"Field '{field_name}' must be a number or null")
    temp_val = float(val)
    if temp_val < -20.0 or temp_val > 100.0:
        raise PayloadValidationError(
            "E_RANGE", f"Field '{field_name}' ({temp_val}) outside hard range [-20.0, 100.0]"
        )
    return temp_val


def _validate_percent_value(val: Any, field_name: str) -> float:
    if not _is_strict_number(val):
        raise PayloadValidationError("E_SCHEMA", f"Field '{field_name}' must be a finite number")
    pct = float(val)
    if pct < 0.0 or pct > 100.0:
        raise PayloadValidationError(
            "E_RANGE", f"Field '{field_name}' ({pct}) outside range [0.0, 100.0]"
        )
    return pct


def adapt_esp32_payload(raw: Any, device_id: str) -> dict[str, Any]:
    """
    Validate and map ESP32 GET /data JSON into internal reading structure.

    Supports both:
    1) Compact schema: temperature_valid, temperature_c, mq4_trend_percent, mq135_trend_percent, samples
    2) Live sensor-object schema: temperature, sensor1{value}, sensor2{value}
    """
    if not isinstance(raw, dict):
        raise PayloadValidationError("E_SCHEMA", "ESP32 /data payload must be a JSON object")

    if "temperature" in raw and "sensor1" in raw and "sensor2" in raw:
        temp_val = _validate_temp_value(raw["temperature"], "temperature")
        s1 = raw["sensor1"]
        s2 = raw["sensor2"]
        if not isinstance(s1, dict) or "value" not in s1:
            raise PayloadValidationError("E_SCHEMA", "Field 'sensor1.value' is required")
        if not isinstance(s2, dict) or "value" not in s2:
            raise PayloadValidationError("E_SCHEMA", "Field 'sensor2.value' is required")

        mq4_pct = _validate_percent_value(s1["value"], "sensor1.value")
        mq135_pct = _validate_percent_value(s2["value"], "sensor2.value")
        mq4_volts: Optional[float] = None
        mq135_volts: Optional[float] = None
        if "volts" in s1 and s1["volts"] is not None:
            if not _is_strict_number(s1["volts"]):
                raise PayloadValidationError("E_SCHEMA", "Field 'sensor1.volts' must be a finite number")
            mq4_volts = float(s1["volts"])
        if "volts" in s2 and s2["volts"] is not None:
            if not _is_strict_number(s2["volts"]):
                raise PayloadValidationError("E_SCHEMA", "Field 'sensor2.volts' must be a finite number")
            mq135_volts = float(s2["volts"])
        esp32_temp_min: Optional[float] = None
        esp32_temp_max: Optional[float] = None
        if "min" in raw and raw["min"] is not None:
            if not _is_strict_number(raw["min"]):
                raise PayloadValidationError("E_SCHEMA", "Field 'min' must be a finite number")
            esp32_temp_min = float(raw["min"])
        if "max" in raw and raw["max"] is not None:
            if not _is_strict_number(raw["max"]):
                raise PayloadValidationError("E_SCHEMA", "Field 'max' must be a finite number")
            esp32_temp_max = float(raw["max"])
        if (
            esp32_temp_min is not None
            and esp32_temp_max is not None
            and esp32_temp_min > esp32_temp_max
        ):
            raise PayloadValidationError("E_RANGE", "Field 'min' cannot exceed 'max'")
        effective_temp_valid = temp_val is not None
        reactor_temp = temp_val
        status = 0 if effective_temp_valid else STATUS_SENSOR_FAULT
        samples_val: Optional[int] = None
    else:
        missing = [field for field in ESP32_REQUIRED_FIELDS if field not in raw]
        if missing:
            raise PayloadValidationError(
                "E_SCHEMA", f"Missing required ESP32 fields: {', '.join(missing)}"
            )

        temp_valid_raw = raw["temperature_valid"]
        if not isinstance(temp_valid_raw, bool):
            raise PayloadValidationError("E_SCHEMA", "Field 'temperature_valid' must be a boolean")

        temp_val = _validate_temp_value(raw["temperature_c"], "temperature_c")
        if not temp_valid_raw or temp_val is None:
            reactor_temp = None
            effective_temp_valid = False
            status = STATUS_SENSOR_FAULT
        else:
            reactor_temp = temp_val
            effective_temp_valid = True
            status = 0

        mq4_pct = _validate_percent_value(raw["mq4_trend_percent"], "mq4_trend_percent")
        mq135_pct = _validate_percent_value(raw["mq135_trend_percent"], "mq135_trend_percent")
        mq4_volts = None
        mq135_volts = None
        esp32_temp_min = None
        esp32_temp_max = None

        samples_raw = raw["samples"]
        if not _is_strict_int(samples_raw):
            raise PayloadValidationError("E_SCHEMA", "Field 'samples' must be an integer")
        if samples_raw < 0 or samples_raw > 1000:
            raise PayloadValidationError(
                "E_RANGE", f"Field 'samples' ({samples_raw}) outside range [0, 1000]"
            )
        samples_val = samples_raw

    return {
        "device_id": device_id,
        "fw_version": ESP32_FW_VERSION,
        "ts": None,
        "ts_source": "unsynchronized",
        "uptime_s": 0,
        "data_source": "real",
        "reactor_temp": reactor_temp,
        "mq4_mv": None,
        "mq135_mv": None,
        "temperature_valid": effective_temp_valid,
        "samples": samples_val,
        "mq4_trend_percent": mq4_pct,
        "mq135_trend_percent": mq135_pct,
        "mq4_volts": mq4_volts,
        "mq135_volts": mq135_volts,
        "esp32_temp_min": esp32_temp_min,
        "esp32_temp_max": esp32_temp_max,
        "status": status,
    }


def insert_polled_reading(
    conn: sqlite3.Connection,
    adapted: dict[str, Any],
    now_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Allocate monotonic sequence number in a transaction and persist an ESP32 reading.
    Applies linear DS18B20 calibration (gain * raw + offset) when temp_cal_approved is true.
    """
    dt = now_dt or datetime.now(timezone.utc)
    now_iso = dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    device_id = adapted["device_id"]
    config = get_all_config(conn)

    reactor_temp = adapted["reactor_temp"]
    if reactor_temp is not None and bool(config.get("temp_cal_approved")):
        gain = float(config["temp_cal_gain"]) if config.get("temp_cal_gain") is not None else 1.0
        offset = float(config["temp_cal_offset"]) if config.get("temp_cal_offset") is not None else 0.0
        reactor_temp = round(float(reactor_temp) * gain + offset, 2)

    # BEGIN IMMEDIATE acquires the SQLite write lock before computing MAX(seq) + 1
    conn.execute("BEGIN IMMEDIATE")
    try:
        seq_row = conn.execute(
            """
            SELECT COALESCE(MAX(seq), 0) AS max_seq
            FROM readings
            WHERE device_id = ? AND data_source = 'real'
            """,
            (device_id,),
        ).fetchone()
        next_seq = int(seq_row["max_seq"]) + 1

        cur = conn.execute(
            """
            INSERT INTO readings (
                device_id, fw_version, seq, ts, received_at, effective_ts,
                ts_source, uptime_s, data_source, reactor_temp, mq4_mv, mq135_mv,
                temperature_valid, samples, mq4_trend_percent, mq135_trend_percent,
                mq4_volts, mq135_volts, esp32_temp_min, esp32_temp_max, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                device_id,
                adapted["fw_version"],
                next_seq,
                None,
                now_iso,
                now_iso,
                "unsynchronized",
                adapted["uptime_s"],
                "real",
                reactor_temp,
                None,
                None,
                1 if adapted["temperature_valid"] else 0,
                adapted["samples"],
                adapted["mq4_trend_percent"],
                adapted["mq135_trend_percent"],
                adapted.get("mq4_volts"),
                adapted.get("mq135_volts"),
                adapted.get("esp32_temp_min"),
                adapted.get("esp32_temp_max"),
                adapted["status"],
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    if adapted.get("esp32_temp_min") is not None and adapted.get("esp32_temp_max") is not None:
        update_config_values(
            conn,
            {
                "temp_alarm_min_c": adapted["esp32_temp_min"],
                "temp_alarm_max_c": adapted["esp32_temp_max"],
            },
            "esp32_firmware",
        )

    row = conn.execute("SELECT * FROM readings WHERE id = ?", (cur.lastrowid,)).fetchone()
    evaluate_alerts_for_device(conn, "real", device_id, now_utc=dt, poller_offline=False)
    return serialize_reading_row(row) or {}


class ESP32Poller:
    """Async background + on-demand HTTP GET /data poller for the physical ESP32."""

    def __init__(
        self,
        settings: Settings,
        client_factory: Optional[Callable[[float], httpx.AsyncClient]] = None,
    ) -> None:
        self.settings = settings
        self._client_factory = client_factory
        self._poll_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._running = False

        self.device_id: str = settings.esp32_device_id
        self.esp32_url: str = normalize_esp32_base_url(settings.esp32_url)
        self.polling_enabled: bool = settings.esp32_poll_enabled
        self.poll_interval_seconds: int = settings.esp32_poll_interval_s
        self.timeout_seconds: float = settings.esp32_timeout_s

        self.connection_status: str = "WAITING_FOR_FIRST_READING"
        self.poll_in_progress: bool = False
        self.last_successful_poll: Optional[str] = None
        self.last_failed_poll: Optional[str] = None
        self.last_error: Optional[str] = None
        self.last_received_reading: Optional[dict[str, Any]] = None

    def load_persisted_config(self) -> None:
        """Load admin-saved device polling overrides and latest real reading from SQLite."""
        conn = get_connection(self.settings.db_path)
        try:
            cfg = get_all_config(conn)
            if isinstance(cfg.get("esp32_url"), str) and cfg["esp32_url"].strip():
                self.esp32_url = normalize_esp32_base_url(cfg["esp32_url"])
            if isinstance(cfg.get("esp32_device_id"), str) and cfg["esp32_device_id"].strip():
                self.device_id = cfg["esp32_device_id"].strip()
            if isinstance(cfg.get("esp32_poll_enabled"), bool):
                self.polling_enabled = cfg["esp32_poll_enabled"]
            if cfg.get("esp32_poll_interval_s") is not None:
                self.poll_interval_seconds = max(5, int(cfg["esp32_poll_interval_s"]))
            if cfg.get("esp32_timeout_s") is not None:
                self.timeout_seconds = max(1.0, float(cfg["esp32_timeout_s"]))

            latest_row = conn.execute(
                """
                SELECT * FROM readings
                WHERE data_source = 'real' AND device_id = ?
                ORDER BY effective_ts DESC, seq DESC
                LIMIT 1
                """,
                (self.device_id,),
            ).fetchone()
            if latest_row is not None and self.last_received_reading is None:
                self.last_received_reading = serialize_reading_row(latest_row)
        finally:
            conn.close()

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory(self.timeout_seconds)
        return httpx.AsyncClient(timeout=self.timeout_seconds)

    def get_config(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "esp32_url": self.esp32_url,
            "data_endpoint": build_esp32_data_url(self.esp32_url),
            "polling_enabled": self.polling_enabled,
            "poll_interval_seconds": self.poll_interval_seconds,
            "timeout_seconds": self.timeout_seconds,
        }

    def get_status(self) -> dict[str, Any]:
        temp_valid: Optional[bool] = None
        if self.last_received_reading is not None:
            tv = self.last_received_reading.get("temperature_valid")
            if tv is not None:
                temp_valid = bool(tv)
            else:
                temp_valid = self.last_received_reading.get("reactor_temp") is not None

        connected = self.connection_status == "ONLINE"
        sensor_fault = bool(connected and temp_valid is False)

        if self.poll_in_progress and self.last_successful_poll is None and self.last_failed_poll is None:
            status = "CONNECTING"
        elif self.connection_status == "OFFLINE":
            status = "OFFLINE"
        elif connected:
            status = "SENSOR_FAULT" if sensor_fault else "ONLINE"
        else:
            status = "WAITING_FOR_FIRST_READING"

        return {
            "device_id": self.device_id,
            "esp32_url": self.esp32_url,
            "data_endpoint": build_esp32_data_url(self.esp32_url),
            "status": status,
            "connection_status": self.connection_status,
            "connected": connected,
            "polling_enabled": self.polling_enabled,
            "poll_in_progress": self.poll_in_progress,
            "temperature_valid": temp_valid,
            "sensor_fault": sensor_fault,
            "last_successful_poll": self.last_successful_poll,
            "last_failed_poll": self.last_failed_poll,
            "last_error": self.last_error,
            "last_received_reading": self.last_received_reading,
            "poll_interval_seconds": self.poll_interval_seconds,
            "timeout_seconds": self.timeout_seconds,
        }

    def start(self) -> None:
        self._running = True
        if self.polling_enabled and (self._task is None or self._task.done()):
            self._wake_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._running = False
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def update_config(
        self,
        *,
        updated_by: str,
        esp32_url: Optional[str] = None,
        polling_enabled: Optional[bool] = None,
        poll_interval_seconds: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
        device_id: Optional[str] = None,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if esp32_url is not None:
            validated_url = validate_esp32_base_url(esp32_url)
            self.esp32_url = validated_url
            updates["esp32_url"] = validated_url
        if polling_enabled is not None:
            self.polling_enabled = bool(polling_enabled)
            updates["esp32_poll_enabled"] = self.polling_enabled
        if poll_interval_seconds is not None:
            self.poll_interval_seconds = max(5, int(poll_interval_seconds))
            updates["esp32_poll_interval_s"] = self.poll_interval_seconds
        if timeout_seconds is not None:
            self.timeout_seconds = max(1.0, float(timeout_seconds))
            updates["esp32_timeout_s"] = self.timeout_seconds
        if device_id is not None:
            clean_id = device_id.strip()
            if not clean_id:
                raise ValueError("device_id cannot be empty.")
            self.device_id = clean_id
            updates["esp32_device_id"] = clean_id

        if updates:
            conn = get_connection(self.settings.db_path)
            try:
                update_config_values(conn, updates, updated_by)
            finally:
                conn.close()

        if self._running:
            if self.polling_enabled:
                if self._task is None or self._task.done():
                    self._wake_event.clear()
                    self._task = asyncio.create_task(self._run_loop())
                else:
                    self._wake_event.set()
            else:
                self._wake_event.set()

        return self.get_config()

    async def _run_loop(self) -> None:
        while self._running and self.polling_enabled:
            try:
                await self.poll_once(trigger="background", fail_if_busy=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unexpected error in ESP32 polling loop: %s", exc)

            if not self._running or not self.polling_enabled:
                break

            try:
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=float(self.poll_interval_seconds),
                )
                self._wake_event.clear()
            except asyncio.TimeoutError:
                continue

    def _record_failure(
        self,
        *,
        error_msg: str,
        now_dt: datetime,
        rejected_payload: Any = None,
        reason_code: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> None:
        now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self.connection_status = "OFFLINE"
        self.last_failed_poll = now_iso
        self.last_error = error_msg
        logger.warning("ESP32 poll failed (%s): %s", self.device_id, error_msg)

        conn = get_connection(self.settings.db_path)
        try:
            if reason_code is not None:
                conn.execute(
                    """
                    INSERT INTO rejected_messages (device_id, data_source, received_at, payload, reason_code, detail)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        self.device_id,
                        "real",
                        now_iso,
                        redact_payload(rejected_payload),
                        reason_code,
                        detail or error_msg,
                    ),
                )
                conn.commit()
                evaluate_alerts_for_device(
                    conn, "real", self.device_id, now_utc=now_dt, poller_offline=True
                )
            else:
                set_controller_offline_alert(
                    conn, "real", self.device_id, error_msg, now_iso
                )
        finally:
            conn.close()

    async def poll_once(
        self, trigger: str = "background", fail_if_busy: bool = False
    ) -> dict[str, Any]:
        """Execute a single non-overlapping HTTP GET /data poll against the ESP32."""
        if self._poll_lock.locked():
            if fail_if_busy:
                raise PollInProgressError("A device poll is already in progress.")
            return {
                "ok": False,
                "skipped": True,
                "trigger": trigger,
                "reading": None,
                "error": "Poll already in progress",
                "device_status": self.get_status(),
            }

        async with self._poll_lock:
            endpoint = build_esp32_data_url(self.esp32_url)
            if not endpoint:
                now_dt = datetime.now(timezone.utc)
                self._record_failure(error_msg="ESP32 URL is not configured.", now_dt=now_dt)
                return {
                    "ok": False,
                    "trigger": trigger,
                    "reading": None,
                    "error": self.last_error,
                    "device_status": self.get_status(),
                }

            self.poll_in_progress = True
            now_dt = datetime.now(timezone.utc)
            try:
                async with self._build_client() as client:
                    resp = await client.get(endpoint)
                if resp.status_code != 200:
                    self._record_failure(
                        error_msg=f"ESP32 returned HTTP {resp.status_code} from {endpoint}",
                        now_dt=now_dt,
                    )
                    return {
                        "ok": False,
                        "trigger": trigger,
                        "reading": None,
                        "error": self.last_error,
                        "device_status": self.get_status(),
                    }

                try:
                    payload = resp.json()
                except (ValueError, json.JSONDecodeError) as exc:
                    self._record_failure(
                        error_msg=f"ESP32 returned malformed JSON: {exc}",
                        now_dt=now_dt,
                        rejected_payload=resp.text[:1000],
                        reason_code="E_SCHEMA",
                        detail=f"Malformed JSON from ESP32 /data: {exc}",
                    )
                    return {
                        "ok": False,
                        "trigger": trigger,
                        "reading": None,
                        "error": self.last_error,
                        "device_status": self.get_status(),
                    }

                try:
                    adapted = adapt_esp32_payload(payload, self.device_id)
                except PayloadValidationError as exc:
                    self._record_failure(
                        error_msg=f"Invalid ESP32 payload ({exc.reason_code}): {exc.detail}",
                        now_dt=now_dt,
                        rejected_payload=payload,
                        reason_code=exc.reason_code,
                        detail=exc.detail,
                    )
                    return {
                        "ok": False,
                        "trigger": trigger,
                        "reading": None,
                        "error": self.last_error,
                        "device_status": self.get_status(),
                    }

                conn = get_connection(self.settings.db_path)
                try:
                    inserted = insert_polled_reading(conn, adapted, now_dt=now_dt)
                finally:
                    conn.close()

                now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                self.connection_status = "ONLINE"
                self.last_successful_poll = now_iso
                self.last_error = None
                self.last_received_reading = inserted

                return {
                    "ok": True,
                    "trigger": trigger,
                    "reading": inserted,
                    "error": None,
                    "device_status": self.get_status(),
                }
            except httpx.TimeoutException:
                self._record_failure(
                    error_msg=f"Request timed out after {self.timeout_seconds}s connecting to {endpoint}",
                    now_dt=now_dt,
                )
                return {
                    "ok": False,
                    "trigger": trigger,
                    "reading": None,
                    "error": self.last_error,
                    "device_status": self.get_status(),
                }
            except httpx.RequestError as exc:
                self._record_failure(
                    error_msg=f"Unable to reach ESP32 at {endpoint}: {exc}",
                    now_dt=now_dt,
                )
                return {
                    "ok": False,
                    "trigger": trigger,
                    "reading": None,
                    "error": self.last_error,
                    "device_status": self.get_status(),
                }
            finally:
                self.poll_in_progress = False
