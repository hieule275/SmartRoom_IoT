"""End-to-end measurement & latency benchmark suite for SmartRoom_IoT (Chapter 4).

Uses Python standard library only (zero external pip dependencies).

Examples:
  # 1. Offline dry-run using built-in mock YoloUNO server:
  python testing/benchmark_e2e.py --mock --trials 10

  # 2. Live YoloUNO + Local FastAPI Gateway benchmark:
  python testing/benchmark_e2e.py --device-url http://192.168.1.100 --gateway-url http://127.0.0.1:8000 --trials 10

  # 3. Full stack including CoreIOT Cloud RPC & telemetry latency:
  python testing/benchmark_e2e.py --device-url http://192.168.1.100 --gateway-url http://127.0.0.1:8000 ^
         --coreiot-host https://app.coreiot.io --coreiot-device-id <UUID> ^
         --coreiot-user <EMAIL> --coreiot-pass <PASSWORD> --trials 10

Outputs:
  - testing/results/benchmark_summary.json
  - testing/results/benchmark_table.csv
  - testing/results/benchmark_report.md  (Markdown + LaTeX rows for Report Chapter 4)
"""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
import urllib.error
import urllib.request

# Reuse the faithful in-process mock server from test_suite.py for --mock runs
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_suite import _MockYoloUnoServer  # noqa: E402

RESULTS_DIR = Path(__file__).resolve().parent / "results"


@dataclass
class MetricResult:
    name: str
    unit: str
    target: str
    samples: list[float]
    passed: bool
    notes: str = ""

    @property
    def mean(self) -> float:
        return statistics.fmean(self.samples) if self.samples else float("nan")

    @property
    def min_val(self) -> float:
        return min(self.samples) if self.samples else float("nan")

    @property
    def max_val(self) -> float:
        return max(self.samples) if self.samples else float("nan")

    @property
    def stdev(self) -> float:
        return statistics.stdev(self.samples) if len(self.samples) >= 2 else 0.0

    @property
    def p95(self) -> float:
        if not self.samples:
            return float("nan")
        ordered = sorted(self.samples)
        idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
        return ordered[idx]


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> tuple[int, dict | str, float]:
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data_bytes = None
    if payload is not None:
        data_bytes = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = raw
            return resp.status, parsed, elapsed_ms
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return err.code, raw, elapsed_ms


def coreiot_login(host: str, username: str, password: str) -> str:
    url = host.rstrip("/") + "/api/auth/login"
    code, body, _ = http_json(url, method="POST", payload={"username": username, "password": password})
    if code != 200 or not isinstance(body, dict) or not body.get("token"):
        raise RuntimeError(f"CoreIOT login failed (HTTP {code}): {body}")
    return str(body["token"])


