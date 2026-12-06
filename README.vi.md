# SMART ROOM — YoloUNO ESP32-S3 + TinyML + CoreIOT + Dual-Option OTA

> **Ngôn ngữ / Language:** [English](README.md) | **Tiếng Việt**

Đồ án môn Internet of Things — hệ thống phòng thông minh giám sát nhiệt độ, độ ẩm, dự báo +5 phút bằng TinyML ngay trên vi điều khiển và điều khiển tốc độ quạt PWM. Hệ thống hỗ trợ Web UI cục bộ trên thiết bị, Local Gateway trên Windows, nền tảng CoreIOT và **cập nhật firmware OTA theo cả 2 tùy chọn** (Option A: Local Wi-Fi `espota` và Option B: CoreIOT Platform HTTP OTA).

> **Phạm vi triển khai:** T04 (TinyML trên thiết bị), T07 (Web Server trên thiết bị), T08 (Local IoT Gateway), T10 (Gateway Monitoring UI), T11 (CoreIOT Dashboard & RPC), T12 (CoreIOT RuleChain), T13 (Alert Notifications) và T14 (OTA 2 tùy chọn: Local Wi-Fi `espota` + CoreIOT HTTP OTA).

---

## 1. Thành phần phần cứng & Sơ đồ chân

| Thành phần              | Vai trò / Kết nối                                                                        |
| ----------------------- | ---------------------------------------------------------------------------------------- |
| YoloUNO ESP32-S3        | Vi điều khiển chính (`esp32-s3-devkitc-1`, Arduino framework, Flash 8 MB dual-OTA)       |
| DHT20                   | Cảm biến nhiệt độ và độ ẩm, I2C, địa chỉ `0x38`                                          |
| LCD 16×2 I2C            | Hiển thị tại thiết bị; địa chỉ được kiểm tra ở phần cứng mẫu là `0x21`                   |
| Module quạt mini OhStem | Điều chỉnh PWM (`1000 Hz`, 8-bit), cắm cổng D4–D3 trên YoloUNO; chân firmware `GPIO 6`   |
| Cáp USB-C / nguồn USB   | Nạp firmware USB lần đầu, xem Serial (`115200`); sau đó cấp nguồn để chạy/OTA qua Wi-Fi  |

I2C trong cấu hình đã thử nghiệm: **SDA = GPIO 11**, **SCL = GPIO 12**. Đấu nối phải đúng sơ đồ của board/shield sử dụng thực tế.

---

## 2. Kiến trúc hệ thống

```mermaid
flowchart TD
  S["DHT20 (0x38) / LCD 16x2 (0x21) / Quạt PWM (GPIO 6)"] <--> E["YoloUNO ESP32-S3 (T04 TinyML + T07 WebServer)"]
  E <-->|"HTTP LAN: /api/*"| G["Windows Gateway — FastAPI (T08)"]
  E <--> W["Web UI trực tiếp trên YoloUNO (T07)"]
  P["PlatformIO espota :3232"] -->|"T14 Option A: LAN Wi-Fi OTA"| E
  G <-->|"MQTT telemetry / RPC (1 client duy nhất)"| C["CoreIOT Platform"]
  C -->|"T14 Option B: HTTP Firmware API (/api/v1/{TOKEN}/*)"| E
  G <--> L["Gateway Monitoring UI :8000 (T10)"]
  C --> D["Dashboard (T11) / RuleChain (T12) / Notifications (T13)"]
```

- **T04 TinyML:** Mô hình MLP `(16, 8)` huấn luyện bằng `scikit-learn` (`TinyML_Training/train_t04.py`) xuất ra `include/model_t04.h` chạy trực tiếp trên ESP32-S3 (dự báo T/H +5 phút từ 6 cửa sổ 1 phút gần nhất).
- **T07 Web Server:** HTTP Server chạy **ngay trên YoloUNO** (AP `SmartRoom-YoloUNO` ở `192.168.4.1` hoặc IP STA do router cấp).
- **T08 Local Gateway:** Python/FastAPI chạy trên PC Windows, định kỳ đọc `/api/status` của YoloUNO, chuyển telemetry lên CoreIOT qua MQTT và chuyển RPC từ CoreIOT về HTTP API trên YoloUNO.
- **T10 Gateway UI:** Giao diện giám sát/điều khiển chạy tại `http://127.0.0.1:8000`.
- **T11–T13 CoreIOT:** Dashboard/RPC (`T11`), RuleChain cảnh báo nhiệt độ (`T12`) và Notification Center (`T13`).
- **T14 Dual-Option OTA:**
  - **Option A (`esp32s3_ota`):** PlatformIO `espota` nạp qua Wi-Fi LAN (cổng `3232`).
  - **Option B (`esp32s3_coreiot_ota`):** CoreIOT Platform OTA qua **HTTP Firmware API** (`/api/v1/{TOKEN}/attributes`, `/firmware`, `/telemetry`) — không mở kết nối MQTT thứ hai nên **không xung đột** token/client-ID với Gateway T08.

