#include "coreiot_ota.h"

#if defined(COREIOT_OTA_ENABLED) && (COREIOT_OTA_ENABLED == 1)

#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>
#include <esp_crc.h>
#include <string.h>

namespace CoreIotOta {
namespace {

constexpr uint32_t kHttpConnectTimeoutMs = 3500;
constexpr uint32_t kHttpReadTimeoutMs = 4500;
constexpr uint32_t kDownloadConnectTimeoutMs = 5000;
constexpr uint32_t kDownloadTimeoutMs = 15000;
constexpr uint32_t kFailureBackoffMs = 300000;
constexpr const char* kPrefsNamespace = "coreiot_ota";

Config g_cfg{};
bool g_enabled = false;
bool g_busy = false;
bool g_bootReported = false;
bool g_pendingConfirm = false;
uint32_t g_lastPollMs = 0;
uint32_t g_lastFailMs = 0;

String g_baseUrl;
String g_state = "IDLE";
String g_error;
String g_targetVersion;

String g_appliedTitle;
String g_appliedVersion;
String g_appliedChecksum;

String g_failedTitle;
String g_failedVersion;
String g_failedChecksum;

bool isValidSecret(const char* value) {
  return value && value[0] != '\0' &&
         strncmp(value, "CHANGE_ME_", 10) != 0 &&
         strncmp(value, "REPLACE_", 8) != 0;
}

String urlEncode(const String& value) {
  static constexpr char kHex[] = "0123456789ABCDEF";
  String out;
  out.reserve(value.length() * 3);
  for (size_t i = 0; i < value.length(); ++i) {
    unsigned char c = static_cast<unsigned char>(value[i]);
    if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
        (c >= '0' && c <= '9') || c == '-' || c == '_' || c == '.' || c == '~') {
      out += static_cast<char>(c);
    } else {
      out += '%';
      out += kHex[(c >> 4) & 0x0F];
      out += kHex[c & 0x0F];
    }
  }
  return out;
}

bool beginHttp(HTTPClient& http, WiFiClient& plainClient, WiFiClientSecure& tlsClient, const String& url) {
  if (url.startsWith("https://")) {
    tlsClient.setInsecure();
    return http.begin(tlsClient, url);
  }
  return http.begin(plainClient, url);
}

bool reportTelemetry(const char* fwState, const char* fwError = nullptr) {
  if (!g_enabled) return false;
  WiFiClient plainClient;
  WiFiClientSecure tlsClient;
  HTTPClient http;

  String url = g_baseUrl + "/api/v1/" + urlEncode(String(g_cfg.accessToken)) + "/telemetry";
  if (!beginHttp(http, plainClient, tlsClient, url)) {
    Serial.println("[CoreIOT OTA] Failed to initialize telemetry HTTP client");
    return false;
  }

  http.setConnectTimeout(kHttpConnectTimeoutMs);
  http.setTimeout(kHttpReadTimeoutMs);
  http.addHeader("Content-Type", "application/json");

  StaticJsonDocument<384> doc;
  doc["current_fw_title"] = g_cfg.fwTitle ? g_cfg.fwTitle : "";
  doc["current_fw_version"] = g_cfg.fwVersion ? g_cfg.fwVersion : "";
  if (fwState && fwState[0] != '\0') {
    doc["fw_state"] = fwState;
  }
  if (fwError && fwError[0] != '\0') {
    doc["fw_error"] = fwError;
  }

  String body;
  serializeJson(doc, body);
  int code = http.POST(body);
  http.end();

  bool ok = code >= 200 && code < 300;
  Serial.printf("[CoreIOT OTA] Telemetry (%s) HTTP %d\n", fwState ? fwState : "BOOT", code);
  return ok;
}

void saveAppliedRecord(bool pending, const String& title, const String& version, const String& checksum) {
  Preferences prefs;
  if (!prefs.begin(kPrefsNamespace, false)) return;
  prefs.putBool("pending", pending);
  prefs.putString("title", title);
  prefs.putString("version", version);
  prefs.putString("checksum", checksum);
  prefs.end();
}

void clearPendingFlag() {
  Preferences prefs;
  if (!prefs.begin(kPrefsNamespace, false)) return;
  prefs.putBool("pending", false);
  prefs.end();
}

void failUpdate(const String& reason, const String& title, const String& version, const String& checksum) {
  if (Update.isRunning()) {
    Update.abort();
  }
  g_busy = false;
  g_state = "FAILED";
  g_error = reason;
  g_failedTitle = title;
  g_failedVersion = version;
  g_failedChecksum = checksum;
  g_lastFailMs = millis();

  Serial.printf("[CoreIOT OTA] FAILED: %s\n", reason.c_str());
  reportTelemetry("FAILED", reason.c_str());
  if (g_cfg.onUpdateFailed) {
    g_cfg.onUpdateFailed(reason.c_str());
  }
}

void performUpdate(const String& fwTitle, const String& fwVersion, uint32_t fwSize,
                   const String& fwChecksum, const String& fwAlgoRaw) {
  g_busy = true;
  g_error = "";
  g_targetVersion = fwVersion;
  g_state = "DOWNLOADING";

  Serial.printf("[CoreIOT OTA] Update detected: title=%s, version=%s, size=%lu\n",
                fwTitle.c_str(), fwVersion.c_str(), static_cast<unsigned long>(fwSize));

  if (g_cfg.onBeforeUpdate) {
    g_cfg.onBeforeUpdate(fwVersion.c_str());
  }
  reportTelemetry("DOWNLOADING");

  WiFiClient plainClient;
  WiFiClientSecure tlsClient;
  HTTPClient http;
  String fwUrl = g_baseUrl + "/api/v1/" + urlEncode(String(g_cfg.accessToken)) +
                 "/firmware?title=" + urlEncode(fwTitle) +
                 "&version=" + urlEncode(fwVersion);

  if (!beginHttp(http, plainClient, tlsClient, fwUrl)) {
    failUpdate("HTTP client init failed", fwTitle, fwVersion, fwChecksum);
    return;
  }

  http.setConnectTimeout(kDownloadConnectTimeoutMs);
  http.setTimeout(kDownloadTimeoutMs);
  http.setFollowRedirects(HTTPC_STRICT_FOLLOW_REDIRECTS);

  int httpCode = http.GET();
  if (httpCode != HTTP_CODE_OK) {
    http.end();
    failUpdate("Firmware download HTTP " + String(httpCode), fwTitle, fwVersion, fwChecksum);
    return;
  }

  int contentLength = http.getSize();
  if (fwSize > 0 && contentLength > 0 && static_cast<uint32_t>(contentLength) != fwSize) {
    http.end();
    failUpdate("Firmware size mismatch between attribute and HTTP header", fwTitle, fwVersion, fwChecksum);
    return;
  }

  size_t expectedSize = fwSize > 0 ? static_cast<size_t>(fwSize)
                                   : (contentLength > 0 ? static_cast<size_t>(contentLength)
                                                        : UPDATE_SIZE_UNKNOWN);

  if (!Update.begin(expectedSize, U_FLASH)) {
    String err = String("Update.begin failed: ") + Update.errorString();
    http.end();
    failUpdate(err, fwTitle, fwVersion, fwChecksum);
    return;
  }

  String algo = fwAlgoRaw;
  algo.trim();
  algo.toUpperCase();
  String checksum = fwChecksum;
  checksum.trim();
  checksum.toLowerCase();

  bool useCrc32 = false;
  uint32_t crc32 = 0;

  if (!checksum.isEmpty()) {
    if (algo == "SHA256") {
      if (!Update.setSHA256(checksum.c_str())) {
        http.end();
        failUpdate("Invalid SHA256 checksum", fwTitle, fwVersion, fwChecksum);
        return;
      }
    } else if (algo == "MD5") {
      if (!Update.setMD5(checksum.c_str())) {
        http.end();
        failUpdate("Invalid MD5 checksum", fwTitle, fwVersion, fwChecksum);
        return;
      }
    } else if (algo == "SHA512") {
      if (!Update.setSHA512(checksum.c_str())) {
        http.end();
        failUpdate("Invalid SHA512 checksum", fwTitle, fwVersion, fwChecksum);
        return;
      }
    } else if (algo == "CRC32") {
      useCrc32 = true;
    } else {
      http.end();
      failUpdate("Unsupported checksum algorithm: " + algo, fwTitle, fwVersion, fwChecksum);
      return;
    }
  }

  WiFiClient* stream = http.getStreamPtr();
  if (!stream) {
    http.end();
    failUpdate("Missing firmware HTTP stream", fwTitle, fwVersion, fwChecksum);
    return;
  }

  uint8_t buf[1024];
  size_t written = 0;
  int lastPct = -10;
  uint32_t lastProgressMs = millis();

  while (http.connected() && (expectedSize == UPDATE_SIZE_UNKNOWN || written < expectedSize)) {
    size_t avail = stream->available();
    if (avail == 0) {
      if (millis() - lastProgressMs > kDownloadTimeoutMs) {
        http.end();
        failUpdate("Firmware download timed out", fwTitle, fwVersion, fwChecksum);
        return;
      }
      delay(2);
      continue;
    }

    size_t toRead = avail < sizeof(buf) ? avail : sizeof(buf);
    int readBytes = stream->readBytes(buf, toRead);
    if (readBytes <= 0) {
      delay(2);
      continue;
    }

    lastProgressMs = millis();
    if (useCrc32) {
      crc32 = esp_crc32_le(crc32, buf, static_cast<uint32_t>(readBytes));
    }

    size_t wrote = Update.write(buf, static_cast<size_t>(readBytes));
    if (wrote != static_cast<size_t>(readBytes)) {
      String err = String("Update.write failed: ") + Update.errorString();
      http.end();
      failUpdate(err, fwTitle, fwVersion, fwChecksum);
      return;
    }
    written += wrote;

    if (expectedSize != UPDATE_SIZE_UNKNOWN && expectedSize > 0) {
      int pct = static_cast<int>((static_cast<uint64_t>(written) * 100ULL) / expectedSize);
      if (pct >= lastPct + 10 || pct == 100) {
        Serial.printf("[CoreIOT OTA] Download %d%% (%u/%u bytes)\n",
                      pct, static_cast<unsigned>(written), static_cast<unsigned>(expectedSize));
        lastPct = pct;
      }
    }
    yield();
  }

  http.end();

  if (written == 0 || (expectedSize != UPDATE_SIZE_UNKNOWN && written != expectedSize)) {
    failUpdate("Incomplete firmware download", fwTitle, fwVersion, fwChecksum);
    return;
  }

  g_state = "DOWNLOADED";
  reportTelemetry("DOWNLOADED");

  if (useCrc32) {
    char crcHex[9];
    snprintf(crcHex, sizeof(crcHex), "%08lx", static_cast<unsigned long>(crc32));
    if (checksum != crcHex) {
      failUpdate(String("CRC32 mismatch: got ") + crcHex, fwTitle, fwVersion, fwChecksum);
      return;
    }
  }

  if (!Update.end(true)) {
    String err = String("Firmware verification/finalization failed: ") + Update.errorString();
    failUpdate(err, fwTitle, fwVersion, fwChecksum);
    return;
  }

  g_state = "VERIFIED";
  reportTelemetry("VERIFIED");

  saveAppliedRecord(true, fwTitle, fwVersion, fwChecksum);

  g_state = "UPDATING";
  reportTelemetry("UPDATING");
  Serial.println("[CoreIOT OTA] Verified and staged; rebooting into new firmware...");
  Serial.flush();
  delay(500);
  ESP.restart();
}

void pollSharedAttributes() {
  WiFiClient plainClient;
  WiFiClientSecure tlsClient;
  HTTPClient http;

  String url = g_baseUrl + "/api/v1/" + urlEncode(String(g_cfg.accessToken)) +
               "/attributes?sharedKeys=fw_title,fw_version,fw_size,fw_checksum,fw_checksum_algorithm,fw_tag";
  if (!beginHttp(http, plainClient, tlsClient, url)) {
    return;
  }

  http.setConnectTimeout(kHttpConnectTimeoutMs);
  http.setTimeout(kHttpReadTimeoutMs);

  int code = http.GET();
  if (code != HTTP_CODE_OK) {
    http.end();
    Serial.printf("[CoreIOT OTA] Attribute poll HTTP %d\n", code);
    return;
  }

  String payload = http.getString();
  http.end();

  StaticJsonDocument<768> doc;
  DeserializationError err = deserializeJson(doc, payload);
  if (err) {
    Serial.printf("[CoreIOT OTA] Attribute JSON parse error: %s\n", err.c_str());
    return;
  }

  JsonObject shared = doc["shared"];
  if (shared.isNull()) return;

  String fwTitle = shared["fw_title"] | "";
  String fwVersion = shared["fw_version"] | "";
  uint32_t fwSize = shared["fw_size"] | 0U;
  String fwChecksum = shared["fw_checksum"] | "";
  String fwAlgo = shared["fw_checksum_algorithm"] | "";

  fwTitle.trim();
  fwVersion.trim();
  fwChecksum.trim();

  if (fwTitle.isEmpty() || fwVersion.isEmpty()) return;

  if (g_cfg.fwTitle && g_cfg.fwVersion &&
      fwTitle == g_cfg.fwTitle && fwVersion == g_cfg.fwVersion) {
    return;
  }

  if (fwTitle == g_appliedTitle && fwVersion == g_appliedVersion &&
      (fwChecksum.isEmpty() || fwChecksum == g_appliedChecksum)) {
    return;
  }

  if (g_lastFailMs != 0 &&
      fwTitle == g_failedTitle && fwVersion == g_failedVersion && fwChecksum == g_failedChecksum &&
      (millis() - g_lastFailMs) < kFailureBackoffMs) {
    return;
  }

  performUpdate(fwTitle, fwVersion, fwSize, fwChecksum, fwAlgo);
}

}  // namespace

