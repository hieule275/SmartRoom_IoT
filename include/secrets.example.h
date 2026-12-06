#pragma once
// Copy this file to include/secrets.h and fill in your real local credentials.
// include/secrets.h is gitignored and MUST NEVER be committed to Git.

// Local Wi-Fi (STA) for LAN Gateway, OTA, and CoreIOT connectivity
#define SECRET_WIFI_SSID "CHANGE_ME_WIFI_SSID"
#define SECRET_WIFI_PASSWORD "CHANGE_ME_WIFI_PASSWORD"

// CoreIOT Device Access Token (used by Option B CoreIOT HTTP OTA or direct MQTT)
#define SECRET_MQTT_TOKEN "CHANGE_ME_MQTT_TOKEN"

// Local Wi-Fi OTA (Option A / ArduinoOTA) password (minimum 8 characters)
// Must match --auth in platformio_override.ini (or platformio.ini)
#define SECRET_OTA_PASSWORD "CHANGE_ME_OTA_PASSWORD"

// On-device fallback SoftAP credentials (T07 Local Web Server)
#define SECRET_AP_SSID "SmartRoom-YoloUNO"
#define SECRET_AP_PASSWORD "CHANGE_ME_AP_PASSWORD"

// Optional CoreIOT endpoint overrides
#define SECRET_COREIOT_HOST "app.coreiot.io"
#define SECRET_COREIOT_HTTP_URL "http://app.coreiot.io"