> **Quan trọng về kiến trúc MQTT/OTA:** Bản demo giữ `DIRECT_COREIOT_ENABLED = false` trong `src/main.cpp` để Windows Gateway là kết nối MQTT duy nhất dùng Device Access Token. Option B (`esp32s3_coreiot_ota`) chỉ giao tiếp HTTP REST với CoreIOT để tải OTA và báo `fw_state`, nên hoàn toàn tương thích khi chạy song song với Gateway.

---

## 3. Cấu trúc dự án

```text
SmartRoom_IoT/
├── .gitignore                        # Bỏ qua secrets.h, .env, .pio/, __pycache__/, .venv/, *.bin, *.elf, logs
├── README.md                         # Tài liệu tiếng Anh mặc định (Standard English)
├── README.vi.md                      # Tài liệu tiếng Việt (tùy chọn)
├── platformio.ini                    # 3 môi trường: esp32s3, esp32s3_ota (Option A), esp32s3_coreiot_ota (Option B)
├── platformio_override.ini.example   # Mẫu cấu hình IP LAN / OTA auth / FIRMWARE_VERSION cục bộ (copy -> platformio_override.ini)
├── src/
│   ├── main.cpp                      # Firmware YoloUNO: DHT20, LCD, PWM fan, TinyML, Web UI, ArduinoOTA
│   ├── coreiot_ota.h                 # Interface CoreIOT HTTP OTA (Option B)
│   └── coreiot_ota.cpp               # Triển khai CoreIOT HTTP OTA: poll shared attributes, tải .bin, Verify checksum, NVS anti-loop
├── include/
│   ├── model_t04.h                   # Trọng số và hàm suy luận TinyML (namespace TinyRoom)
│   ├── secrets.example.h             # Mẫu khai báo Wi-Fi, CoreIOT token, OTA/AP password
│   └── secrets.h                     # (Tự tạo cục bộ từ secrets.example.h — KHÔNG commit)
├── gateway/
│   ├── gateway.py                    # Local IoT Gateway (FastAPI + CoreIOT MQTT)
│   ├── dashboard.html                # Giao diện Gateway T10 (mặc định EN, có nút chuyển EN/VI)
│   ├── requirements.txt              # Thư viện Python cho Gateway
│   ├── .env.example                  # Mẫu biến môi trường Gateway
│   └── .env                          # (Tự tạo cục bộ từ .env.example — KHÔNG commit)
└── TinyML_Training/
    ├── train_t04.py                  # Huấn luyện MLP từ CSV CoreIOT (--csv <path>) và xuất model_t04.h
    ├── collect_data.py               # (Tùy chọn) Thu thập dữ liệu /api/status thành CSV chuẩn ; cho TinyML
    └── evaluation.txt                # Kết quả đánh giá mẫu khi huấn luyện
```

---

## 4. Cấu hình bảo mật & Cài đặt ban đầu

### 4.1. Tạo file bí mật cục bộ (bắt buộc trước khi flash lên board)

1. **Credentials firmware (`include/secrets.h`):**
   ```powershell
   Copy-Item include\secrets.example.h include\secrets.h
   ```
   Mở `include/secrets.h` và điền các giá trị thật của bạn:
   - `SECRET_WIFI_SSID` / `SECRET_WIFI_PASSWORD`: Wi-Fi LAN dùng chung với PC chạy Gateway.
   - `SECRET_MQTT_TOKEN`: CoreIOT Device Access Token (cần cho **Option B CoreIOT OTA**).
   - `SECRET_OTA_PASSWORD`: Mật khẩu ArduinoOTA (tối thiểu 8 ký tự, cần cho **Option A**).
   - `SECRET_AP_PASSWORD`: Mật khẩu SoftAP dự phòng `SmartRoom-YoloUNO`.

   *(Lưu ý: Nếu chưa có `include/secrets.h`, firmware vẫn biên dịch thành công nhờ fallback placeholder an toàn, nhưng Wi-Fi STA và OTA sẽ tự động tắt với thông báo trên Serial.)*