def benchmark_device(device_url: str, trials: int) -> tuple[list[MetricResult], dict]:
    base = device_url.rstrip("/")
    results: list[MetricResult] = []
    checks: dict = {}

    # 1. GET /api/status RTT & sensor/OTA inspection
    status_rtts: list[float] = []
    last_status: dict = {}
    for _ in range(trials):
        code, body, ms = http_json(base + "/api/status")
        if code != 200 or not isinstance(body, dict):
            raise RuntimeError(f"GET /api/status failed: HTTP {code} -> {body}")
        status_rtts.append(ms)
        last_status = body
        time.sleep(0.05)

    results.append(MetricResult(
        name="YoloUNO GET /api/status LAN RTT",
        unit="ms",
        target="< 500 ms",
        samples=status_rtts,
        passed=statistics.fmean(status_rtts) < 500.0,
        notes=f"fw={last_status.get('firmware_version')}, ota={last_status.get('ota_state')}, sensor_ok={last_status.get('sensor_ok')}",
    ))
    checks["last_device_status"] = last_status
    checks["tinyml_ready"] = (
        last_status.get("pred_temperature_5m") is not None
        and last_status.get("pred_humidity_5m") is not None
    )

    # 1b. On-device TinyML microsecond inference latency benchmark (if firmware supports it)
    ml_avg_samples: list[float] = []
    ml_min_single: float | None = None
    ml_max_single: float | None = None
    last_bench: dict = {}
    for _ in range(trials):
        bench_code, bench_body, _ = http_json(base + "/api/tinyml/benchmark?runs=100")
        if bench_code != 200 or not isinstance(bench_body, dict) or not isinstance(bench_body.get("avg_us"), (int, float)):
            break
        last_bench = bench_body
        ml_avg_samples.append(float(bench_body["avg_us"]))
        cur_min = float(bench_body.get("min_us", bench_body["avg_us"]))
        cur_max = float(bench_body.get("max_us", bench_body["avg_us"]))
        ml_min_single = cur_min if ml_min_single is None else min(ml_min_single, cur_min)
        ml_max_single = cur_max if ml_max_single is None else max(ml_max_single, cur_max)
    if ml_avg_samples:
        checks["tinyml_benchmark"] = last_bench
        results.append(MetricResult(
            name="On-Device TinyML MLP Inference Time (100-run avg)",
            unit="us",
            target="< 1,000 us",
            samples=ml_avg_samples,
            passed=statistics.fmean(ml_avg_samples) < 1000.0,
            notes=(
                f"runs_per_trial={last_bench.get('runs')}, single_min/max={ml_min_single:.0f}/{ml_max_single:.0f} us, "
                f"bytes={last_bench.get('model_bytes')}, macs={last_bench.get('mac_ops')}, "
                f"src={last_bench.get('sample_source')}"
            ),
        ))

    # 2. Functional safety checks + local control actuation latency
    try:
        # Ensure AUTO mode first and verify HTTP 409 guard
        code, _, _ = http_json(base + "/api/mode?value=auto", method="POST")
        checks["auto_mode_set"] = (code == 200)
        guard_code, _, _ = http_json(base + "/api/fan-speed?value=70", method="POST")
        checks["auto_mode_409_guard"] = (guard_code == 409)

        # Measure mode switch + MANUAL PWM control latency across trials
        mode_rtts: list[float] = []
        pwm_rtts: list[float] = []
        clamp_ok = True
        for i in range(trials):
            c1, b1, ms1 = http_json(base + "/api/mode?value=manual", method="POST")
            if c1 != 200 or not isinstance(b1, dict) or b1.get("mode") != "manual":
                raise RuntimeError(f"POST /api/mode?value=manual failed: HTTP {c1} {b1}")
            mode_rtts.append(ms1)

            # Alternate requested speeds including a 20% anti-stall clamp test on trial 0
            req_speed = 20 if i == 0 else (60 if i % 2 == 1 else 80)
            exp_speed = 40 if req_speed == 20 else req_speed
            c2, b2, ms2 = http_json(base + f"/api/fan-speed?value={req_speed}", method="POST")
            if c2 != 200 or not isinstance(b2, dict):
                raise RuntimeError(f"POST /api/fan-speed failed: HTTP {c2} {b2}")
            if b2.get("fan_speed") != exp_speed:
                clamp_ok = False
            pwm_rtts.append(ms2)
            time.sleep(0.05)

        checks["anti_stall_40pct_clamp"] = clamp_ok
        results.append(MetricResult(
            name="YoloUNO Mode Switch Control RTT",
            unit="ms",
            target="< 500 ms",
            samples=mode_rtts,
            passed=statistics.fmean(mode_rtts) < 500.0,
            notes="POST /api/mode?value=manual",
        ))
        results.append(MetricResult(
            name="YoloUNO Local PWM Actuation RTT",
            unit="ms",
            target="< 500 ms",
            samples=pwm_rtts,
            passed=(statistics.fmean(pwm_rtts) < 500.0) and clamp_ok,
            notes=f"anti_stall_clamp_ok={clamp_ok}, auto_409_guard={checks['auto_mode_409_guard']}",
        ))
    finally:
        # Always restore AUTO mode so the room fan is never left locked in MANUAL
        http_json(base + "/api/mode?value=auto", method="POST")

    return results, checks


