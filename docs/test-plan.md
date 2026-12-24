# Test Plan & SRS Traceability (Section 11)

## 1. Automated Backend & Simulator Verification (`backend/tests/` & `backend/simulator/`)

These tests run locally without ESP32 hardware using FastAPI `TestClient`, temporary SQLite databases, and synthetic `simulated`/`replay` payloads:

- **TC-01 / TC-02 / TC-03 (Payload Field Semantics)**: Sensor null/fault handling (`SENSOR_FAULT`, bit `0`), warm-up flag handling (`WARMING_UP`, bit `5`), and temperature/ADC hard-range checks.
- **TC-06 / FR-056 (Authentication)**: Missing or invalid `X-API-Key` returns HTTP `401` (`E_AUTH`).
- **TC-07 / FR-055 (Validation & Rejection Log)**: Invalid schema, out-of-hard-range values, invalid `data_source`, malformed `ts`, and mismatched `units` return HTTP `400` (`E_SCHEMA`, `E_RANGE`, `E_SOURCE`, `E_TS`, `E_UNIT`) and persist redacted diagnostics to `rejected_messages`.
- **TC-08 / FR-057 (Idempotent Ingestion)**: Duplicate `(device_id, data_source, seq)` returns HTTP `200` with `duplicates >= 1` and does not insert duplicate rows.
- **TC-10 / FR-060 (Unsynchronized Timestamp Handling)**: `ts: null, ts_source: "unsynchronized"` stores server `received_at` as `effective_ts` while keeping `ts` null and `ts_source` intact.
- **TC-11 / FR-092..098 (Alert State Machine)**: Three consecutive sensor faults trigger `sensor_disconnected`; three consecutive out-of-range temperatures (when limits are configured) trigger `temp_out_of_range`; three rejected messages in 1 hour trigger `invalid_data`; offline timeout triggers `controller_offline`; alerts auto-clear when conditions resolve.
- **TC-12 / FR-074 / FR-097 (Source Isolation)**: `real`, `simulated`, and `replay` readings, alerts, reports, and CSV exports never mix across modes.
- **TC-13 / FR-085 / FR-089 / FR-090 (Gap-Aware Analytics)**: Historical gap detection (`gaps`), 6-hour trend withholding (< 6h or across gaps), and 1-hour rate-of-change withholding across gaps.
- **TC-14 / FR-101 (CSV Export)**: CSV export preserves `data_source` and unit columns on every row.
- **TC-15 / FR-069 / FR-070 (SQLite Backup & Restore)**: Online SQLite backup passes `PRAGMA integrity_check` and restores cleanly.

## 2. Firmware Unit Logic (`firmware/test/test_firmware_logic.cpp`)

Reference firmware logic tests cover LED priority (`ERROR > WARNING > NORMAL`), 5-sample median filter, and linear calibration. These require a PlatformIO toolchain/target environment to execute and are independent of Software 2's Python test suite.

## 3. Hardware Integration Tests Pending (Not Yet Executed on Live Hardware)

Real ESP32 + physical sensor integration has not yet been tested and requires Software 1, Electrical, and Chemical Engineering confirmation:

1. Confirm GPIO pin assignments for status LEDs and sensor buses (`OI-10`, `OI-17`, `OI-19`).
2. Confirm MQ-4 / MQ-135 hardware availability, supply voltage, divider scaling, and warm-up duration (`OI-03`, `OI-18`).
3. Calibrate DS18B20 temperature offset/gain against reference thermometer (`OI-04`).
4. Confirm Chemical Engineering reactor temperature limits (`OI-05`) and yield constants `f_VS` / `Y` (`OI-07`).
5. Execute end-to-end Wi-Fi POST, outage buffering, and replay verification using a real ESP32 posting `data_source="real"`.
