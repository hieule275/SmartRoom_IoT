"""Smart Room T08/T10 PC gateway: YoloUNO LAN HTTP <-> CoreIOT MQTT."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smartroom-gateway")

DEVICE_URL = os.getenv("YOLOUNO_BASE_URL", "http://192.168.1.13").rstrip("/")
MQTT_HOST = os.getenv("COREIOT_HOST", "app.coreiot.io")
MQTT_PORT = int(os.getenv("COREIOT_PORT", "1883"))
DEVICE_TOKEN = os.getenv("COREIOT_DEVICE_TOKEN", "")
POLL_SECONDS = max(2.5, float(os.getenv("POLL_INTERVAL_SECONDS", "5")))
CLOUD_ENABLED = os.getenv("ENABLE_GATEWAY_COREIOT", "false").lower() == "true"

TELEMETRY_TOPIC = "v1/devices/me/telemetry"
RPC_REQUEST_TOPIC = "v1/devices/me/rpc/request/+"
RPC_PREFIX = "v1/devices/me/rpc/request/"
RPC_RESPONSE_PREFIX = "v1/devices/me/rpc/response/"

_parsed = urlparse(DEVICE_URL)
if _parsed.scheme != "http" or not _parsed.hostname or _parsed.username or _parsed.password:
    raise ValueError("YOLOUNO_BASE_URL must be a plain http://LAN-IP address")


class Gateway:
    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.device: dict[str, Any] = {}
        self.device_online = False
        self.mqtt_online = False
        self.last_sample_at: str | None = None
        self.last_cloud_at: str | None = None
        self.error: str | None = None
        self.events: deque[dict[str, str]] = deque(maxlen=40)
        self.history: deque[tuple[float, float, float]] = deque(maxlen=120)
        self.thread: threading.Thread | None = None
        self.client: mqtt.Client | None = None

    def event(self, message: str) -> None:
        log.info(message)
        with self.lock:
            self.events.appendleft({"at": datetime.now().strftime("%H:%M:%S"), "text": message})

    def device_request(self, path: str, *, method: str = "GET") -> dict[str, Any]:
        # Fixed known paths only, not a user-provided arbitrary URL.
        url = DEVICE_URL + path
        response = requests.request(method, url, timeout=(1.5, 3.0), allow_redirects=False)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("YoloUNO returned non-object JSON")
        return result

    def set_mode(self, mode: str) -> dict[str, Any]:
        if mode not in ("auto", "manual"):
            raise ValueError("Mode must be auto or manual")
        data = self.device_request("/api/mode?value=" + mode, method="POST")
        self.store_device(data)
        self.publish_current()
        self.event("Mode set to " + mode)
        return data

    def set_fan(self, value: bool, *, from_cloud: bool = False) -> dict[str, Any]:
        # CoreIOT original setFan automatically switches to MANUAL.
        if from_cloud:
            self.device_request("/api/mode?value=manual", method="POST")
        data = self.device_request("/api/fan?state=" + ("on" if value else "off"), method="POST")
        self.store_device(data)
        self.publish_current()
        self.event("Fan set to " + ("ON" if value else "OFF"))
        return data

    def set_fan_speed(self, percent: int, *, from_cloud: bool = False) -> dict[str, Any]:
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise ValueError("Fan speed must be an integer from 0 to 100")
        if from_cloud:
            self.device_request("/api/mode?value=manual", method="POST")
        data = self.device_request("/api/fan-speed?value=" + str(percent), method="POST")
        self.store_device(data)
        self.publish_current()
        self.event("Fan PWM set to " + str(data.get("fan_speed", percent)) + "%")
        return data

    def store_device(self, data: dict[str, Any]) -> None:
        with self.lock:
            self.device = data
            t, h = data.get("temperature"), data.get("humidity")
            if isinstance(t, (int, float)) and isinstance(h, (int, float)) and data.get("sensor_ok"):
                self.history.append((time.monotonic(), float(t), float(h)))
            self.device_online = True
            self.last_sample_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.error = None

    def publish_current(self) -> None:
        if not (CLOUD_ENABLED and self.client and self.client.is_connected()):
            return
        with self.lock:
            data = dict(self.device)
        if not data or not data.get("sensor_ok"):
            return
        keys = ("temperature", "humidity", "fan", "fan_speed", "mode", "pred_temperature_5m",
                "pred_humidity_5m", "tinyml_inference_us", "tinyml_inference_avg_us",
                "firmware_version")
        payload = {k: data[k] for k in keys if k in data and data[k] is not None}
        with self.lock:
            recent = [(t, h) for when, t, h in self.history if time.monotonic() - when <= 60]
        if recent:
            payload["gateway_avg_temperature_1m"] = round(sum(t for t, _ in recent) / len(recent), 2)
            payload["gateway_avg_humidity_1m"] = round(sum(h for _, h in recent) / len(recent), 2)
        if not payload:
            return
        info = self.client.publish(TELEMETRY_TOPIC, json.dumps(payload, separators=(",", ":")), qos=1)
        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            with self.lock:
                self.last_cloud_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        else:
            self.event("MQTT publish failed (rc=" + str(info.rc) + ")")

    def on_connect(self, client: mqtt.Client, userdata: Any, flags: Any,
                   reason_code: Any, properties: Any) -> None:
        good = not bool(reason_code.is_failure)
        with self.lock:
            self.mqtt_online = good
        if good:
            client.subscribe(RPC_REQUEST_TOPIC, qos=1)
            self.event("CoreIOT connected; subscribed to RPC")
            self.publish_current()
        else:
            self.event("CoreIOT connection rejected: " + str(reason_code))

    def on_disconnect(self, client: mqtt.Client, userdata: Any,
                      disconnect_flags: Any, reason_code: Any, properties: Any) -> None:
        with self.lock:
            self.mqtt_online = False
        self.event("CoreIOT disconnected: " + str(reason_code))

    def on_message(self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage) -> None:
        if not message.topic.startswith(RPC_PREFIX):
            return
        request_id = message.topic.removeprefix(RPC_PREFIX)
        if not request_id or "/" in request_id:
            return
        try:
            request = json.loads(message.payload)
            method = request.get("method")
            param = request.get("params")
            if method == "setMode" and isinstance(param, str) and param in ("auto", "manual"):
                state = self.set_mode(param)
            elif method == "setFan" and isinstance(param, bool):
                state = self.set_fan(param, from_cloud=True)
            elif method == "setFanSpeed" and type(param) is int and 0 <= param <= 100:
                state = self.set_fan_speed(param, from_cloud=True)
            else:
                raise ValueError("Unsupported RPC method or invalid params")
            response = {"success": True, "fan": state.get("fan"),
                        "fan_speed": state.get("fan_speed"), "mode": state.get("mode")}
            self.event("RPC " + str(method) + " forwarded to YoloUNO")
        except (ValueError, requests.RequestException, json.JSONDecodeError) as exc:
            response = {"success": False, "error": str(exc)[:180]}
            self.event("RPC failed: " + str(exc))
        client.publish(RPC_RESPONSE_PREFIX + request_id, json.dumps(response), qos=1)

    def poll_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                data = self.device_request("/api/status")
                was_offline = not self.device_online
                self.store_device(data)
                if was_offline:
                    self.event("YoloUNO online: " + DEVICE_URL)
                self.publish_current()
            except (requests.RequestException, ValueError) as exc:
                with self.lock:
                    self.device_online = False
                    self.error = str(exc)
                self.event("YoloUNO unavailable: " + str(exc))
            self.stop_event.wait(POLL_SECONDS)

    def start(self) -> None:
        if CLOUD_ENABLED:
            if not DEVICE_TOKEN or DEVICE_TOKEN.startswith("REPLACE_"):
                raise RuntimeError("Set COREIOT_DEVICE_TOKEN in .env")
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                      client_id="SmartRoom-PC-Gateway", protocol=mqtt.MQTTv311)
            self.client.username_pw_set(DEVICE_TOKEN)
            self.client.on_connect = self.on_connect
            self.client.on_disconnect = self.on_disconnect
            self.client.on_message = self.on_message
            self.client.connect_async(MQTT_HOST, MQTT_PORT, 30)
            self.client.loop_start()
        else:
            self.event("TEST MODE: cloud forwarding disabled")
        self.thread = threading.Thread(target=self.poll_loop, name="yolouno-poll", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)
        if self.client:
            self.client.disconnect()
            self.client.loop_stop()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            recent = [(t, h) for when, t, h in self.history if time.monotonic() - when <= 60]
            averages = ({"temperature": round(sum(t for t, _ in recent) / len(recent), 2),
                         "humidity": round(sum(h for _, h in recent) / len(recent), 2),
                         "samples": len(recent)} if recent else None)
            return {"device": dict(self.device), "device_online": self.device_online,
                    "mqtt_online": self.mqtt_online, "cloud_enabled": CLOUD_ENABLED,
                    "yolouno_url": DEVICE_URL, "last_sample_at": self.last_sample_at,
                    "last_cloud_at": self.last_cloud_at, "error": self.error,
                    "events": list(self.events), "avg_1m": averages}


gateway = Gateway()


@asynccontextmanager
async def lifespan(app: FastAPI):
    gateway.start()
    try:
        yield
    finally:
        gateway.stop()


app = FastAPI(title="Smart Room Local IoT Gateway", lifespan=lifespan)


class ModeCommand(BaseModel):
    mode: str


class FanCommand(BaseModel):
    fan: bool


class FanSpeedCommand(BaseModel):
    fan_speed: int


@app.get("/")
def index():
    return FileResponse(Path(__file__).with_name("dashboard.html"))


@app.get("/api/status")
def status():
    return gateway.snapshot()


@app.post("/api/mode")
def mode_command(command: ModeCommand):
    try:
        return gateway.set_mode(command.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="YoloUNO unreachable: " + str(exc)) from exc


@app.post("/api/fan")
def fan_command(command: FanCommand):
    try:
        return gateway.set_fan(command.fan)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="YoloUNO rejected command: " + str(exc)) from exc


@app.post("/api/fan-speed")
def fan_speed_command(command: FanSpeedCommand):
    try:
        return gateway.set_fan_speed(command.fan_speed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail="YoloUNO rejected command: " + str(exc)) from exc


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000, reload=False)