void begin(const Config& cfg) {
  g_cfg = cfg;
  g_baseUrl = cfg.baseUrl ? String(cfg.baseUrl) : String("http://app.coreiot.io");
  while (g_baseUrl.endsWith("/")) {
    g_baseUrl.remove(g_baseUrl.length() - 1);
  }
  if (g_cfg.pollIntervalMs < 5000) {
    g_cfg.pollIntervalMs = 30000;
  }

  if (!isValidSecret(cfg.accessToken)) {
    g_enabled = false;
    g_state = "DISABLED_NO_TOKEN";
    Serial.println("[CoreIOT OTA] Disabled: set SECRET_MQTT_TOKEN in include/secrets.h");
    return;
  }

  Preferences prefs;
  if (prefs.begin(kPrefsNamespace, true)) {
    g_pendingConfirm = prefs.getBool("pending", false);
    g_appliedTitle = prefs.getString("title", "");
    g_appliedVersion = prefs.getString("version", "");
    g_appliedChecksum = prefs.getString("checksum", "");
    prefs.end();
  }

  g_enabled = true;
  g_bootReported = false;
  g_state = g_pendingConfirm ? "UPDATED" : "IDLE";
  g_error = "";
  g_targetVersion = "";
  g_lastPollMs = 0;

  Serial.printf("[CoreIOT OTA] Enabled (HTTP API: %s, poll=%lus, fw=%s/%s)\n",
                g_baseUrl.c_str(),
                static_cast<unsigned long>(g_cfg.pollIntervalMs / 1000),
                g_cfg.fwTitle ? g_cfg.fwTitle : "",
                g_cfg.fwVersion ? g_cfg.fwVersion : "");
}

