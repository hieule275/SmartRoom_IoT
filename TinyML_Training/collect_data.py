"""Lightweight CSV data collector for Smart Room TinyML training (optional T05 helper).

Periodically polls /api/status from either:
  - Local Gateway (default: http://127.0.0.1:8000/api/status)
  - Direct YoloUNO (e.g. http://192.168.1.100/api/status)

Appends semicolon-delimited rows (timestamp;temperature;humidity) compatible with
train_t04.py. Uses Python standard library only (no extra pip packages required).
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

BASE = Path(__file__).resolve().parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Poll YoloUNO or Gateway /api/status and append temperature/humidity rows to CSV."
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000/api/status",
        help="Target /api/status URL (Gateway or YoloUNO). Default: http://127.0.0.1:8000/api/status",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=BASE / "collected_data.csv",
        help=f"Output CSV path (default: {BASE / 'collected_data.csv'}).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="Polling interval in seconds (minimum 2.0; default: 10.0).",
    )
    parser.add_argument(
        "--delimiter",
        choices=(";", ","),
        default=";",
        help="CSV field delimiter (default: ';', matching CoreIOT exports).",
    )
    parser.add_argument(
        "--max-samples",
        type=int,
        default=0,
        help="Stop after writing N valid samples (0 = run until Ctrl+C).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="HTTP request timeout in seconds (default: 5.0).",
    )
    return parser.parse_args()


def extract_reading(payload: dict) -> tuple[float, float] | None:
    # Support both Gateway snapshot ({"device": {...}, "device_online": true})
    # and direct YoloUNO /api/status JSON ({"temperature": ..., "humidity": ..., "sensor_ok": true}).
    if isinstance(payload.get("device"), dict):
        if payload.get("device_online") is False:
            return None
        source = payload["device"]
    else:
        source = payload

    if not source.get("sensor_ok"):
        return None

    temp = source.get("temperature")
    hum = source.get("humidity")
    if isinstance(temp, bool) or isinstance(hum, bool):
        return None
    if not isinstance(temp, (int, float)) or not isinstance(hum, (int, float)):
        return None
    if not (math.isfinite(temp) and math.isfinite(hum)):
        return None
    return float(temp), float(hum)


def fetch_status(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object from /api/status")
    return data


def main() -> int:
    args = parse_args()
    interval = max(2.0, args.interval)
    output_path = args.output.expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    needs_header = not output_path.exists() or output_path.stat().st_size == 0
    written = 0

    print(f"Collecting from {args.url} every {interval:.1f}s -> {output_path} (Ctrl+C to stop)")
    try:
        with output_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=args.delimiter)
            if needs_header:
                writer.writerow(["timestamp", "temperature", "humidity"])
                handle.flush()

            while args.max_samples <= 0 or written < args.max_samples:
                now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
                try:
                    payload = fetch_status(args.url, args.timeout)
                    reading = extract_reading(payload)
                    if reading is None:
                        print(f"[{now_iso}] Skipped: device offline or sensor_ok=false", file=sys.stderr)
                    else:
                        temp, hum = reading
                        writer.writerow([now_iso, f"{temp:.2f}", f"{hum:.2f}"])
                        handle.flush()
                        written += 1
                        print(f"[{now_iso}] #{written}: T={temp:.2f} C, H={hum:.2f} %")
                except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
                    print(f"[{now_iso}] Poll failed: {exc}", file=sys.stderr)

                if args.max_samples > 0 and written >= args.max_samples:
                    break
                time.sleep(interval)
    except KeyboardInterrupt:
        print(f"\nStopped. Total valid samples written: {written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
