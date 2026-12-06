# SMART ROOM — YoloUNO ESP32-S3 + TinyML + CoreIOT + Dual-Option OTA

> **Language:** **English** | [Tiếng Việt](README.vi.md)

Internet of Things course project — a smart room monitoring and control system using YoloUNO (ESP32-S3) to measure temperature and humidity, forecast +5 minute conditions on-device with TinyML, and regulate a PWM fan. It supports an embedded on-device Web UI, a Windows Local Gateway, CoreIOT Cloud integration, and **dual-option OTA firmware updates** (Option A: Local Wi-Fi `espota`; Option B: CoreIOT Platform HTTP OTA).

> **Implemented Scope:** T04 (On-device TinyML), T07 (On-device Web Server), T08 (Local IoT Gateway), T10 (Gateway Monitoring UI), T11 (CoreIOT Dashboard & RPC), T12 (CoreIOT RuleChain), T13 (Alert Notifications), and T14 (Dual-Option OTA: Local Wi-Fi `espota` + CoreIOT HTTP OTA).

---

## 1. Hardware Components & Pinout

| Component               | Role / Connection                                                                        |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| YoloUNO ESP32-S3        | Main MCU (`esp32-s3-devkitc-1`, Arduino framework, 8 MB Flash with dual-OTA partitions)  |
| DHT20                   | Temperature & humidity sensor, I2C, address `0x38`                                       |
| LCD 16x2 I2C            | On-device status display; verified address on target hardware is `0x21`                  |
| OhStem Mini-Fan Module  | PWM speed control (`1000 Hz`, 8-bit), wired to D4–D3 on YoloUNO; firmware pin `GPIO 6`   |
| USB-C Cable / 5V Supply | Initial USB flashing and Serial Monitor (`115200`); standalone USB power for Wi-Fi OTA   |

Tested I2C wiring: **SDA = GPIO 11**, **SCL = GPIO 12**. Always verify physical pinout against your specific board/shield revision.

---

## 2. System Architecture

```mermaid
flowchart TD
  S["DHT20 (0x38) / LCD 16x2 (0x21) / PWM Fan (GPIO 6)"] <--> E["YoloUNO ESP32-S3 (T04 TinyML + T07 WebServer)"]
  E <-->|"HTTP LAN: /api/*"| G["Windows Gateway — FastAPI (T08)"]
  E <--> W["On-device Web UI on YoloUNO (T07)"]
  P["PlatformIO espota :3232"] -->|"T14 Option A: LAN Wi-Fi OTA"| E
  G <-->|"MQTT telemetry / RPC (single client)"| C["CoreIOT Platform"]
  C -->|"T14 Option B: HTTP Firmware API (/api/v1/{TOKEN}/*)"| E
  G <--> L["Gateway Monitoring UI :8000 (T10)"]
  C --> D["Dashboard (T11) / RuleChain (T12) / Notifications (T13)"]
```

- **T04 TinyML:** A `(16, 8)` MLP model trained in `scikit-learn` (`TinyML_Training/train_t04.py`) and exported to `include/model_t04.h` for on-device ESP32-S3 inference (+5 minute temperature and humidity forecast from the last six 1-minute windows).
- **T07 Web Server:** Embedded HTTP server running directly on YoloUNO (SoftAP `SmartRoom-YoloUNO` at `192.168.4.1` and router-assigned STA IP).
- **T08 Local Gateway:** Python/FastAPI service on Windows that periodically polls `/api/status`, forwards telemetry to CoreIOT over MQTT, and relays CoreIOT RPC commands to YoloUNO HTTP APIs.
- **T10 Gateway UI:** Local monitoring & control dashboard at `http://127.0.0.1:8000`.
- **T11–T13 CoreIOT:** Dashboard/RPC (`T11`), temperature alarm RuleChain (`T12`), and Notification Center (`T13`).
- **T14 Dual-Option OTA:**
  - **Option A (`esp32s3_ota`):** PlatformIO `espota` over local Wi-Fi LAN (port `3232`).
  - **Option B (`esp32s3_coreiot_ota`):** CoreIOT Platform OTA over the **HTTP Firmware API** (`/api/v1/{TOKEN}/attributes`, `/firmware`, `/telemetry`) — never opens a second MQTT client, avoiding device token / client-ID collisions with the T08 Gateway.

