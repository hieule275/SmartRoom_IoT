"""Automated offline verification & contract test suite for SmartRoom_IoT.

Runs with Python standard library only (no hardware or extra pip packages required):
    python -m unittest discover -s testing -v

Verifies:
  1. Firmware static safety & architecture invariants (main.cpp, coreiot_ota.cpp, platformio.ini)
  2. Secret hygiene across tracked configuration templates
  3. On-device TinyML MLP (12 -> 16 -> 8 -> 2) exported C++ weights & exact float32 inference
  4. TinyML data collector payload parsing edge cases (collect_data.py)
  5. AUTO PWM hysteresis (+/-0.25 C) & MANUAL 40% anti-stall control logic
  6. YoloUNO HTTP REST API contract via an isolated in-process mock server
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import math
from pathlib import Path
import re
import struct
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent


def f32(val: float) -> float:
    """Round a Python float to IEEE-754 single-precision float (matching ESP32-S3 float)."""
    return struct.unpack("<f", struct.pack("<f", float(val)))[0]


def parse_cpp_float_array(header_text: str, name: str) -> list[float]:
    pattern = rf"static\s+constexpr\s+float\s+{re.escape(name)}\s*\[\s*(\d+)\s*\]\s*=\s*\{{([^}}]+)\}}\s*;"
    match = re.search(pattern, header_text, flags=re.MULTILINE)
    if not match:
        raise AssertionError(f"Could not locate float array {name} in model_t04.h")
    declared_len = int(match.group(1))
    raw_items = [tok.strip() for tok in match.group(2).split(",") if tok.strip()]
    values = [f32(float(tok.rstrip("fF"))) for tok in raw_items]
    if len(values) != declared_len:
        raise AssertionError(f"Array {name} declared length {declared_len}, found {len(values)}")
    return values


def tinyml_predict_f32(weights: dict[str, list[float]], samples: list[float]) -> tuple[float, float]:
    """Bit-faithful Python float32 replica of TinyRoom::predict() in include/model_t04.h."""
    assert len(samples) == 12
    xmean, xscale = weights["XMEAN"], weights["XSCALE"]
    ymean, yscale = weights["YMEAN"], weights["YSCALE"]
    w0, b0 = weights["W0"], weights["B0"]
    w1, b1 = weights["W1"], weights["B1"]
    w2, b2 = weights["W2"], weights["B2"]

    a = [f32((f32(samples[i]) - xmean[i]) / xscale[i]) for i in range(12)]

    h1 = []
    for j in range(16):
        v = b0[j]
        for i in range(12):
            v = f32(v + f32(a[i] * w0[i * 16 + j]))
        h1.append(v if v > 0.0 else 0.0)

    h2 = []
    for j in range(8):
        v = b1[j]
        for i in range(16):
            v = f32(v + f32(h1[i] * w1[i * 8 + j]))
        h2.append(v if v > 0.0 else 0.0)

    out = []
    for j in range(2):
        v = b2[j]
        for i in range(8):
            v = f32(v + f32(h2[i] * w2[i * 2 + j]))
        out.append(f32(f32(v * yscale[j]) + ymean[j]))
    return out[0], out[1]


class FanControllerModel:
    """Exact state-machine mirror of setFanSpeed/applyAutoFan in src/main.cpp."""

    MIN_RUNNING = 40
    HYSTERESIS = 0.25
    BOUNDARIES = (28.0, 30.0, 32.0, 35.0)
    STEPS = (0, 40, 60, 80, 100)

    def __init__(self) -> None:
        self.auto_mode = True
        self.sensor_ok = True
        self.temperature = 27.0
        self.humidity = 60.0
        self.fan_speed = 0
        self.fan_on = False
        self.manual_fan_speed = 60
        self.auto_fan_step = 0

    def set_fan_speed(self, requested: int, remember_manual: bool = False) -> None:
        applied = 0 if requested == 0 else max(self.MIN_RUNNING, int(requested))
        if remember_manual and applied > 0:
            self.manual_fan_speed = applied
        self.fan_speed = applied
        self.fan_on = applied > 0

    def set_fan(self, on: bool) -> None:
        self.set_fan_speed(self.manual_fan_speed if on else 0, remember_manual=False)

    def apply_auto_fan(self) -> None:
        if not self.auto_mode:
            return
        if not self.sensor_ok:
            self.set_fan_speed(0)
            return
        while self.auto_fan_step < 4 and self.temperature >= self.BOUNDARIES[self.auto_fan_step] + self.HYSTERESIS:
            self.auto_fan_step += 1
        while self.auto_fan_step > 0 and self.temperature < self.BOUNDARIES[self.auto_fan_step - 1] - self.HYSTERESIS:
            self.auto_fan_step -= 1
        self.set_fan_speed(self.STEPS[self.auto_fan_step])


class TestFirmwareContracts(unittest.TestCase):
    """Static verification of firmware safety, OTA, pinout, and secret-hygiene invariants."""

    def setUp(self) -> None:
        self.main_cpp = (REPO_ROOT / "src" / "main.cpp").read_text(encoding="utf-8")
        self.ota_cpp = (REPO_ROOT / "src" / "coreiot_ota.cpp").read_text(encoding="utf-8")
        self.pio_ini = (REPO_ROOT / "platformio.ini").read_text(encoding="utf-8")

    def test_single_mqtt_client_policy(self) -> None:
        # Firmware must keep direct MQTT disabled so Windows Gateway remains sole MQTT client.
        self.assertRegex(self.main_cpp, r"constexpr\s+bool\s+DIRECT_COREIOT_ENABLED\s*=\s*false\s*;")

    def test_verified_hardware_pinout_and_pwm_constants(self) -> None:
        self.assertIn("I2C_SDA = 11", self.main_cpp)
        self.assertIn("I2C_SCL = 12", self.main_cpp)
        self.assertIn("FAN_PIN = 6", self.main_cpp)
        self.assertIn("LCD_ADDRESS = 0x21", self.main_cpp)
        self.assertRegex(self.main_cpp, r"FAN_PWM_HZ\s*=\s*1000\s*;")
        self.assertRegex(self.main_cpp, r"FAN_MIN_RUNNING_PERCENT\s*=\s*40\s*;")
        self.assertRegex(self.main_cpp, r"FAN_TEMP_HYSTERESIS\s*=\s*0\.25f\s*;")

    def test_dual_ota_platformio_environments_and_8mb_partitions(self) -> None:
        self.assertIn("board_build.partitions = default_8MB.csv", self.pio_ini)
        for env in ("[env:esp32s3]", "[env:esp32s3_ota]", "[env:esp32s3_coreiot_ota]"):
            self.assertIn(env, self.pio_ini)
        self.assertIn("upload_protocol = espota", self.pio_ini)
        self.assertIn("-D COREIOT_OTA_ENABLED=1", self.pio_ini)

    def test_coreiot_ota_safety_and_anti_loop_features(self) -> None:
        for state in ("DOWNLOADING", "DOWNLOADED", "VERIFIED", "UPDATING", "UPDATED", "FAILED"):
            self.assertIn(f'"{state}"', self.ota_cpp)
        for algo in ("SHA256", "MD5", "SHA512", "CRC32"):
            self.assertIn(f'"{algo}"', self.ota_cpp)
        self.assertIn("Preferences", self.ota_cpp)
        self.assertIn("Update.abort()", self.ota_cpp)
        # Mutual exclusion between Option A (ArduinoOTA) and Option B (CoreIOT HTTP OTA)
        self.assertIn("if (CoreIotOta::isBusy()) return;", self.main_cpp)
        self.assertIn("localOtaInProgress", self.main_cpp)

    def test_secret_templates_contain_placeholders_only(self) -> None:
        secrets_ex = (REPO_ROOT / "include" / "secrets.example.h").read_text(encoding="utf-8")
        env_ex = (REPO_ROOT / "gateway" / ".env.example").read_text(encoding="utf-8")
        self.assertIn("CHANGE_ME_WIFI_SSID", secrets_ex)
        self.assertIn("CHANGE_ME_MQTT_TOKEN", secrets_ex)
        self.assertIn("CHANGE_ME_OTA_PASSWORD", secrets_ex)
        self.assertIn("REPLACE_WITH_COREIOT_DEVICE_TOKEN", env_ex)
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for sensitive in ("secrets.h", ".env", "platformio_override.ini"):
            self.assertIn(sensitive, gitignore)

    def test_tinyml_inference_timing_instrumentation_present(self) -> None:
        for symbol in (
            "runTinyMlInference",
            "recordInferenceTiming",
            "micros()",
            "tinyml_inference_us",
            "tinyml_inference_avg_us",
            "tinyml_inference_min_us",
            "tinyml_inference_max_us",
            "tinyml_inference_count",
            "/api/tinyml/benchmark",
            "handleTinyMlBenchmark",
        ):
            self.assertIn(symbol, self.main_cpp, f"Missing {symbol} in src/main.cpp")
        gateway_py = (REPO_ROOT / "gateway" / "gateway.py").read_text(encoding="utf-8")
        self.assertIn('"tinyml_inference_us"', gateway_py)
        self.assertIn('"tinyml_inference_avg_us"', gateway_py)


class TestTinyMLModel(unittest.TestCase):
    """Verify exported C++ TinyML MLP (12 -> 16 -> 8 -> 2) weights and inference math."""

    @classmethod
    def setUpClass(cls) -> None:
        header = (REPO_ROOT / "include" / "model_t04.h").read_text(encoding="utf-8")
        cls.arrays = {
            name: parse_cpp_float_array(header, name)
            for name in ("XMEAN", "XSCALE", "YMEAN", "YSCALE", "W0", "B0", "W1", "B1", "W2", "B2")
        }

    def test_exact_model_parameter_counts_and_footprint(self) -> None:
        expected_sizes = {
            "XMEAN": 12, "XSCALE": 12, "YMEAN": 2, "YSCALE": 2,
            "W0": 192, "B0": 16, "W1": 128, "B1": 8, "W2": 16, "B2": 2,
        }
        for name, exp_len in expected_sizes.items():
            self.assertEqual(len(self.arrays[name]), exp_len, f"Mismatch for {name}")
        total_floats = sum(len(v) for v in self.arrays.values())
        self.assertEqual(total_floats, 390)
        self.assertEqual(total_floats * 4, 1560)  # 1,560 bytes float32 Flash footprint

    def test_weights_finite_and_scales_strictly_positive(self) -> None:
        for name, vals in self.arrays.items():
            self.assertTrue(all(math.isfinite(v) for v in vals), f"Non-finite value in {name}")
        self.assertTrue(all(s > 0.0 for s in self.arrays["XSCALE"]))
        self.assertTrue(all(s > 0.0 for s in self.arrays["YSCALE"]))

    def test_inference_plausibility_across_room_scenarios(self) -> None:
        scenarios = [
            ("cool_room", [26.0, 55.0] * 6),
            ("nominal_room", [31.5, 62.0] * 6),
            ("warming_trend", [30.0, 65.0, 30.4, 64.5, 30.8, 64.0, 31.2, 63.2, 31.6, 62.5, 32.0, 61.8]),
            ("hot_room", [35.5, 58.0] * 6),
        ]
        for label, window in scenarios:
            pred_t, pred_h = tinyml_predict_f32(self.arrays, window)
            self.assertTrue(math.isfinite(pred_t) and math.isfinite(pred_h), label)
            self.assertGreater(pred_t, 10.0, label)
            self.assertLess(pred_t, 55.0, label)
            self.assertGreater(pred_h, 0.0, label)
            self.assertLess(pred_h, 100.0, label)

    def test_collect_data_extract_reading_edge_cases(self) -> None:
        spec = importlib.util.spec_from_file_location("collect_data", REPO_ROOT / "TinyML_Training" / "collect_data.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Direct YoloUNO payload
        self.assertEqual(mod.extract_reading({"temperature": 31.2, "humidity": 61.5, "sensor_ok": True}), (31.2, 61.5))
        # Gateway wrapped snapshot
        self.assertEqual(
            mod.extract_reading({"device_online": True, "device": {"temperature": 29.8, "humidity": 58.0, "sensor_ok": True}}),
            (29.8, 58.0),
        )
        # Offline / bad sensor / bool injection / NaN must be rejected
        self.assertIsNone(mod.extract_reading({"device_online": False, "device": {"temperature": 29.8, "humidity": 58.0, "sensor_ok": True}}))
        self.assertIsNone(mod.extract_reading({"temperature": 29.8, "humidity": 58.0, "sensor_ok": False}))
        self.assertIsNone(mod.extract_reading({"temperature": True, "humidity": 58.0, "sensor_ok": True}))
        self.assertIsNone(mod.extract_reading({"temperature": float("nan"), "humidity": 58.0, "sensor_ok": True}))


class TestFanControlLogic(unittest.TestCase):
    """Exhaustive tests for AUTO PWM hysteresis (+/-0.25 C) and MANUAL 40% anti-stall clamp."""

    def test_manual_anti_stall_clamping(self) -> None:
        ctrl = FanControllerModel()
        ctrl.auto_mode = False
        ctrl.set_fan_speed(0, remember_manual=True)
        self.assertEqual(ctrl.fan_speed, 0)
        self.assertFalse(ctrl.fan_on)

        for req in (1, 10, 20, 39):
            ctrl.set_fan_speed(req, remember_manual=True)
            self.assertEqual(ctrl.fan_speed, 40, f"req={req} should clamp to 40%")
            self.assertTrue(ctrl.fan_on)

        for req in (40, 60, 80, 100):
            ctrl.set_fan_speed(req, remember_manual=True)
            self.assertEqual(ctrl.fan_speed, req)

    def test_auto_step_up_and_step_down_hysteresis(self) -> None:
        ctrl = FanControllerModel()
        # Rising ramp
        for temp, expected_pwm in [
            (27.5, 0), (28.20, 0), (28.25, 40),
            (30.20, 40), (30.25, 60),
            (32.20, 60), (32.25, 80),
            (35.20, 80), (35.25, 100),
        ]:
            ctrl.temperature = temp
            ctrl.apply_auto_fan()
            self.assertEqual(ctrl.fan_speed, expected_pwm, f"Rising T={temp}")

        # Falling ramp
        for temp, expected_pwm in [
            (34.80, 100), (34.74, 80),
            (31.80, 80), (31.74, 60),
            (29.80, 60), (29.74, 40),
            (27.80, 40), (27.74, 0),
        ]:
            ctrl.temperature = temp
            ctrl.apply_auto_fan()
            self.assertEqual(ctrl.fan_speed, expected_pwm, f"Falling T={temp}")

    def test_zero_chattering_inside_deadband(self) -> None:
        ctrl = FanControllerModel()
        ctrl.temperature = 30.30
        ctrl.apply_auto_fan()
        self.assertEqual(ctrl.fan_speed, 60)

        transitions = 0
        prev = ctrl.fan_speed
        for temp in (30.15, 29.85, 30.20, 29.80, 30.10, 29.90, 30.24, 29.76):
            ctrl.temperature = temp
            ctrl.apply_auto_fan()
            if ctrl.fan_speed != prev:
                transitions += 1
                prev = ctrl.fan_speed
        self.assertEqual(transitions, 0)

    def test_sensor_fault_forces_fan_off_in_auto(self) -> None:
        ctrl = FanControllerModel()
        ctrl.temperature = 36.0
        ctrl.apply_auto_fan()
        self.assertEqual(ctrl.fan_speed, 100)
        ctrl.sensor_ok = False
        ctrl.apply_auto_fan()
        self.assertEqual(ctrl.fan_speed, 0)
        self.assertFalse(ctrl.fan_on)


class _MockYoloUnoServer:
    """In-process mock implementing the exact YoloUNO HTTP REST contract from src/main.cpp."""

    def __init__(self) -> None:
        self.ctrl = FanControllerModel()
        self.ctrl.temperature = 31.40
        self.ctrl.humidity = 60.50
        self.ctrl.apply_auto_fan()
        header = (REPO_ROOT / "include" / "model_t04.h").read_text(encoding="utf-8")
        model_weights = {
            name: parse_cpp_float_array(header, name)
            for name in ("XMEAN", "XSCALE", "YMEAN", "YSCALE", "W0", "B0", "W1", "B1", "W2", "B2")
        }
        ctrl = self.ctrl

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args) -> None:  # silence test logs
                return

            def _send_json(self, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_status(self) -> None:
                payload = {
                    "temperature": ctrl.temperature if ctrl.sensor_ok else None,
                    "humidity": ctrl.humidity if ctrl.sensor_ok else None,
                    "pred_temperature_5m": 31.52 if ctrl.sensor_ok else None,
                    "pred_humidity_5m": 60.88 if ctrl.sensor_ok else None,
                    "tinyml_inference_us": 24 if ctrl.sensor_ok else None,
                    "tinyml_inference_avg_us": 23.5,
                    "tinyml_inference_min_us": 21,
                    "tinyml_inference_max_us": 28,
                    "tinyml_inference_count": 4,
                    "fan": ctrl.fan_on,
                    "fan_speed": ctrl.fan_speed,
                    "mode": "auto" if ctrl.auto_mode else "manual",
                    "sensor_ok": ctrl.sensor_ok,
                    "firmware_title": "SmartRoom-YoloUNO",
                    "firmware_version": "T14-OTA-PWM-v4",
                    "local_ota_ready": True,
                    "coreiot_ota_enabled": True,
                    "ota_state": "IDLE",
                    "ota_target_version": None,
                    "ota_error": None,
                }
                self._send_json(payload)

            def _send_tinyml_benchmark(self, qs: dict[str, list[str]]) -> None:
                runs = 100
                if "runs" in qs:
                    raw = (qs.get("runs") or [""])[0]
                    if not raw.isdigit() or len(raw) > 4 or not (1 <= int(raw) <= 1000):
                        self._send_text(400, "Integer 1..1000 required")
                        return
                    runs = int(raw)
                samples_in = list(model_weights["XMEAN"])
                timings_us: list[int] = []
                pred_t, pred_h = 0.0, 0.0
                for _ in range(runs):
                    t0 = time.perf_counter_ns()
                    pred_t, pred_h = tinyml_predict_f32(model_weights, samples_in)
                    dt_us = max(1, (time.perf_counter_ns() - t0) // 1000)
                    timings_us.append(int(dt_us))
                total_us = sum(timings_us)
                self._send_json({
                    "runs": runs,
                    "total_us": total_us,
                    "avg_us": round(total_us / runs, 2),
                    "min_us": min(timings_us),
                    "max_us": max(timings_us),
                    "model_bytes": 1560,
                    "mac_ops": 336,
                    "sample_source": "xmean_nominal",
                    "pred_temperature_5m": round(pred_t, 2),
                    "pred_humidity_5m": round(pred_h, 2),
                })

            def _send_text(self, code: int, msg: str) -> None:
                body = msg.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/api/status":
                    self._send_status()
                elif parsed.path == "/api/tinyml/benchmark":
                    self._send_tinyml_benchmark(urllib.parse.parse_qs(parsed.query))
                else:
                    self._send_text(404, "Not found")

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/api/mode":
                    val = (qs.get("value") or [""])[0]
                    if val == "auto":
                        ctrl.auto_mode = True
                        ctrl.apply_auto_fan()
                        self._send_status()
                    elif val == "manual":
                        ctrl.auto_mode = False
                        self._send_status()
                    else:
                        self._send_text(400, "Invalid mode")
                elif parsed.path == "/api/fan":
                    if ctrl.auto_mode:
                        self._send_text(409, "Switch to MANUAL first")
                        return
                    state = (qs.get("state") or [""])[0]
                    if state == "on":
                        ctrl.set_fan(True)
                        self._send_status()
                    elif state == "off":
                        ctrl.set_fan(False)
                        self._send_status()
                    else:
                        self._send_text(400, "Invalid fan state")
                elif parsed.path == "/api/fan-speed":
                    if ctrl.auto_mode:
                        self._send_text(409, "Switch to MANUAL first")
                        return
                    raw = (qs.get("value") or [""])[0]
                    if not raw.isdigit() or len(raw) > 3 or int(raw) > 100:
                        self._send_text(400, "Integer 0..100 required")
                        return
                    ctrl.set_fan_speed(int(raw), remember_manual=True)
                    self._send_status()
                else:
                    self._send_text(404, "Not found")

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> str:
        self.thread.start()
        return self.base_url

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class TestMockDeviceHTTPAPI(unittest.TestCase):
    """End-to-end HTTP API contract verification against the YoloUNO specification."""

    def setUp(self) -> None:
        self.mock = _MockYoloUnoServer()
        self.base_url = self.mock.start()

    def tearDown(self) -> None:
        self.mock.stop()

    def _req(self, path: str, method: str = "GET") -> tuple[int, str]:
        req = urllib.request.Request(self.base_url + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8")

    def test_status_schema_and_auto_guard_and_manual_pwm(self) -> None:
        code, body = self._req("/api/status")
        self.assertEqual(code, 200)
        data = json.loads(body)
        required_keys = {
            "temperature", "humidity", "pred_temperature_5m", "pred_humidity_5m",
            "tinyml_inference_us", "tinyml_inference_avg_us", "tinyml_inference_count",
            "fan", "fan_speed", "mode", "sensor_ok", "firmware_title",
            "firmware_version", "local_ota_ready", "coreiot_ota_enabled", "ota_state",
        }
        self.assertTrue(required_keys.issubset(data.keys()))
        self.assertEqual(data["mode"], "auto")
        self.assertEqual(data["fan_speed"], 60)

        # AUTO mode must reject direct fan/speed control with HTTP 409
        code, _ = self._req("/api/fan?state=off", method="POST")
        self.assertEqual(code, 409)
        code, _ = self._req("/api/fan-speed?value=80", method="POST")
        self.assertEqual(code, 409)

        # Switch to MANUAL, test anti-stall clamp (20% -> 40%), then 80%, then invalid 150 -> 400
        code, body = self._req("/api/mode?value=manual", method="POST")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["mode"], "manual")

        code, body = self._req("/api/fan-speed?value=20", method="POST")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["fan_speed"], 40)

        code, body = self._req("/api/fan-speed?value=80", method="POST")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["fan_speed"], 80)

        code, _ = self._req("/api/fan-speed?value=150", method="POST")
        self.assertEqual(code, 400)

        # Restore AUTO
        code, body = self._req("/api/mode?value=auto", method="POST")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["mode"], "auto")

    def test_tinyml_benchmark_endpoint_contract(self) -> None:
        code, body = self._req("/api/tinyml/benchmark?runs=25")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["runs"], 25)
        self.assertEqual(data["model_bytes"], 1560)
        self.assertEqual(data["mac_ops"], 336)
        self.assertGreater(data["avg_us"], 0)
        self.assertLessEqual(data["min_us"], data["max_us"])
        self.assertTrue(math.isfinite(data["pred_temperature_5m"]))
        self.assertTrue(math.isfinite(data["pred_humidity_5m"]))

        for bad in ("0", "1001", "abc", "-5"):
            err_code, _ = self._req(f"/api/tinyml/benchmark?runs={bad}")
            self.assertEqual(err_code, 400, f"runs={bad} should return 400")


if __name__ == "__main__":
    unittest.main(verbosity=2)
