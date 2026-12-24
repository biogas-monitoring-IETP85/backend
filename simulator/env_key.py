"""Helper to resolve local simulator API key from CLI arg, env var, or .env."""

from __future__ import annotations

import json
import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def resolve_api_key(explicit_key: str, device_id: str = "SIM-01") -> str:
    if explicit_key:
        return explicit_key
    env_key = os.environ.get("BIOGAS_SIM_API_KEY", "").strip()
    if env_key:
        return env_key

    env_path = BACKEND_ROOT / ".env"
    if env_path.is_file():
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "BIOGAS_DEVICE_KEYS":
                try:
                    mapping = json.loads(v.strip())
                    if isinstance(mapping, dict) and device_id in mapping:
                        return str(mapping[device_id])
                except json.JSONDecodeError:
                    pass
    return ""