def benchmark_gateway(gateway_url: str, trials: int) -> tuple[list[MetricResult], dict]:
    base = gateway_url.rstrip("/")
    results: list[MetricResult] = []
    checks: dict = {}

    gw_status_rtts: list[float] = []
    last_snap: dict = {}
    for _ in range(trials):
        code, body, ms = http_json(base + "/api/status")
        if code != 200 or not isinstance(body, dict):
            raise RuntimeError(f"Gateway GET /api/status failed: HTTP {code} -> {body}")
        gw_status_rtts.append(ms)
        last_snap = body
        time.sleep(0.05)

    checks["gateway_device_online"] = bool(last_snap.get("device_online"))
    checks["gateway_mqtt_online"] = bool(last_snap.get("mqtt_online"))
    checks["gateway_cloud_enabled"] = bool(last_snap.get("cloud_enabled"))
    results.append(MetricResult(
        name="Gateway GET /api/status RTT",
        unit="ms",
        target="< 200 ms",
        samples=gw_status_rtts,
        passed=statistics.fmean(gw_status_rtts) < 200.0,
        notes=f"device_online={checks['gateway_device_online']}, mqtt_online={checks['gateway_mqtt_online']}",
    ))

    if checks["gateway_device_online"]:
        gw_ctrl_rtts: list[float] = []
        try:
            http_json(base + "/api/mode", method="POST", payload={"mode": "manual"})
            for i in range(trials):
                target_speed = 60 if i % 2 == 0 else 80
                code, body, ms = http_json(
                    base + "/api/fan-speed",
                    method="POST",
                    payload={"fan_speed": target_speed},
                )
                if code != 200 or not isinstance(body, dict) or body.get("fan_speed") != target_speed:
                    raise RuntimeError(f"Gateway fan-speed failed: HTTP {code} {body}")
                gw_ctrl_rtts.append(ms)
                time.sleep(0.05)
            results.append(MetricResult(
                name="Gateway -> YoloUNO Fan Control RTT",
                unit="ms",
                target="< 1,000 ms",
                samples=gw_ctrl_rtts,
                passed=statistics.fmean(gw_ctrl_rtts) < 1000.0,
                notes="POST /api/fan-speed relayed to YoloUNO",
            ))
        finally:
            http_json(base + "/api/mode", method="POST", payload={"mode": "auto"})

    return results, checks