2. **Cấu hình OTA cục bộ (`platformio_override.ini`):**
   ```powershell
   Copy-Item platformio_override.ini.example platformio_override.ini
   ```
   Mở `platformio_override.ini` và cập nhật `upload_port` (IP STA của YoloUNO) cùng `--auth=` khớp `SECRET_OTA_PASSWORD`.
   > **Lưu ý trên Windows:** Hãy lưu `platformio_override.ini` ở định dạng UTF-8 **không có BOM** (dùng `Copy-Item` hoặc VS Code mặc định `UTF-8`, không dùng PowerShell `Set-Content -Encoding utf8` vì PowerShell 5.1 thêm BOM khiến PlatformIO báo lỗi parser).

3. **Cấu hình Gateway (`gateway/.env`):**
   ```powershell
   Copy-Item gateway\.env.example gateway\.env
   ```

---

## 5. Build & Upload Firmware YoloUNO

Mở thư mục gốc `SmartRoom_IoT/` bằng VS Code + **PlatformIO IDE** (hoặc chạy CLI `pio` / `%USERPROFILE%\.platformio\penv\Scripts\pio.exe`):

| Environment             | Giao thức / Mục đích                                      | Lệnh CLI                                    |
| ----------------------- | --------------------------------------------------------- | ------------------------------------------- |
| `esp32s3`               | Nạp USB mặc định (chỉ bật Option A `ArduinoOTA`)          | `pio run -e esp32s3 -t upload`              |
| `esp32s3_ota`           | **T14 Option A:** Nạp qua Wi-Fi LAN (`espota`, cổng 3232) | `pio run -e esp32s3_ota -t upload`          |
| `esp32s3_coreiot_ota`   | **T14 Option B:** Build/Nạp hỗ trợ CoreIOT HTTP OTA       | `pio run -e esp32s3_coreiot_ota -t upload`  |

- Cả 3 môi trường sử dụng bảng phân vùng `default_8MB.csv` gồm `otadata` (`0x2000`) và 2 slot ứng dụng `ota_0` / `ota_1` (`0x330000` = 3,342,336 bytes mỗi slot), hỗ trợ hoán đổi slot OTA an toàn.
- Khi cần kiểm tra build không có phần cứng:
  ```powershell
  pio run -e esp32s3
  pio run -e esp32s3_ota
  pio run -e esp32s3_coreiot_ota
  ```

### Kiểm tra HTTP API & Web UI trên thiết bị (T07)

Truy cập `http://<YOLOUNO_STA_IP>/` (hoặc kết nối AP `SmartRoom-YoloUNO` -> `http://192.168.4.1/`):
- Web UI hiển thị nhiệt độ, độ ẩm, dự báo TinyML +5 phút, điều khiển `AUTO` / `MANUAL` / `PWM`, trạng thái cảm biến, **Firmware** và **OTA state** (có nút chuyển ngôn ngữ `EN | VI`).
- Endpoint `GET http://<YOLOUNO_STA_IP>/api/status` trả về JSON gồm cả trường cũ lẫn trạng thái OTA:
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

## 6. TinyML (T04) & Điều khiển quạt PWM

### T04 — TinyML on-device & Huấn luyện lại mô hình
- Trên ESP32-S3, firmware gom mẫu theo cửa sổ 1 phút; sau **6 phút liên tục** sẽ chạy `TinyRoom::predict()` suy luận nhiệt độ/độ ẩm +5 phút.
- Để huấn luyện lại `model_t04.h` từ CSV export trên CoreIOT:
  ```powershell
  cd TinyML_Training
  python train_t04.py --csv path\to\coreiot_export.csv
  ```
  *(Yêu cầu `numpy`, `pandas`, `scikit-learn`. Sau khi chạy xong, copy `TinyML_Training/model_t04.h` sang `include/model_t04.h` nếu muốn cập nhật trọng số mới vào firmware.)*
- **(Tùy chọn)** Nếu cần thu thập CSV trực tiếp từ LAN Gateway hoặc YoloUNO (không cần thư viện ngoài, dùng Python stdlib):
  ```powershell
  python TinyML_Training\collect_data.py --url http://127.0.0.1:8000/api/status --output TinyML_Training\collected_data.csv --interval 10
  ```

### Bảng điều khiển quạt PWM (AUTO / MANUAL)

| Nhiệt độ trong AUTO | PWM mục tiêu |
| ------------------- | -----------: |
| Dưới 28°C           |           0% |
| 28–30°C             |          40% |
| 30–32°C             |          60% |
| 32–35°C             |          80% |
| Từ 35°C             |         100% |

AUTO dùng hysteresis `0.25°C` để tránh nhảy bậc liên tục; trong MANUAL, mức PWM khác 0 nhưng `< 40%` được nâng lên `40%` để tránh kẹt motor.