void loop(bool wifiConnected, bool localOtaBusy) {
  if (!g_enabled || !wifiConnected || localOtaBusy || g_busy) return;

  uint32_t now = millis();
  if (!g_bootReported) {
    g_bootReported = true;
    if (g_pendingConfirm) {
      clearPendingFlag();
      g_pendingConfirm = false;
      g_state = "UPDATED";
      reportTelemetry("UPDATED");
      Serial.printf("[CoreIOT OTA] Post-reboot UPDATED confirmed (%s/%s)\n",
                    g_cfg.fwTitle ? g_cfg.fwTitle : "",
                    g_cfg.fwVersion ? g_cfg.fwVersion : "");
    } else {
      reportTelemetry(nullptr);
    }
    // Wait briefly after boot report before the first attribute poll.
    g_lastPollMs = now - g_cfg.pollIntervalMs + 5000;
    return;
  }

  if (now - g_lastPollMs >= g_cfg.pollIntervalMs) {
    g_lastPollMs = now;
    pollSharedAttributes();
  }
}

bool isEnabled() { return g_enabled; }
bool isBusy() { return g_busy; }
const char* state() { return g_state.c_str(); }
const char* error() { return g_error.c_str(); }
const char* targetVersion() { return g_targetVersion.c_str(); }

}  // namespace CoreIotOta

#else

namespace CoreIotOta {

void begin(const Config& cfg) { (void)cfg; }
void loop(bool wifiConnected, bool localOtaBusy) {
  (void)wifiConnected;
  (void)localOtaBusy;
}
bool isEnabled() { return false; }
bool isBusy() { return false; }
const char* state() { return "DISABLED"; }
const char* error() { return ""; }
const char* targetVersion() { return ""; }

}  // namespace CoreIotOta

#endif
