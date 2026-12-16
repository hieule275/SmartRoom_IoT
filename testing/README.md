# SmartRoom_IoT — Automated Verification & Measurement Suite (`testing/`)

Standalone QA, contract verification, and Chapter 4 measurement tooling for the **SmartRoom_IoT** system. Designed with **Python standard library only** (zero external `pip` dependencies) and zero modifications to firmware or gateway source files.

## Files

| File | Purpose |
| --- | --- |
| `test_suite.py` | Offline unit, static contract, TinyML exact `float32` inference, PWM hysteresis/anti-stall, and mock HTTP API tests |
| `benchmark_e2e.py` | Multi-trial latency & functional benchmark tool exporting JSON, CSV, and Markdown/LaTeX tables for Report Chapter 4 |

---

## 1. Run Offline Verification Suite (No Hardware Required)

From the repository root:

```powershell
python -m unittest discover -s testing -v
```

What this verifies automatically:
- **Firmware safety contracts (`src/main.cpp`, `src/coreiot_ota.cpp`, `platformio.ini`):** Single-MQTT-client policy (`DIRECT_COREIOT_ENABLED = false`), verified GPIO pinout (`SDA=11`, `SCL=12`, `FAN=6`, `LCD=0x21`), dual-OTA 8 MB partition layout (`default_8MB.csv`), CoreIOT HTTP OTA states/checksums/NVS anti-loop, and secret-template hygiene.
- **TinyML model integrity (`include/model_t04.h`):** Exact 390-float (`1,560 B`) parameter count, finite weights, strictly positive scaler arrays, bit-faithful `float32` forward-pass plausibility across cool/nominal/warming/hot trajectories, and `collect_data.py` payload parsing edge cases.
- **PWM fan control state machine:** `40%` MANUAL anti-stall clamping, 5-step AUTO ramp transitions (`±0.25 °C` hysteresis), zero chattering inside deadbands, and `sensor_ok = false` fail-safe shutoff.
- **HTTP REST API contract:** `/api/status` JSON schema (including `tinyml_inference_us`, `tinyml_inference_avg_us`, `tinyml_inference_count`), `GET /api/tinyml/benchmark?runs=1..1000` on-device latency benchmark contract, `409 Conflict` guard in AUTO mode, `400` input validation, and mode/speed state transitions against an in-process mock YoloUNO server.

---

## 2. Run Multi-Trial Latency Benchmarks (Chapter 4 Measurements)

### A. Offline Dry-Run (Mock Device)

```powershell
python testing\benchmark_e2e.py --mock --trials 10
```

### B. Live YoloUNO + Local FastAPI Gateway

```powershell
python testing\benchmark_e2e.py `
  --device-url http://<YOLOUNO_STA_IP> `
  --gateway-url http://127.0.0.1:8000 `
  --trials 10
```

### C. Full Stack Including CoreIOT Cloud RPC & Telemetry Freshness

```powershell
python testing\benchmark_e2e.py `
  --device-url http://<YOLOUNO_STA_IP> `
  --gateway-url http://127.0.0.1:8000 `
  --coreiot-host https://app.coreiot.io `
  --coreiot-device-id <COREIOT_DEVICE_UUID> `
  --coreiot-user <COREIOT_EMAIL> `
  --coreiot-pass <COREIOT_PASSWORD> `
  --trials 10
```

*(Note: The benchmark always restores YoloUNO to `AUTO` mode in a `finally` block after testing MANUAL PWM actuation.)*

### Generated Outputs (`testing/results/`)
- `benchmark_summary.json` — Raw per-trial arrays, mean/min/max/stdev/p95, and device diagnostic checks.
- `benchmark_table.csv` — Spreadsheet-ready table for plotting.
- `benchmark_report.md` — Formatted Markdown table + ready-to-paste LaTeX rows for **Report Chapter 4 (Table 4.2)**.
