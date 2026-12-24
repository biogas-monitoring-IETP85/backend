"""Replay CLI that resends recorded JSONL readings as data_source='replay'."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from typing import Any

import requests

try:
    from .env_key import resolve_api_key
except ImportError:
    from env_key import resolve_api_key


def transform_for_replay(record: dict[str, Any], seq_override: int | None = None) -> dict[str, Any]:
    out = dict(record)
    # Keep original measurement timestamp `ts`, force data_source='replay'
    out["data_source"] = "replay"
    if seq_override is not None:
        out["seq"] = seq_override
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Biogas monitoring replay CLI")
    parser.add_argument(
        "jsonl_file",
        nargs="?",
        default=str(Path(__file__).resolve().parent / "scenarios" / "sample_replay.jsonl"),
        help="Path to recorded JSONL file (defaults to sample_replay.jsonl)",
    )
    parser.add_argument("--url", default="http://127.0.0.1:8000/api/v1/readings")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--interval-s", type=float, default=0.05)
    args = parser.parse_args()

    path = Path(args.jsonl_file)
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    first_device = json.loads(lines[0]).get("device_id", "SIM-01") if lines else "SIM-01"
    api_key = resolve_api_key(args.api_key, first_device)
    if not api_key:
        raise SystemExit("Error: no API key found (pass --api-key or configure .env)")

    headers = {"Content-Type": "application/json", "X-API-Key": api_key}

    for line in lines:
        raw = json.loads(line)
        payload = transform_for_replay(raw)
        resp = requests.post(args.url, json=payload, headers=headers, timeout=5)
        print(f"seq={payload.get('seq')} ts={payload.get('ts')} -> HTTP {resp.status_code}")
        if args.interval_s > 0:
            time.sleep(args.interval_s)
    print(f"Done replaying {len(lines)} records from {path.name}.")


if __name__ == "__main__":
    main()