def benchmark_coreiot(
    coreiot_host: str,
    device_id: str,
    jwt_token: str,
    trials: int,
) -> tuple[list[MetricResult], dict]:
    base = coreiot_host.rstrip("/")
    headers = {"X-Authorization": f"Bearer {jwt_token}"}
    results: list[MetricResult] = []
    checks: dict = {}

    # 1. Telemetry freshness (CoreIOT latest telemetry timestamp vs local wall clock)
    telem_url = f"{base}/api/plugins/telemetry/DEVICE/{device_id}/values/timeseries?keys=temperature,humidity,pred_temperature_5m,fan_speed,firmware_version"
    code, body, api_ms = http_json(telem_url, headers=headers)
    if code != 200 or not isinstance(body, dict):
        raise RuntimeError(f"CoreIOT telemetry query failed: HTTP {code} -> {body}")
    checks["coreiot_api_rtt_ms"] = round(api_ms, 2)
    temp_entries = body.get("temperature") or []
    if temp_entries:
        ts_ms = int(temp_entries[0]["ts"])
        age_ms = max(0.0, time.time() * 1000.0 - ts_ms)
        checks["latest_telemetry_age_ms"] = round(age_ms, 1)

    # 2. Two-way CoreIOT RPC -> Gateway -> YoloUNO -> CoreIOT round-trip latency
    rpc_url = f"{base}/api/plugins/rpc/twoway/{device_id}"
    rpc_rtts: list[float] = []
    try:
        for i in range(trials):
            speed = 60 if i % 2 == 0 else 80
            code, resp_body, ms = http_json(
                rpc_url,
                method="POST",
                payload={"method": "setFanSpeed", "params": speed, "timeout": 5000},
                headers=headers,
                timeout=10.0,
            )
            if code != 200 or not isinstance(resp_body, dict) or not resp_body.get("success"):
                raise RuntimeError(f"CoreIOT RPC setFanSpeed failed: HTTP {code} -> {resp_body}")
            rpc_rtts.append(ms)
            time.sleep(0.3)
        results.append(MetricResult(
            name="CoreIOT RPC -> YoloUNO Actuation RTT",
            unit="ms",
            target="< 2,000 ms",
            samples=rpc_rtts,
            passed=statistics.fmean(rpc_rtts) < 2000.0,
            notes="Two-way MQTT RPC setFanSpeed via Gateway",
        ))
    finally:
        http_json(
            rpc_url,
            method="POST",
            payload={"method": "setMode", "params": "auto", "timeout": 5000},
            headers=headers,
            timeout=10.0,
        )

    return results, checks


