# Shared API Contract (SRS v1.1)

Base URL (local demonstration network): `http://<server-ip>:8000`

All device/simulator ingestion requests require the `X-API-Key` header matching the configured key for `device_id` in `BIOGAS_DEVICE_KEYS`.

## 1. Device & Simulator Ingestion

### `POST /api/v1/readings`
Accepts either a single reading JSON object or a JSON array of reading objects (batch transfer, FR-052).

#### Headers
- `Content-Type: application/json`
- `X-API-Key: <device-api-key>`

#### Reading Object Schema (`backend/contracts/data_dictionary.json`)
```json
{
  "device_id": "DIG-01",
  "fw_version": "1.0.0",
  "seq": 1042,
  "ts": "2026-12-05T09:30:00Z",
  "ts_source": "ntp",
  "uptime_s": 86400,
  "data_source": "real",
  "reactor_temp": 33.4,
  "mq4_mv": 1480.0,
  "mq135_mv": 920.0,
  "status": 0
}
```
Optional field: `"units": {"reactor_temp": "degC", "mq4_mv": "mV", "mq135_mv": "mV", "uptime_s": "s"}`. If omitted, default contract units are assumed; if provided with mismatched units, `E_UNIT` is returned.

#### Responses
- `200 OK`: All items accepted or recognized as duplicates (idempotent on `(device_id, data_source, seq)`).
  ```json
  {
    "status": "ok",
    "accepted": 1,
    "duplicates": 0,
    "results": [{"seq": 1042, "outcome": "accepted", "effective_ts": "2026-12-05T09:30:00Z"}]
  }
  ```
- `400 Bad Request`: Validation error. Payload is persisted to `rejected_messages` with redacted credentials (`X-API-Key` is not stored in plaintext).
  ```json
  {
    "status": "rejected",
    "reason_code": "E_RANGE",
    "detail": "reactor_temp=120.0 outside hard range [-20.0, 100.0]"
  }
  ```
  Reason codes: `E_SCHEMA`, `E_RANGE`, `E_SOURCE`, `E_TS`, `E_UNIT`.
- `401 Unauthorized`: Missing or invalid `X-API-Key` (`E_AUTH`).

## 2. Human Authentication Endpoints

- `POST /api/v1/auth/register` *(Public, rate-limited)* — Self-registers a `viewer` account (`full_name`, `email`, `password`, `confirm_password`). Public registration never assigns `admin`.
- `POST /api/v1/auth/login` *(Public, rate-limited)* — Verifies `email` & `password` and returns `{access_token, token_type: "bearer", expires_at, user}`.
- `POST /api/v1/auth/logout` *(Authenticated: `viewer` | `admin`)* — Revokes the active bearer token.
- `GET /api/v1/auth/me` *(Authenticated: `viewer` | `admin`)* — Returns the authenticated user profile and DB-verified role.

## 3. Dashboard, Analytics & Operations Endpoints

All dashboard/analytics/report/export endpoints require `Authorization: Bearer <token>` and accept `data_source` (`real` | `simulated` | `replay`, default `real`) without mixing sources. Write, diagnostic, and backup routes require `role == "admin"`.

- `GET /api/v1/health` *(Public)*
  Returns server `status`, `server_time_utc`, `internet_check_enabled`, and `internet_connected`.
- `GET /api/v1/dashboard/current?data_source=real&device_id=...` *(Viewer | Admin)*
  Returns latest reading, decoded status bits, LED state (`NORMAL`/`WARNING`/`ERROR`), device online/offline status, 6h temperature trend (withheld if < 6h valid data), 1h temperature rate of change (withheld across gaps), daily gas `ESTIMATE` (withheld if parameters missing), retention countdown, days since last feed, latest `MANUAL` gas-bag volume, active alerts, and internet link status.
- `GET /api/v1/readings/history?data_source=real&start=...&end=...&device_id=...&limit=...` *(Viewer | Admin)*
  Returns ordered readings plus detected gap intervals (`gaps`) so charts never interpolate across missing data.
- `GET /api/v1/alerts?data_source=real&include_cleared=true` *(Viewer | Admin)*
  Returns alerts strictly scoped to `data_source`.
- `GET /api/v1/rejected?limit=...` *(Admin only)*
  Returns recent validation rejections from `rejected_messages` with redacted payload snapshots and reason codes.
- `GET /api/v1/feed-events` *(Viewer | Admin)* & `POST /api/v1/feed-events` *(Admin only)*
  List and record feed / seeding / stage events.