---

## 7. Local IoT Gateway (T08 / T10) & CoreIOT (T11–T13)

### Chạy Gateway trên Windows

```powershell
cd gateway
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Chỉnh `gateway/.env` với `YOLOUNO_BASE_URL=http://<YOLOUNO_STA_IP>`, `ENABLE_GATEWAY_COREIOT=true`, `COREIOT_DEVICE_TOKEN=<TOKEN>`, rồi chạy:

```powershell
.\.venv\Scripts\python.exe gateway.py
```

Mở `http://127.0.0.1:8000` -> kiểm tra badge `YoloUNO: ONLINE` và `CoreIOT: CONNECTED`.

### CoreIOT (T11 / T12 / T13)
- **T11 (Dashboard & RPC):** Biểu đồ `temperature`, `humidity`, `pred_temperature_5m`, `pred_humidity_5m`, điều khiển RPC `setFan`, `setMode`, `setFanSpeed` qua Gateway.
- **T12 (RuleChain):** `SmartRoom_Temperature_RuleChain` kích hoạt Alarm `High Temperature` (`Warning`) khi `temperature > 30°C`, clear Alarm khi `temperature <= 29°C`, giữ nguyên trạng thái trong `(29°C, 30°C]`.
- **T13 (Notification Center):** Rule `SmartRoom_HighTemp_Notification` + template `SmartRoom_HighTemp_Template` gửi thông báo vào Inbox khi có Alarm.

---

## 8. Technology Elements

| Code    | Tính năng                          | Tóm tắt triển khai                                                                               |
| ------- | ---------------------------------- | ------------------------------------------------------------------------------------------------ |
| **T04** | TinyML suy luận trên thiết bị      | Mô hình MLP `(16, 8)` trong `include/model_t04.h` huấn luyện từ `train_t04.py --csv`; dự báo +5m |
| **T07** | On-device Web Server               | HTTP server nhúng trên YoloUNO (`/` Web UI, `/api/status`, `/api/mode`, `/api/fan*`)             |
| **T08** | Local IoT Gateway                  | Dịch vụ Python/FastAPI đọc `/api/status` LAN và chuyển tiếp MQTT telemetry/RPC tới CoreIOT       |
| **T10** | Gateway Monitoring UI              | Giao diện tại `http://127.0.0.1:8000` hiển thị telemetry, điều khiển PWM và lịch sử sự kiện      |
| **T11** | CoreIOT Dashboard & Remote Control | Biểu đồ telemetry trên CoreIOT và widget điều khiển quạt qua RPC (`setFan`, `setMode`, `setFanSpeed`) |
| **T12** | CoreIOT RuleChain                  | `SmartRoom_Temperature_RuleChain` cảnh báo theo ngưỡng hysteresis (`>30°C` bật, `<=29°C` tắt)    |
| **T13** | Alert Notifications                | Notification Rule và Inbox cảnh báo `High Temperature - Smart Room` trên CoreIOT                 |
| **T14** | OTA Firmware Update (2 tùy chọn)   | **Option A:** `esp32s3_ota` (`espota` :3232) · **Option B:** `esp32s3_coreiot_ota` (HTTP API)    |

---

## 9. Quy trình cập nhật Firmware OTA (T14)

### 9.1. Option A — Local Wi-Fi OTA (`espota`)

1. Đảm bảo `include/secrets.h` đã cấu hình `SECRET_WIFI_SSID`, `SECRET_WIFI_PASSWORD` và `SECRET_OTA_PASSWORD` (tối thiểu 8 ký tự).
2. Nạp firmware hỗ trợ OTA lần đầu qua USB:
   ```powershell
   pio run -e esp32s3 -t upload
   pio device monitor -b 115200
   ```
   Đợi Serial hiển thị `[OTA] Ready at <YOLOUNO_STA_IP>:3232, hostname=smartroom-yolouno`.
3. Tạo `platformio_override.ini` từ `platformio_override.ini.example` (lưu UTF-8 không BOM), cập nhật `upload_port = <YOLOUNO_STA_IP>`, `--auth=<SECRET_OTA_PASSWORD>` và (tùy chọn) nâng `firmware_version`:
   ```ini
   [common]
   firmware_version = T14-OTA-PWM-v5

   [env:esp32s3_ota]
   upload_port = 192.168.1.100
   upload_flags =
       --port=3232
       --auth=YOUR_LOCAL_OTA_PASSWORD
   ```
4. Nạp qua Wi-Fi khi PC và YoloUNO cùng LAN:
   ```powershell
   pio run -e esp32s3_ota -t upload
   ```