def write_outputs(results: list[MetricResult], checks: dict, mode_label: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # 1. JSON summary
    json_payload = {
        "generated_at_utc": ts,
        "mode": mode_label,
        "checks": checks,
        "metrics": [
            {
                "name": m.name,
                "unit": m.unit,
                "trials": len(m.samples),
                "mean": round(m.mean, 2),
                "min": round(m.min_val, 2),
                "max": round(m.max_val, 2),
                "stdev": round(m.stdev, 2),
                "p95": round(m.p95, 2),
                "target": m.target,
                "passed": m.passed,
                "notes": m.notes,
                "samples": [round(s, 2) for s in m.samples],
            }
            for m in results
        ],
    }
    (out_dir / "benchmark_summary.json").write_text(json.dumps(json_payload, indent=2), encoding="utf-8")

    # 2. CSV table
    with (out_dir / "benchmark_table.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Metric", "Unit", "Trials", "Mean", "Min", "Max", "StdDev", "P95", "Target", "Status", "Notes"])
        for m in results:
            writer.writerow([
                m.name, m.unit, len(m.samples),
                f"{m.mean:.2f}", f"{m.min_val:.2f}", f"{m.max_val:.2f}",
                f"{m.stdev:.2f}", f"{m.p95:.2f}", m.target,
                "PASS" if m.passed else "FAIL", m.notes,
            ])

    # 3. Markdown + LaTeX rows ready for Report Chapter 4
    lines = [
        f"# SmartRoom_IoT Benchmark Report ({mode_label})",
        "",
        f"- **Generated (UTC):** `{ts}`",
        "",
        "## Summary Table (Markdown)",
        "",
        "| Metric | Trials | Mean | Min / Max | P95 | Target | Status |",
        "| --- | ---: | ---: | ---: | ---: | --- | :---: |",
    ]
    for m in results:
        status = "PASS" if m.passed else "FAIL"
        lines.append(
            f"| {m.name} ({m.unit}) | {len(m.samples)} | {m.mean:.2f} | "
            f"{m.min_val:.2f} / {m.max_val:.2f} | {m.p95:.2f} | {m.target} | **{status}** |"
        )
    lines += [
        "",
        "## LaTeX Rows (Paste into Chapter 4 Table 4.2)",
        "",
        "```latex",
    ]
    for idx, m in enumerate(results, start=1):
        lines.append(
            f"{idx} & {m.name} ({m.unit}) & {len(m.samples)} & "
            f"{m.mean:.2f}\\,{m.unit} & {m.min_val:.2f} / {m.max_val:.2f}\\,{m.unit} & {m.target} \\\\"
        )
    lines += ["```", ""]
    (out_dir / "benchmark_report.md").write_text("\n".join(lines), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run SmartRoom_IoT E2E verification & latency benchmarks.")
    parser.add_argument("--mock", action="store_true", help="Run offline dry-run against in-process mock YoloUNO.")
    parser.add_argument("--device-url", default="", help="Live YoloUNO base URL (e.g., http://192.168.1.100).")
    parser.add_argument("--gateway-url", default="", help="Live FastAPI Gateway URL (e.g., http://127.0.0.1:8000).")
    parser.add_argument("--coreiot-host", default="", help="CoreIOT base URL (e.g., https://app.coreiot.io).")
    parser.add_argument("--coreiot-device-id", default="", help="CoreIOT Device UUID for RPC/telemetry benchmarks.")
    parser.add_argument("--coreiot-user", default=os.getenv("COREIOT_USER", ""), help="CoreIOT login email.")
    parser.add_argument("--coreiot-pass", default=os.getenv("COREIOT_PASS", ""), help="CoreIOT login password.")
    parser.add_argument("--coreiot-jwt", default=os.getenv("COREIOT_JWT", ""), help="Pre-fetched CoreIOT JWT token.")
    parser.add_argument("--trials", type=int, default=10, help="Number of trials per metric (default: 10).")
    parser.add_argument("--output-dir", type=Path, default=RESULTS_DIR, help="Directory for JSON/CSV/MD outputs.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    trials = max(3, args.trials)
    all_results: list[MetricResult] = []
    all_checks: dict = {}

    mock_server: _MockYoloUnoServer | None = None
    try:
        if args.mock:
            mock_server = _MockYoloUnoServer()
            device_url = mock_server.start()
            mode_label = "OFFLINE_MOCK_DRY_RUN"
            res, chk = benchmark_device(device_url, trials)
            all_results.extend(res)
            all_checks.update(chk)
        else:
            if not args.device_url and not args.gateway_url and not args.coreiot_host:
                print(
                    "ERROR: Specify --mock OR at least one of --device-url / --gateway-url / --coreiot-host.",
                    file=sys.stderr,
                )
                return 2
            mode_label = "LIVE_HARDWARE_BENCHMARK"
            if args.device_url:
                res, chk = benchmark_device(args.device_url, trials)
                all_results.extend(res)
                all_checks.update(chk)
            if args.gateway_url:
                res, chk = benchmark_gateway(args.gateway_url, trials)
                all_results.extend(res)
                all_checks.update(chk)
            if args.coreiot_host and args.coreiot_device_id:
                jwt = args.coreiot_jwt
                if not jwt:
                    if not args.coreiot_user or not args.coreiot_pass:
                        raise RuntimeError("Provide --coreiot-jwt or --coreiot-user + --coreiot-pass.")
                    jwt = coreiot_login(args.coreiot_host, args.coreiot_user, args.coreiot_pass)
                res, chk = benchmark_coreiot(args.coreiot_host, args.coreiot_device_id, jwt, trials)
                all_results.extend(res)
                all_checks.update(chk)
    finally:
        if mock_server:
            mock_server.stop()

    write_outputs(all_results, all_checks, mode_label, args.output_dir)

    print(f"=== SmartRoom_IoT Benchmark Summary ({mode_label}) ===")
    for m in all_results:
        tag = "PASS" if m.passed else "FAIL"
        print(
            f"[{tag}] {m.name}: n={len(m.samples)}, mean={m.mean:.2f} {m.unit}, "
            f"min/max={m.min_val:.2f}/{m.max_val:.2f} {m.unit}, p95={m.p95:.2f} {m.unit} (target {m.target})"
        )
    print(f"Saved reports to: {args.output_dir}")
    return 0 if all(m.passed for m in all_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