> **Important MQTT/OTA architecture note:** Firmware keeps `DIRECT_COREIOT_ENABLED = false` in `src/main.cpp` so the Windows Gateway remains the sole MQTT client using the CoreIOT device token. Option B (`esp32s3_coreiot_ota`) uses HTTP REST only for firmware polling/download and `fw_state` telemetry, so it runs safely alongside the Gateway.

---

## 3. Project Structure

```text
SmartRoom_IoT/
├── .gitignore                        # Ignores secrets.h, .env, .pio/, __pycache__/, .venv/, *.bin, *.elf, logs
├── README.md                         # Default documentation (Standard English)
├── README.vi.md                      # Optional Vietnamese documentation
├── platformio.ini                    # 3 envs: esp32s3, esp32s3_ota (Option A), esp32s3_coreiot_ota (Option B)
├── platformio_override.ini.example   # Local LAN IP / OTA auth / FIRMWARE_VERSION override template (copy -> platformio_override.ini)
├── src/
│   ├── main.cpp                      # YoloUNO firmware: DHT20, LCD, PWM fan, TinyML, Web UI, ArduinoOTA
│   ├── coreiot_ota.h                 # CoreIOT HTTP OTA interface (Option B)
│   └── coreiot_ota.cpp               # CoreIOT HTTP OTA implementation: shared-attribute polling, .bin flash, checksum & NVS anti-loop
├── include/
│   ├── model_t04.h                   # Trained TinyML weights and predict() function (namespace TinyRoom)
│   ├── secrets.example.h             # Credentials template for Wi-Fi, CoreIOT token, OTA/AP passwords
│   └── secrets.h                     # (Local untracked file copied from secrets.example.h — NEVER commit)
├── gateway/
│   ├── gateway.py                    # Local IoT Gateway (FastAPI + CoreIOT MQTT)
│   ├── dashboard.html                # T10 Gateway Monitoring UI (English default with EN/VI switcher)
│   ├── requirements.txt              # Python dependencies for Gateway
│   ├── .env.example                  # Gateway environment variable template
│   └── .env                          # (Local untracked file copied from .env.example — NEVER commit)
└── TinyML_Training/
    ├── train_t04.py                  # Trains MLP from CoreIOT CSV (--csv <path>) and exports model_t04.h
    ├── collect_data.py               # (Optional) Stdlib collector polling /api/status into semicolon-delimited CSV
    └── evaluation.txt                # Sample training evaluation report
```

---

## 4. Security & Initial Setup

### 4.1. Create local secret/config files (required before flashing hardware)

1. **Firmware credentials (`include/secrets.h`):**
   ```powershell
   Copy-Item include\secrets.example.h include\secrets.h
   ```
   Edit `include/secrets.h` with your local values:
   - `SECRET_WIFI_SSID` / `SECRET_WIFI_PASSWORD`: LAN Wi-Fi shared with the Gateway PC.
   - `SECRET_MQTT_TOKEN`: CoreIOT Device Access Token (required for **Option B CoreIOT OTA**).
   - `SECRET_OTA_PASSWORD`: ArduinoOTA password (minimum 8 characters, required for **Option A**).
   - `SECRET_AP_PASSWORD`: Fallback SoftAP password for `SmartRoom-YoloUNO`.

   *(Note: If `include/secrets.h` is absent, the firmware still compiles cleanly using safe placeholder fallbacks, and Wi-Fi STA / OTA stay safely disabled with Serial warnings.)*

2. **Local OTA overrides (`platformio_override.ini`):**
   ```powershell
   Copy-Item platformio_override.ini.example platformio_override.ini
   ```
   Edit `platformio_override.ini` to set `upload_port` (YoloUNO STA IP) and `--auth=` matching `SECRET_OTA_PASSWORD`.
   > **Windows encoding note:** Save `platformio_override.ini` as **UTF-8 without BOM** (use `Copy-Item` or VS Code's default UTF-8; avoid PowerShell 5.1 `Set-Content -Encoding utf8` which adds a BOM that breaks PlatformIO's INI parser).

