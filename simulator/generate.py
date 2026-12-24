"""Simulator CLI generating labelled 'simulated' messages for testing & demos."""

from __future__ import annotations

import argparse
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

try:
    from .env_key import resolve_api_key
except ImportError:
    from env_key import resolve_api_key

STATUS_SENSOR_FAULT = 1
STATUS_SENT_LATE = 2
STATUS_TIME_UNSYNCED = 4
STATUS_WARMING_UP = 32


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def build_message(
    device_id: str,
    seq: int,
    ts: datetime | None,
    uptime_s: int,
    reactor_temp: float | None,
    mq4_mv: float | None,
    mq135_mv: float | None,
    status: int,
) -> dict[str, Any]:
    return {
        "device_id": device_id,
        "fw_version": "1.0.0-sim",
        "seq": seq,
        "ts": iso_utc(ts) if ts is not None else None,
        "ts_source": "ntp" if ts is not None else "unsynchronized",
        "uptime_s": uptime_s,
        # Simulator messages are always 'simulated' and never 'real'
        "data_source": "simulated",
        "reactor_temp": round(reactor_temp, 2) if reactor_temp is not None else None,
        "mq4_mv": round(mq4_mv, 1) if mq4_mv is not None else None,
        "mq135_mv": round(mq135_mv, 1) if mq135_mv is not None else None,
        "status": status,
    }


def generate_scenario(
    scenario: str, device_id: str, count: int, start_seq: int, start_time: datetime
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for i in range(count):
        seq = start_seq + i
        ts = start_time + timedelta(minutes=5 * i)
        uptime_s = 3600 + i * 300

        if scenario == "normal":
            temp = 32.8 + 0.6 * math.sin(i * 0.25)
            mq4 = 1420.0 + 40.0 * math.sin(i * 0.2)
            mq135 = 880.0 - 15.0 * math.cos(i * 0.15)
            messages.append(build_message(device_id, seq, ts, uptime_s, temp, mq4, mq135, 0))

        elif scenario == "warmup":
            temp = 31.5 + 0.1 * i
            messages.append(
                build_message(device_id, seq, ts, uptime_s, temp, None, None, STATUS_WARMING_UP)
            )

        elif scenario == "sensor_disconnect":
            messages.append(
                build_message(
                    device_id, seq, ts, uptime_s, None, 1300.0, 900.0, STATUS_SENSOR_FAULT
                )
            )

        elif scenario == "dropout_backlog":
            # Inject a 30-minute gap after index 2, then mark buffered messages SENT_LATE
            if i >= 2:
                ts = ts + timedelta(minutes=30)
                status = STATUS_SENT_LATE
            else:
                status = 0
            temp = 33.1 + 0.1 * i
            messages.append(build_message(device_id, seq, ts, uptime_s, temp, 1450.0, 910.0, status))

        elif scenario == "out_of_range":
            temp = 48.5  # Exceeds mesophilic target 30-35 C
            messages.append(build_message(device_id, seq, ts, uptime_s, temp, 1500.0, 950.0, 0))

        elif scenario == "duplicate":
            # Always reuse start_seq to verify idempotent duplicate handling
            messages.append(
                build_message(device_id, start_seq, ts, uptime_s, 33.0, 1400.0, 900.0, 0)
            )

        elif scenario == "invalid_payload":
            msg = build_message(device_id, seq, ts, uptime_s, 150.0, 1400.0, 900.0, 0)
            messages.append(msg)

        elif scenario == "transmission_stop":
            if i < max(1, count // 2):
                messages.append(
                    build_message(device_id, seq, ts, uptime_s, 32.5, 1400.0, 900.0, 0)
                )

    return messages


def main() -> None:
    parser = argparse.ArgumentParser(description="Biogas monitoring simulator CLI")
    parser.add_argument("--url", default="http://127.0.0.1:8000/api/v1/readings")
    parser.add_argument("--device-id", default="SIM-01")
    parser.add_argument(
        "--api-key",
        default="",
        help="Device X-API-Key (defaults to BIOGAS_SIM_API_KEY or .env)",
    )
    parser.add_argument(
        "--scenario",
        choices=[
            "normal",
            "warmup",
            "sensor_disconnect",
            "dropout_backlog",
            "out_of_range",
            "duplicate",
            "invalid_payload",
            "transmission_stop",
        ],
        default="normal",
    )
    parser.add_argument("--count", type=int, default=80)
    parser.add_argument("--start-seq", type=int, default=int(time.time()) % 100000)
    parser.add_argument("--interval-s", type=float, default=0.0, help="Delay between HTTP posts")
    args = parser.parse_args()

    api_key = resolve_api_key(args.api_key, args.device_id)
    if not api_key:
        raise SystemExit("Error: no API key found (pass --api-key or configure SIM-01 in .env)")

    start_dt = datetime.now(timezone.utc) - timedelta(minutes=5 * args.count)
    messages = generate_scenario(args.scenario, args.device_id, args.count, args.start_seq, start_dt)

    headers = {"Content-Type": "application/json", "X-API-Key": api_key}
    ok_count = 0
    for msg in messages:
        resp = requests.post(args.url, json=msg, headers=headers, timeout=5)
        if resp.status_code == 200:
            ok_count += 1
        print(f"seq={msg['seq']} -> HTTP {resp.status_code}")
        if args.interval_s > 0:
            time.sleep(args.interval_s)
    print(f"Done ({args.scenario}): {ok_count}/{len(messages)} accepted.")


if __name__ == "__main__":
    main()