5. Sau khi thiết bị khởi động lại, kiểm tra `http://<YOLOUNO_STA_IP>/api/status` trả về `firmware_version` mới và `"sensor_ok": true`.

---

### 9.2. Option B — CoreIOT Platform HTTP OTA (`esp32s3_coreiot_ota`)

1. **Nạp bản nền qua USB (`T14-OTA-PWM-v4`):**
   - Đảm bảo `include/secrets.h` đã điền `SECRET_MQTT_TOKEN` (CoreIOT Device Access Token).
   - Nạp bằng môi trường CoreIOT OTA:
     ```powershell
     pio run -e esp32s3_coreiot_ota -t upload
     pio device monitor -b 115200
     ```
   - Serial hiển thị `[CoreIOT OTA] Enabled (HTTP API: http://app.coreiot.io, poll=30s, fw=SmartRoom-YoloUNO/T14-OTA-PWM-v4)` và `[CoreIOT OTA] Telemetry (BOOT) HTTP 200`.
   - Windows Gateway (`gateway.py`) có thể chạy song song mà không xung đột client-ID/token MQTT.

2. **Build file `.bin` phiên bản mới (`T14-OTA-PWM-v5`):**
   - Nâng `firmware_version` trong `platformio_override.ini`:
     ```ini
     [common]
     firmware_version = T14-OTA-PWM-v5
     ```
   - Chỉ build (không flash USB):
     ```powershell
     pio run -e esp32s3_coreiot_ota
     ```
   - File binary nằm tại `.pio\build\esp32s3_coreiot_ota\firmware.bin`.

3. **Upload lên CoreIOT & gán cho thiết bị:**
   - Mở CoreIOT -> **OTA updates** -> **+** (**Add firmware package**):
     - **Title:** `SmartRoom-YoloUNO` (khớp `FIRMWARE_TITLE`)
     - **Version:** `T14-OTA-PWM-v5`
     - **Device profile:** chọn profile của thiết bị
     - **Checksum algorithm:** `SHA256` (hoặc `MD5` / `SHA512` / `CRC32`)
     - **File:** chọn `.pio\build\esp32s3_coreiot_ota\firmware.bin` -> **Add**.
   - Mở **Devices** -> chọn thiết bị YoloUNO -> gán gói `SmartRoom-YoloUNO (T14-OTA-PWM-v5)` -> **Save**.

4. **Xác nhận cập nhật:**
   - Trong vòng ~30 giây, YoloUNO nhận shared attributes mới, tự tắt quạt an toàn, tải và kiểm tra checksum firmware, gửi trạng thái `DOWNLOADING -> DOWNLOADED -> VERIFIED -> UPDATING` qua HTTP telemetry, reboot và xác nhận `UPDATED`.
   - Kiểm tra `http://<YOLOUNO_STA_IP>/api/status` trả về `"firmware_version": "T14-OTA-PWM-v5"`, `"ota_state": "UPDATED"` và `"sensor_ok": true`.

---

## 10. Xử lý lỗi thường gặp

| Hiện tượng                                | Cách kiểm tra                                                                                                         |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| Serial báo `[WiFi] STA disabled...`       | Chưa tạo `include/secrets.h` hoặc còn để giá trị `CHANGE_ME_*`                                                        |
| `[CoreIOT OTA] Disabled: set SECRET_...`  | Chưa điền `SECRET_MQTT_TOKEN` thật trong `include/secrets.h`                                                          |
| PlatformIO báo lỗi `No section headers`   | File `platformio_override.ini` bị lưu kèm UTF-8 BOM; hãy lưu lại dạng UTF-8 không BOM                                 |
| Gateway báo `YoloUNO unavailable`         | Kiểm tra IP STA mới trong Serial, sửa `YOLOUNO_BASE_URL` ở `gateway/.env` rồi restart Gateway                         |
| CoreIOT hiển thị `TEST MODE`              | Kiểm tra `gateway/.env` có `ENABLE_GATEWAY_COREIOT=true` và token hợp lệ; restart Gateway                             |
| OTA `No response from device` sau auth OK | Kiểm tra PC/YoloUNO cùng LAN, firewall Windows cho Python/espota, `upload_port` đúng IP; nạp USB để khôi phục nếu cần |
| API trả `pred_*: null`                    | Đợi ~6 phút thu thập dữ liệu sau khi khởi động/reboot                                                                 |
| Quạt không chạy ở PWM nhỏ                 | Thử 40% trở lên; kiểm tra dây D4–D3, nguồn và chế độ MANUAL                                                           |