3. **Gateway configuration (`gateway/.env`):**
   ```powershell
   Copy-Item gateway\.env.example gateway\.env
   ```

---

## 5. Building & Uploading YoloUNO Firmware

Open the repository root `SmartRoom_IoT/` in VS Code with **PlatformIO IDE** (or invoke `pio` / `%USERPROFILE%\.platformio\penv\Scripts\pio.exe`):

| Environment             | Protocol / Purpose                                          | CLI Command                                 |
| ----------------------- | ----------------------------------------------------------- | ------------------------------------------- |
| `esp32s3`               | Default USB upload (Option A `ArduinoOTA` enabled)          | `pio run -e esp32s3 -t upload`              |
| `esp32s3_ota`           | **T14 Option A:** Local Wi-Fi LAN OTA (`espota`, port 3232) | `pio run -e esp32s3_ota -t upload`          |
| `esp32s3_coreiot_ota`   | **T14 Option B:** Build/Upload with CoreIOT HTTP OTA active | `pio run -e esp32s3_coreiot_ota -t upload`  |

- All three environments pin `board_build.partitions = default_8MB.csv`, providing `otadata` (`0x2000`) and dual 3.18 MB OTA slots (`ota_0` and `ota_1`, `0x330000` each).
- Offline build verification (no hardware required):
  ```powershell
  pio run -e esp32s3
  pio run -e esp32s3_ota
  pio run -e esp32s3_coreiot_ota
  ```

### Checking the On-Device HTTP API & Web UI (T07)

Open `http://<YOLOUNO_STA_IP>/` (or connect to SoftAP `SmartRoom-YoloUNO` -> `http://192.168.4.1/`):
- The embedded Web UI displays temperature, humidity, TinyML +5m forecast, `AUTO` / `MANUAL` / `PWM` fan controls, sensor status, **Firmware**, and **OTA state** (English default with an `EN / VI` language toggle).
- `GET http://<YOLOUNO_STA_IP>/api/status` returns JSON including both existing fields and OTA metadata:
  ```json
  {
    "temperature": 31.82,
    "humidity": 59.52,
    "pred_temperature_5m": 31.96,
    "pred_humidity_5m": 60.84,
    "fan": true,
    "fan_speed": 60,
    "mode": "auto",
    "sensor_ok": true,
    "firmware_title": "SmartRoom-YoloUNO",
    "firmware_version": "T14-OTA-PWM-v4",
    "local_ota_ready": true,
    "coreiot_ota_enabled": true,
    "ota_state": "IDLE",
    "ota_target_version": null,
    "ota_error": null
  }
  ```

---

## 6. TinyML (T04) & PWM Fan Control

### T04 — On-Device TinyML & Model Retraining
- On ESP32-S3, the firmware averages sensor samples into 1-minute buckets; after **6 consecutive minutes**, `TinyRoom::predict()` runs on-device to forecast temperature and humidity +5 minutes ahead.
- To retrain `model_t04.h` from a CoreIOT CSV export:
  ```powershell
  cd TinyML_Training
  python train_t04.py --csv path\to\coreiot_export.csv
  ```
  *(Requires `numpy`, `pandas`, `scikit-learn`. Copy the generated `TinyML_Training/model_t04.h` to `include/model_t04.h` to bundle updated weights into firmware.)*
- **(Optional)** Collect CSV training data directly from the Gateway or YoloUNO (pure Python stdlib, zero external dependencies):
  ```powershell
  python TinyML_Training\collect_data.py --url http://127.0.0.1:8000/api/status --output TinyML_Training\collected_data.csv --interval 10
  ```

### PWM Fan Control Table (AUTO / MANUAL)

| Temperature in AUTO | Target PWM |
| ------------------- | ---------: |
| Below 28°C          |         0% |
| 28–30°C             |        40% |
| 30–32°C             |        60% |
| 32–35°C             |        80% |
| 35°C and above      |       100% |

AUTO applies `0.25°C` hysteresis to prevent rapid speed oscillation; in MANUAL, any non-zero duty cycle below `40%` is clamped up to `40%` so the mini-fan motor starts reliably.

---

