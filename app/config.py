"""Server configuration and .env loading."""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = BACKEND_ROOT / "contracts"
SHARED_DICT_PATH = CONTRACTS_DIR / "data_dictionary.json"
DEFAULT_FRONTEND_DIST = "../frontend/dist"
FRONTEND_DIR = (BACKEND_ROOT / DEFAULT_FRONTEND_DIST).resolve()


def _load_dotenv_if_present() -> None:
    env_path = BACKEND_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip())


def normalize_esp32_base_url(raw_url: str) -> str:
    """Normalize an ESP32 base URL without trailing slash or duplicate /data suffix."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/data"):
        cleaned = cleaned[:-5].rstrip("/")
    return cleaned


def validate_esp32_base_url(raw_url: str) -> str:
    """Validate and normalize an ESP32 HTTP(S) base URL."""
    cleaned = normalize_esp32_base_url(raw_url)
    if not cleaned:
        raise ValueError("ESP32 URL cannot be empty.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("ESP32 URL must be a valid http:// or https:// URL (e.g. http://192.168.1.105).")
    if parsed.username or parsed.password:
        raise ValueError("ESP32 URL must not include embedded credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("ESP32 URL must not include query parameters or fragments.")
    if parsed.path not in ("", "/"):
        raise ValueError("ESP32 URL should be the device base address (e.g. http://192.168.1.105), without extra paths.")
    return cleaned


def build_esp32_data_url(base_url: str) -> str:
    """Build the final /data endpoint URL without duplicating path segments."""
    normalized = normalize_esp32_base_url(base_url)
    if not normalized:
        return ""
    return f"{normalized}/data"


@lru_cache(maxsize=1)
def load_data_dictionary() -> dict[str, Any]:
    return json.loads(SHARED_DICT_PATH.read_text(encoding="utf-8"))


class Settings:
    def __init__(self) -> None:
        _load_dotenv_if_present()
        self.host: str = os.environ.get("BIOGAS_HOST", "0.0.0.0")
        port_raw = os.environ.get("PORT") or os.environ.get("BIOGAS_PORT") or "8000"
        self.port: int = int(port_raw)
        self.reload: bool = os.environ.get("BIOGAS_RELOAD", "false").lower() == "true"

        db_rel = os.environ.get("BIOGAS_DB_PATH", "data/biogas.db")
        self.db_path: Path = self._resolve_path(db_rel)

        backup_rel = os.environ.get("BIOGAS_BACKUP_DIR", "backups")
        self.backup_dir: Path = self._resolve_path(backup_rel)

        frontend_dist_raw = os.environ.get("FRONTEND_DIST_DIR", DEFAULT_FRONTEND_DIST).strip()
        self.frontend_dist_dir: Path | None = (
            self._resolve_path(frontend_dist_raw) if frontend_dist_raw else None
        )

        raw_keys = os.environ.get("BIOGAS_DEVICE_KEYS", "{}")
        try:
            parsed = json.loads(raw_keys)
            self.device_keys: dict[str, str] = {
                str(k): str(v) for k, v in parsed.items()
            } if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            self.device_keys = {}

        self.internet_check_enabled: bool = (
            os.environ.get("BIOGAS_INTERNET_CHECK_ENABLED", "false").lower() == "true"
        )
        self.internet_check_url: str = os.environ.get(
            "BIOGAS_INTERNET_CHECK_URL", "https://clients3.google.com/generate_204"
        )
        self.daily_backup_enabled: bool = (
            os.environ.get("BIOGAS_DAILY_BACKUP_ENABLED", "true").lower() == "true"
        )
        self.max_backups: int = int(os.environ.get("BIOGAS_MAX_BACKUPS", "30"))

        # Physical ESP32 HTTP polling configuration
        self.esp32_poll_enabled: bool = (
            os.environ.get("BIOGAS_ESP32_POLL_ENABLED", "true").strip().lower()
            in ("true", "1", "yes")
        )
        self.esp32_url: str = normalize_esp32_base_url(
            os.environ.get("BIOGAS_ESP32_URL", "http://192.168.1.105")
        )
        self.esp32_device_id: str = (
            os.environ.get("BIOGAS_ESP32_DEVICE_ID", "DIG-01").strip() or "DIG-01"
        )
        self.esp32_poll_interval_s: int = max(
            5, int(os.environ.get("BIOGAS_ESP32_POLL_INTERVAL_S", "60"))
        )
        self.esp32_timeout_s: float = max(
            1.0, float(os.environ.get("BIOGAS_ESP32_TIMEOUT_S", "5"))
        )

        self.auth_secret: str = os.environ.get("BIOGAS_AUTH_SECRET", "").strip()
        self.session_ttl_hours: int = int(os.environ.get("BIOGAS_SESSION_TTL_HOURS", "24"))
        self.initial_admin_email: str = os.environ.get("BIOGAS_INITIAL_ADMIN_EMAIL", "").strip()
        self.initial_admin_password: str = os.environ.get("BIOGAS_INITIAL_ADMIN_PASSWORD", "")

        raw_docs = os.environ.get("BIOGAS_DOCS_ENABLED", "").strip().lower()
        if raw_docs in ("true", "1", "yes"):
            self.docs_enabled: bool = True
        elif raw_docs in ("false", "0", "no"):
            self.docs_enabled: bool = False
        else:
            is_prod = bool(
                os.environ.get("RENDER")
                or os.environ.get("PORT")
                or os.environ.get("BIOGAS_ENV", "").strip().lower() == "production"
            )
            self.docs_enabled = not is_prod

        raw_origins = os.environ.get(
            "BIOGAS_CORS_ORIGINS",
            "http://127.0.0.1:3000,http://localhost:3000,http://127.0.0.1:5173,http://localhost:5173",
        )
        # Reject unrestricted wildcard origins ('*') for browser security
        self.cors_origins: list[str] = [
            o.strip() for o in raw_origins.split(",") if o.strip() and o.strip() != "*"
        ]
        raw_regex = os.environ.get("BIOGAS_CORS_ORIGIN_REGEX", "").strip()
        self.cors_origin_regex: str | None = raw_regex or None

    @staticmethod
    def _resolve_path(raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (BACKEND_ROOT / p).resolve()


def get_settings() -> Settings:
    return Settings()
