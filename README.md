# Biogas Monitoring Backend

FastAPI backend, SQLite persistence, role-based user authentication, analytics, rule-based alerting, simulator tools, and CSV/backup utilities for the **Real-Time Biogas Quality Monitoring and H₂S Removal** system (AASTU Group 85, IETP4115).

> **Note:** Hardware sensors, ESP32 pin assignments, and calibration curves remain subject to Software 1 / Electrical / Chemical Engineering sign-off. Current automated and simulator checks validate the backend contract using `simulated` and `replay` payloads rather than live hardware.

## Runtime & Directory Structure

- **Python Runtime:** `3.12.9` (pinned in `.python-version` for Render)

```text
backend/
├── app/               # FastAPI app, routes, auth, validation, analytics, alerts, DB
├── contracts/         # Shared data dictionary (data_dictionary.json) & API contract
├── simulator/         # Synthetic generator & JSONL replay CLI tools
├── scripts/           # Admin setup (create_admin.py) & SQLite backup/restore utility
├── tests/             # Automated pytest API, auth/RBAC, and service tests
├── docs/              # Dependency register and test plan
├── data/              # Local SQLite database (gitignored)
├── backups/           # Verified SQLite backup snapshots (gitignored)
├── .python-version    # Pins Python 3.12.9
├── main.py            # ASGI runner (`python main.py`)
├── pytest.ini
├── requirements.txt
├── .env.example
└── .gitignore
```

## First-Time Local Setup

1. Copy `.env.example` to `.env` inside `backend/`, set `BIOGAS_DEVICE_KEYS`, and set a strong random `BIOGAS_AUTH_SECRET` (never commit `.env`):
   ```bat
   copy .env.example .env
   ```
2. Create and activate the local virtual environment inside `backend/`, then install dependencies:
   ```bat
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```
3. Create the **one-time initial Admin account** (prompts interactively for name, email, and hidden password; prevents duplicate initial Admins):
   ```bat
   python scripts\create_admin.py
   ```

## Authentication & Role Permissions

- **Viewer Self-Registration (`POST /api/v1/auth/register`):** Anyone can register as a `viewer` using full name, email, and password (minimum 8 chars with letters and numbers). Public registration always assigns `role="viewer"` and rejects duplicate emails.
- **Shared Login (`POST /api/v1/auth/login`):** Both `admin` and `viewer` log in with email and password; the backend verifies salted `scrypt` password hashes and determines the user's authoritative role from SQLite.
- **Viewer Permissions (Read-Only):** View dashboard KPIs, historical charts, alerts, feed/manual logs, configuration summary, daily/weekly/test-run reports, and CSV exports.
- **Admin Permissions:** All Viewer permissions plus updating configuration (`PUT /api/v1/config`), logging feed events/manual readings (`POST /api/v1/feed-events`, `POST /api/v1/manual-readings`), viewing rejected payloads (`GET /api/v1/rejected`), and creating/restoring backups (`GET/POST /api/v1/backups*`).
- **ESP32 Device Ingestion (`POST /api/v1/readings`):** Remains completely independent of human login and uses `X-API-Key` matched against `BIOGAS_DEVICE_KEYS`.

## Local Development Startup

From `backend/`:
```bat
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```
Or run `python main.py` (uses `BIOGAS_HOST`, `$PORT` or `BIOGAS_PORT` defaulting to `8000`, and `BIOGAS_RELOAD` defaulting to `false`).

## Render Production Deployment

- **Python Version:** `3.12.9` (`.python-version`)
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
- **Health Check Path:** `/api/v1/health` *(Note: `GET /` also returns HTTP `200` JSON when `FRONTEND_DIST_DIR` is empty or absent)*
- **Persistent Disk Mount Path:** `/var/data` *(Required for SQLite readings, user accounts, and backups to persist across deploys)*
- **Initial Render Admin Setup (No Shell / Render Free):** Set `BIOGAS_INITIAL_ADMIN_EMAIL` and `BIOGAS_INITIAL_ADMIN_PASSWORD` temporarily in Render Environment Variables before starting/redeploying. On startup, the backend checks SQLite and creates the initial Admin once only if no Admin account exists yet; once you log in and confirm it works, **remove both variables from Render**.
- **Initial Admin Setup (With Shell Access):** In local setups or environments with Shell access, `python scripts/create_admin.py` remains available and prompts interactively for name, email, and hidden password.

### Render Environment Variables

| Variable | Recommended Value | Notes |
|---|---|---|
| `PYTHON_VERSION` | `3.12.9` | Matches `.python-version` |
| `BIOGAS_HOST` | `0.0.0.0` | Bind interface |
| `BIOGAS_DB_PATH` | `/var/data/biogas.db` | Stored on Render Persistent Disk |
| `BIOGAS_BACKUP_DIR` | `/var/data/backups` | Stored on Render Persistent Disk |
| `BIOGAS_MAX_BACKUPS` | `30` | Prunes oldest `.db` backups beyond limit; prevents duplicate daily backups across restarts |
| `FRONTEND_DIST_DIR` | *(empty)* | Disables static frontend mounting on API-only Render deployment |
| `BIOGAS_AUTH_SECRET` | `<strong-random-secret>` | HMAC signing key for user login tokens |
| `BIOGAS_SESSION_TTL_HOURS` | `24` | Login token lifetime in hours |
| `BIOGAS_INITIAL_ADMIN_EMAIL` | *(optional, temporary)* | One-time startup bootstrap email when no Admin exists (remove after setup) |
| `BIOGAS_INITIAL_ADMIN_PASSWORD` | *(optional, temporary)* | One-time startup bootstrap password when no Admin exists (remove after setup) |
| `BIOGAS_DOCS_ENABLED` | `false` | Disables `/docs`, `/redoc`, and `/openapi.json` in production (auto-enabled locally) |
| `BIOGAS_DEVICE_KEYS` | `{"DIG-01":"<strong-key>","SIM-01":"<strong-key>"}` | Device ingestion `X-API-Key` mapping for `POST /api/v1/readings` |
| `BIOGAS_CORS_ORIGINS` | `https://<your-vercel-app>.vercel.app,http://localhost:3000` | Explicit allowed browser origins (`*` rejected; `allow_credentials=False`) |
| `BIOGAS_CORS_ORIGIN_REGEX` | *(optional)* | Optional safe regex for preview origins |
| `BIOGAS_DAILY_BACKUP_ENABLED` | `true` | Runs verified online SQLite backup once per UTC day |
| `BIOGAS_INTERNET_CHECK_ENABLED` | `false` | Keep `false` on cloud/offline servers |

## Automated Tests

From `backend/`:
```bat
pytest -p no:cacheprovider -v
```

## Simulator & Replay Tools (Non-Hardware Testing)

Run from `backend/` against a local or deployed backend URL (`--url`):
```bat
python simulator\generate.py --scenario normal --count 15
python simulator\replay.py
```
Available `--scenario` options in `simulator/generate.py`: `normal`, `warmup`, `sensor_disconnect`, `dropout_backlog`, `out_of_range`, `duplicate`, `invalid_payload`, `transmission_stop`.