## 7. Local IoT Gateway (T08 / T10) & CoreIOT (T11–T13)

### Running the Windows Gateway

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit `gateway/.env` with `YOLOUNO_BASE_URL=http://<YOLOUNO_STA_IP>`, `ENABLE_GATEWAY_COREIOT=true`, and `COREIOT_DEVICE_TOKEN=<TOKEN>`, then run:

```powershell
.\.venv\Scripts\python.exe gateway.py
```

Open `http://127.0.0.1:8000` and verify `YoloUNO: ONLINE` and `CoreIOT: CONNECTED`.

### CoreIOT (T11 / T12 / T13)
- **T11 (Dashboard & RPC):** Time-series charts for `temperature`, `humidity`, `pred_temperature_5m`, `pred_humidity_5m`, plus RPC widgets (`setFan`, `setMode`, `setFanSpeed`) routed via the Gateway.
- **T12 (RuleChain):** `SmartRoom_Temperature_RuleChain` raises `High Temperature` (`Warning`) when `temperature > 30°C`, clears the alarm when `temperature <= 29°C`, and preserves state inside `(29°C, 30°C]`.
- **T13 (Notification Center):** `SmartRoom_HighTemp_Notification` rule + `SmartRoom_HighTemp_Template` delivers alerts into the CoreIOT Notification Inbox.

---

## 8. Technology Elements

| Code    | Feature                            | Implementation Summary                                                                       |
| ------- | ---------------------------------- | -------------------------------------------------------------------------------------------- |
| **T04** | On-device TinyML Inference         | MLP `(16, 8)` in `include/model_t04.h` trained via `train_t04.py --csv`; +5m T/H forecast    |
| **T07** | On-device Web Server               | Embedded HTTP server on YoloUNO (`/` Web UI, `/api/status`, `/api/mode`, `/api/fan*`)        |
| **T08** | Local IoT Gateway                  | Python/FastAPI service polling LAN `/api/status` and bridging MQTT telemetry/RPC to CoreIOT  |
| **T10** | Gateway Monitoring UI              | Dashboard at `http://127.0.0.1:8000` with live telemetry, PWM controls, and event history    |
| **T11** | CoreIOT Dashboard & Remote Control | CoreIOT device telemetry charts and remote fan RPC controls (`setFan`, `setMode`, `setFanSpeed`) |
| **T12** | CoreIOT RuleChain                  | `SmartRoom_Temperature_RuleChain` alarm threshold hysteresis (`>30°C` active, `<=29°C` clear) |
| **T13** | Alert Notifications                | CoreIOT Notification Rule & Inbox alerts (`High Temperature - Smart Room`)                   |
| **T14** | Dual-Option OTA Firmware Update    | **Option A:** `esp32s3_ota` (`espota` :3232) · **Option B:** `esp32s3_coreiot_ota` (HTTP API) |

---

## 9. OTA Firmware Update Workflows (T14)

### 9.1. Option A — Local Wi-Fi OTA (`espota`)

1. Ensure `include/secrets.h` has valid `SECRET_WIFI_SSID`, `SECRET_WIFI_PASSWORD`, and `SECRET_OTA_PASSWORD` (at least 8 characters).
2. Flash initial OTA-capable firmware over USB:
   ```powershell
   pio run -e esp32s3 -t upload
   pio device monitor -b 115200
   ```
   Wait for Serial Monitor to print `[OTA] Ready at <YOLOUNO_STA_IP>:3232, hostname=smartroom-yolouno`.
3. Create `platformio_override.ini` from `platformio_override.ini.example` (saved as UTF-8 without BOM), set `upload_port = <YOLOUNO_STA_IP>`, `--auth=<SECRET_OTA_PASSWORD>`, and optionally bump `firmware_version`:
   ```ini
   [common]
   firmware_version = T14-OTA-PWM-v5

   [env:esp32s3_ota]
   upload_port = 192.168.1.100
   upload_flags =
       --port=3232
       --auth=YOUR_LOCAL_OTA_PASSWORD
   ```
4. Upload over Wi-Fi (with PC and YoloUNO on the same LAN):
   ```powershell
   pio run -e esp32s3_ota -t upload
   ```
