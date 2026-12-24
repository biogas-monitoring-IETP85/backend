# Biogas Monitoring Backend

FastAPI backend, SQLite persistence, analytics, rule-based alerting, simulator tools, and CSV/backup utilities for the **Real-Time Biogas Quality Monitoring and H₂S Removal** system (AASTU Group 85, IETP4115).

> **Note:** Hardware sensors, ESP32 pin assignments, and calibration curves remain subject to Software 1 / Electrical / Chemical Engineering sign-off. All current automated and simulator checks validate the backend contract using `simulated` and `replay` payloads rather than live hardware.

## Directory Structure

```text
backend/
├── app/               # FastAPI application, API routes, validation, analytics, alerts, DB
├── contracts/         # Shared data dictionary (data_dictionary.json) & API contract
├── simulator/         # Synthetic generator & JSONL replay CLI tools
├── scripts/           # SQLite backup and restore CLI utility
├── tests/             # Automated pytest API and service tests
├── docs/              # Dependency register and test plan
├── data/              # Local SQLite database (gitignored)
├── backups/           # Verified SQLite backup snapshots (gitignored)
├── main.py            # Local ASGI runner (`python main.py`)
├── pytest.ini
├── requirements.txt
├── .env.example
└── .gitignore
```

## First-Time Setup

1. Copy `.env.example` to `.env` inside `backend/` and set real keys in `BIOGAS_DEVICE_KEYS` (never commit `.env`):
   ```bat
   copy .env.example .env
   ```
2. Create and activate the local virtual environment inside `backend/`, then install dependencies:
   ```bat
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

## Configuration (`.env`)

- `BIOGAS_HOST` / `BIOGAS_PORT`: Server bind address and port (default `0.0.0.0:8000`).
- `BIOGAS_DB_PATH`: SQLite file path relative to `backend/` or absolute (default `data/biogas.db`).
- `BIOGAS_BACKUP_DIR`: Backup directory relative to `backend/` or absolute (default `backups`).
- `FRONTEND_DIST_DIR`: Path to the built frontend static directory (`../frontend/dist` by default when `backend/` and `frontend/` are sibling folders; set to blank to disable static serving when deployed as an API-only service).
- `BIOGAS_DEVICE_KEYS`: JSON map of authorized `device_id` -> `X-API-Key` values.
- `BIOGAS_CORS_ORIGINS`: Comma-separated allowed frontend origins for separate dev/production hosting.

## Running the Backend

From `backend/`:
```bat
python main.py
```
Or explicitly with Uvicorn:
```bat
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### Frontend Integration
- **Development mode**: Run the Vite dev server inside `../frontend` (`npm run dev` on port `3000`); Vite proxies `/api/*` requests to `http://127.0.0.1:8000`.
- **Single-port production serving**: Build the frontend inside `../frontend` (`npm run build`), then start `backend/main.py`. When `FRONTEND_DIST_DIR` resolves to an existing directory (default `../frontend/dist`), FastAPI mounts it at `/` while serving API routes under `/api/v1/*`.
- **API-only / separate deployment**: Leave `FRONTEND_DIST_DIR=` empty (or deploy `backend/` standalone without a sibling `frontend/dist/`) and configure `BIOGAS_CORS_ORIGINS` with your frontend origin.

## Automated Tests

From `backend/`:
```bat
pytest
```
Notice that `tests/test_api_and_services.py` tests API endpoints, validation, alerts, mode isolation (`real` / `simulated` / `replay`), analytics, backups, and simulator modules in isolation using temporary SQLite databases.

## Simulator & Replay Tools (Non-Hardware Testing)

With the backend running on `http://127.0.0.1:8000`, run from `backend/` (uses `SIM-01` key from `backend/.env`, `BIOGAS_SIM_API_KEY`, or `--api-key`):
```bat
python simulator\generate.py --scenario normal --count 15
python simulator\replay.py
```
Available `--scenario` options in `simulator/generate.py`: `normal`, `fault`, `temp_high`, `delay`, `unsynced`, `warmup`. All generated records are strictly tagged `simulated` or `replay` so they never mix with `real` device data.

## SQLite Backups

From `backend/`:
```bat
python scripts\backup_tool.py backup --tag manual
python scripts\backup_tool.py restore backups\<backup-file>.db
```