- `GET /api/v1/manual-readings` *(Viewer | Admin)* & `POST /api/v1/manual-readings` *(Admin only)*
  List and record `MANUAL` gas-bag volume readings (`L`), manual pH/temperature checks, and daily operator log entries.
- `GET /api/v1/config` *(Viewer | Admin)* & `PUT /api/v1/config` *(Admin only)*
  Get and update runtime configuration (Chemical Engineering temperature limits, seeding date, stage duration, feed mass, `f_VS`, `Y`, `RT`, intervals) with audit metadata.
- `GET /api/v1/reports/summary?data_source=real&period=daily|weekly&date=...` *(Viewer | Admin)*
  Returns min/max/mean temperature, message count, gap count/duration, alerts, and operator log entries.
- `GET /api/v1/reports/test-run?data_source=real&start=...&end=...` *(Viewer | Admin)*
  Returns device uptime summary and manual-vs-sensor temperature comparison.
- `GET /api/v1/export/csv?data_source=real&start=...&end=...` *(Viewer | Admin)*
  Downloads CSV with explicit `data_source` column and unit headers in every row.
- `GET /api/v1/backups`, `POST /api/v1/backups`, & `POST /api/v1/backups/restore` *(Admin only)*
  Lists verified SQLite backups, creates a new verified backup, or validates and restores an existing `.db` backup file.

## 4. Physical ESP32 HTTP Polling Integration (`GET /data`)

The backend polls the physical ESP32 HTTP server over the local Wi-Fi network at `http://<esp32-ip>/data` (default every 60s, timeout 5s, no `X-API-Key` required from the ESP32).

### ESP32 Payload (`GET /data`)
```json
{
  "temperature": 29.88,
  "light": "green",
  "min": 15,
  "max": 40,
  "sensor1": {"name": "MQ-4 (methane)", "value": 100.000, "unit": "%", "volts": 6.290},
  "sensor2": {"name": "MQ-135 (air quality)", "value": 100.000, "unit": "%", "volts": 6.290}
}
```

### Field Mapping
| ESP32 Field | Stored DB / API Field | Unit / Notes |
|---|---|---|
| `temperature` | `reactor_temp` & `temperature_valid` | `°C` (`null` sets `temperature_valid=false` and `SENSOR_FAULT`) |
| `min` / `max` | `esp32_temp_min` / `esp32_temp_max` | `°C` target band; automatically synced to `temp_alarm_min_c` / `temp_alarm_max_c` |
| `sensor1.value` / `sensor1.volts` | `mq4_trend_percent` / `mq4_volts` | `%` normalized MQ-4 signal and module `V` (not calibrated CH₄) |
| `sensor2.value` / `sensor2.volts` | `mq135_trend_percent` / `mq135_volts` | `%` normalized MQ-135 signal and module `V` (not calibrated gas / H₂S ppm) |

The backend assigns `data_source="real"`, monotonic transactional `seq`, `ts=null`, `ts_source="unsynchronized"`, `received_at` / `effective_ts` in UTC, and uses the 60s ESP32 polling interval and `30.0–35.0 °C` default temperature limits. Physical LED state on the ESP32 (`30–35 °C` local green/red) is not remotely measured, so `dashboard/current?data_source=real` returns `led_state: null` and `decoded_status: []`, and `export/csv?data_source=real` exports only actual ESP32 fields (`temperature_valid`, `temperature_c (degC)`, `mq4_trend_percent (%)`, `mq135_trend_percent (%)`, `samples`).

### Device Management Endpoints
- `GET /api/v1/device/status` *(Viewer | Admin)* — Returns runtime ESP32 connection state (`CONNECTING`, `ONLINE`, `OFFLINE`, `WAITING_FOR_FIRST_READING`, `SENSOR_FAULT`), `connected`, `temperature_valid`, `sensor_fault`, `last_successful_poll`, `last_failed_poll`, `last_error`, and `poll_interval_seconds`.
- `POST /api/v1/device/poll` *(Admin only)* — Triggers an immediate non-overlapping ESP32 poll (`409 Conflict` if a poll is already running).
- `GET /api/v1/device/config` *(Viewer | Admin)* — Returns current `device_id`, `esp32_url`, `data_endpoint`, `polling_enabled`, `poll_interval_seconds`, and `timeout_seconds` (never exposes secrets).
- `PUT /api/v1/device/config` *(Admin only)* — Validates and updates the ESP32 URL/IP and polling settings, persists them in SQLite `configuration`, and applies them immediately to the background poller.