5. After reboot, verify `http://<YOLOUNO_STA_IP>/api/status` reports the new `firmware_version` and `"sensor_ok": true`.

---

### 9.2. Option B — CoreIOT Platform HTTP OTA (`esp32s3_coreiot_ota`)

1. **Flash baseline firmware via USB (`T14-OTA-PWM-v4`):**
   - Ensure `include/secrets.h` has your real `SECRET_MQTT_TOKEN` (CoreIOT Device Access Token).
   - Flash with the CoreIOT OTA environment:
     ```powershell
     pio run -e esp32s3_coreiot_ota -t upload
     pio device monitor -b 115200
     ```
   - Serial Monitor logs `[CoreIOT OTA] Enabled (HTTP API: http://app.coreiot.io, poll=30s, fw=SmartRoom-YoloUNO/T14-OTA-PWM-v4)` and `[CoreIOT OTA] Telemetry (BOOT) HTTP 200`.
   - Windows Gateway (`gateway.py`) can stay running concurrently with zero MQTT client-ID/token collisions.

2. **Build the updated `.bin` (`T14-OTA-PWM-v5`):**
   - Bump `firmware_version` in `platformio_override.ini`:
     ```ini
     [common]
     firmware_version = T14-OTA-PWM-v5
     ```
   - Build only (do **not** upload over USB):
     ```powershell
     pio run -e esp32s3_coreiot_ota
     ```
   - Output binary: `.pio\build\esp32s3_coreiot_ota\firmware.bin`.

3. **Upload & assign in CoreIOT:**
   - Open CoreIOT -> **OTA updates** -> **+** (**Add firmware package**):
     - **Title:** `SmartRoom-YoloUNO` (must match `FIRMWARE_TITLE`)
     - **Version:** `T14-OTA-PWM-v5`
     - **Device profile:** select your device's profile
     - **Checksum algorithm:** `SHA256` (or `MD5` / `SHA512` / `CRC32`)
     - **File:** select `.pio\build\esp32s3_coreiot_ota\firmware.bin` -> **Add**.
   - Open **Devices** -> select your YoloUNO device -> assign the `SmartRoom-YoloUNO (T14-OTA-PWM-v5)` firmware package -> **Save**.

4. **Verify rollout:**
   - Within ~30 seconds, YoloUNO polls shared attributes, turns the fan OFF safely, downloads and verifies the firmware checksum, reports `DOWNLOADING -> DOWNLOADED -> VERIFIED -> UPDATING` over HTTP telemetry, reboots, and reports `UPDATED`.
   - Confirm `http://<YOLOUNO_STA_IP>/api/status` shows `"firmware_version": "T14-OTA-PWM-v5"`, `"ota_state": "UPDATED"`, and `"sensor_ok": true`.

---

## 10. Troubleshooting

| Symptom                                   | What to Check                                                                                                         |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Serial prints `[WiFi] STA disabled...`    | `include/secrets.h` is missing or still uses `CHANGE_ME_*` placeholders                                               |
| `[CoreIOT OTA] Disabled: set SECRET_...`  | `SECRET_MQTT_TOKEN` is still a placeholder in `include/secrets.h`                                                     |
| PlatformIO error `No section headers`     | `platformio_override.ini` has a UTF-8 BOM; re-save as UTF-8 without BOM                                               |
| Gateway reports `YoloUNO unavailable`     | Check the current STA IP in Serial Monitor, update `YOLOUNO_BASE_URL` in `gateway/.env`, and restart Gateway          |
| CoreIOT badge shows `TEST MODE`           | Verify `ENABLE_GATEWAY_COREIOT=true` and valid `COREIOT_DEVICE_TOKEN` in `gateway/.env`, then restart Gateway         |
| OTA `No response from device` after auth  | Verify PC & YoloUNO share the same LAN, Windows Firewall allows Python/espota, and `upload_port` matches board IP     |
| API returns `pred_*: null`                | Wait ~6 minutes after boot/reboot for 6 full 1-minute buckets to accumulate                                           |
| Fan does not spin at low PWM              | Use 40% or higher; check D4–D3 wiring, power supply, and MANUAL mode                                                  |
