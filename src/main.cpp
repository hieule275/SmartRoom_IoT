#include <Arduino.h>
#include <Wire.h>
#include <DHT20.h>
#include <LiquidCrystal_I2C.h>
#include <WiFi.h>
#include <ArduinoOTA.h>
#include <WiFiClient.h>
#include <WebServer.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <math.h>
#include <string.h>
#include "model_t04.h"
#include "coreiot_ota.h"

#if __has_include("secrets.h")
#include "secrets.h"
#endif

#ifndef SECRET_AP_SSID
#define SECRET_AP_SSID "SmartRoom-YoloUNO"
#endif
#ifndef SECRET_AP_PASSWORD
#define SECRET_AP_PASSWORD "CHANGE_ME_AP_PASSWORD"
#endif
#ifndef SECRET_WIFI_SSID
#define SECRET_WIFI_SSID "CHANGE_ME_WIFI_SSID"
#endif
#ifndef SECRET_WIFI_PASSWORD
#define SECRET_WIFI_PASSWORD "CHANGE_ME_WIFI_PASSWORD"
#endif
#ifndef SECRET_MQTT_TOKEN
#define SECRET_MQTT_TOKEN "CHANGE_ME_MQTT_TOKEN"
#endif
#ifndef SECRET_OTA_PASSWORD
#define SECRET_OTA_PASSWORD "CHANGE_ME_OTA_PASSWORD"
#endif
#ifndef SECRET_COREIOT_HOST
#define SECRET_COREIOT_HOST "app.coreiot.io"
#endif
#ifndef SECRET_COREIOT_HTTP_URL
#define SECRET_COREIOT_HTTP_URL "http://app.coreiot.io"
#endif

#ifndef FIRMWARE_TITLE
#define FIRMWARE_TITLE "SmartRoom-YoloUNO"
#endif
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "T14-OTA-PWM-v4"
#endif
#ifndef COREIOT_OTA_ENABLED
#define COREIOT_OTA_ENABLED 0
#endif
#ifndef COREIOT_OTA_POLL_MS
#define COREIOT_OTA_POLL_MS 30000
#endif

// Hardware pinout for YoloUNO ESP32-S3 (I2C: DHT20 @ 0x38, LCD 16x2 @ 0x21; Fan PWM on GPIO 6).
constexpr uint8_t I2C_SDA = 11, I2C_SCL = 12, FAN_PIN = 6, LCD_ADDRESS = 0x21;
// PWM validated on the OhStem mini-fan module at GPIO 6.
constexpr uint32_t FAN_PWM_HZ = 1000;
constexpr uint8_t FAN_PWM_BITS = 8;
constexpr uint8_t FAN_MIN_RUNNING_PERCENT = 40;
constexpr float FAN_TEMP_HYSTERESIS = 0.25f;
constexpr uint32_t SENSOR_INTERVAL_MS = 2500;
constexpr uint32_t TELEMETRY_INTERVAL_MS = 5000;
constexpr uint32_t WIFI_RETRY_MS = 10000, MQTT_RETRY_MS = 5000;
constexpr uint32_t ML_MINUTE_MS = 60000;

const char* AP_SSID = SECRET_AP_SSID;
const char* AP_PASSWORD = SECRET_AP_PASSWORD;
// Configure real credentials in include/secrets.h (copied from include/secrets.example.h).
const char* WIFI_SSID = SECRET_WIFI_SSID;
const char* WIFI_PASSWORD = SECRET_WIFI_PASSWORD;
const char* MQTT_TOKEN = SECRET_MQTT_TOKEN;
// Must match --auth in platformio_override.ini (or platformio.ini).
const char* OTA_PASSWORD = SECRET_OTA_PASSWORD;
const char* OTA_HOSTNAME = "smartroom-yolouno";
constexpr uint16_t OTA_PORT = 3232;
const char* MQTT_HOST = SECRET_COREIOT_HOST;
// T08: Windows Gateway handles CoreIOT MQTT telemetry/RPC so only one MQTT client uses the device token.
// The firmware provides on-device TinyML, Web Server, ArduinoOTA, and optional CoreIOT HTTP OTA.
constexpr bool DIRECT_COREIOT_ENABLED = false;
constexpr uint16_t MQTT_PORT = 1883;
const char* TELEMETRY_TOPIC = "v1/devices/me/telemetry";
const char* RPC_REQUEST_TOPIC = "v1/devices/me/rpc/request/+";
const char* RPC_REQUEST_PREFIX = "v1/devices/me/rpc/request/";
const char* RPC_RESPONSE_PREFIX = "v1/devices/me/rpc/response/";

DHT20 dht20;
LiquidCrystal_I2C lcd(LCD_ADDRESS, 16, 2);
WebServer server(80);
WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

float temperature = NAN, humidity = NAN;
bool sensorOK = false, fanOn = false, autoMode = true;
uint8_t fanSpeed = 0;
uint8_t manualFanSpeed = 60; // Remember the user's preferred manual speed.
uint8_t autoFanStep = 0;
bool otaStarted = false;
bool localOtaInProgress = false;
bool otaPasswordWarningPrinted = false;
bool wifiWarningPrinted = false;
bool mqttTokenWarningPrinted = false;
uint32_t lastReadMs = 0, lastTelemetryMs = 0;

bool isPlaceholderSecret(const char* value) {
  return !value || value[0] == '\0' ||
         strncmp(value, "CHANGE_ME_", 10) == 0 ||
         strncmp(value, "REPLACE_", 8) == 0;
}
uint32_t lastWiFiRetryMs = 0, lastMQTTRetryMs = 0;
char previousLCD[2][17] = {{0},{0}};

// TinyML: average sensor measurements in each 60-second bucket. Six buckets
// give the exact 12 feature order used during training: [T,H] oldest->newest.
float mlSamples[12] = {0};
uint8_t mlCount = 0;
float mlTempSum = 0, mlHumSum = 0;
uint16_t mlValidReads = 0;
uint32_t mlBucketStartMs = 0;
float predTemperature = NAN, predHumidity = NAN;
bool predictionOK = false;
uint32_t lastInferenceUs = 0;
uint32_t minInferenceUs = 0;
uint32_t maxInferenceUs = 0;
uint64_t totalInferenceUs = 0;
uint32_t inferenceCount = 0;
constexpr size_t TINYML_MODEL_BYTES =
    sizeof(TinyRoom::XMEAN) + sizeof(TinyRoom::XSCALE) +
    sizeof(TinyRoom::YMEAN) + sizeof(TinyRoom::YSCALE) +
    sizeof(TinyRoom::W0) + sizeof(TinyRoom::B0) +
    sizeof(TinyRoom::W1) + sizeof(TinyRoom::B1) +
    sizeof(TinyRoom::W2) + sizeof(TinyRoom::B2);
constexpr uint32_t TINYML_MAC_OPS = 12 * 16 + 16 * 8 + 8 * 2;

void updateLCD();
void sendTelemetry();

const char INDEX_HTML[] PROGMEM = R"HTML(
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Smart Room | YoloUNO TinyML</title>
<style>
*{box-sizing:border-box}body{font-family:system-ui,Arial,sans-serif;background:#f3f6fb;color:#172334;margin:0}
main{max-width:720px;margin:28px auto;padding:16px}h1,.sub{text-align:center}.sub,.label{color:#64748b}
.topbar{display:flex;justify-content:flex-end}.lang-btn{background:#e2e8f0;color:#1e293b;padding:5px 11px;font-size:12px;font-weight:700;border-radius:999px;margin:0}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.card{background:white;padding:20px;border-radius:14px;box-shadow:0 3px 12px #00000012;margin-bottom:14px}
.label{font-size:14px}.value{font-size:30px;font-weight:750;margin-top:7px}.center{text-align:center}
.state{font-size:26px;font-weight:700;margin:10px}.on{color:#15803d}.off{color:#64748b}
button{border:0;color:white;background:#2563eb;border-radius:9px;padding:12px 18px;margin:5px;cursor:pointer;font-size:15px}
.secondary{background:#475569}.turnon{background:#15803d}.turnoff{background:#dc2626}button:disabled{opacity:.4;cursor:not-allowed}
#message{font-size:13px;text-align:center;color:#64748b}@media(max-width:430px){.grid{grid-template-columns:1fr}}
</style></head><body><main>
<div class="topbar"><button id="langBtn" class="lang-btn" type="button" onclick="toggleLang()">VI</button></div>
<h1>Smart Room</h1><p class="sub">YoloUNO ESP32-S3 | DHT20 | LCD | Fan | TinyML</p>
<section class="grid"><div class="card"><div id="lTemp" class="label">Temperature</div><div id="temp" class="value">-- °C</div></div>
<div class="card"><div id="lHum" class="label">Humidity</div><div id="hum" class="value">-- %</div></div></section>
<section class="grid"><div class="card"><div id="lPt" class="label">AI forecast T +5 min</div><div id="pt" class="value">Waiting...</div></div>
<div class="card"><div id="lPh" class="label">AI forecast H +5 min</div><div id="ph" class="value">Waiting...</div></div></section>
<section class="card center"><div id="lFan" class="label">Fan</div><div id="fan" class="state off">OFF</div>
<p><span id="lMode">Mode</span>: <strong id="mode">AUTO</strong></p>
<button onclick="setMode('auto')">AUTO</button><button class="secondary" onclick="setMode('manual')">MANUAL</button><div>
<button id="btnOn" class="turnon" onclick="setFan('on')" disabled>Turn ON</button>
<button id="btnOff" class="turnoff" onclick="setFan('off')" disabled>Turn OFF</button></div>
<div style="margin:14px auto;max-width:400px"><label for="fanSpeed"><span id="lPwm">PWM speed</span>: <strong id="fanSpeedValue">0%</strong></label>
<input id="fanSpeed" type="range" min="0" max="100" step="10" value="0" style="width:100%" disabled
 oninput="document.getElementById('fanSpeedValue').textContent=this.value+'%'"
 onchange="setSpeed(this.value)"></div>
<p id="lAuto" class="label">AUTO: &lt;28°C 0%, 28–30°C 40%, 30–32°C 60%, 32–35°C 80%, ≥35°C 100%.</p></section>
<section class="card center"><span id="lSensor">Sensor</span>: <strong id="sensor">Checking...</strong> | Firmware: <strong id="fw">--</strong> | OTA: <strong id="ota">--</strong> | <span id="lMlTime">TinyML time</span>: <strong id="mlUs">--</strong></section><p id="message">Connecting...</p>
<script>
const T={
 en:{btn:'VI',temp:'Temperature',hum:'Humidity',pt:'AI forecast T +5 min',ph:'AI forecast H +5 min',fan:'Fan',mode:'Mode',on:'Turn ON',off:'Turn OFF',pwm:'PWM speed',auto:'AUTO: <28°C 0%, 28–30°C 40%, 30–32°C 60%, 32–35°C 80%, ≥35°C 100%.',sensor:'Sensor',mlTime:'TinyML time',ok:'Connected',err:'Read error',wait:'Waiting...',conn:'Connecting...',ready:'Connected to YoloUNO',send:'Sending command...',cfail:'Connection failed: ',kfail:'Command failed: '},
 vi:{btn:'EN',temp:'Nhiệt độ',hum:'Độ ẩm',pt:'Dự báo AI T +5 phút',ph:'Dự báo AI H +5 phút',fan:'Quạt',mode:'Chế độ',on:'Bật quạt',off:'Tắt quạt',pwm:'Tốc độ PWM',auto:'AUTO: <28°C 0%, 28–30°C 40%, 30–32°C 60%, 32–35°C 80%, ≥35°C 100%.',sensor:'Cảm biến',mlTime:'Thời gian TinyML',ok:'Đã kết nối',err:'Lỗi đọc',wait:'Đang chờ...',conn:'Đang kết nối...',ready:'Đã kết nối YoloUNO',send:'Đang gửi lệnh...',cfail:'Lỗi kết nối: ',kfail:'Lệnh thất bại: '}
};
let lang=(localStorage.getItem('smartroom_lang')==='vi')?'vi':'en',lastData=null,commandBusy=false,polling=false,revision=0;
function applyLang(){const t=T[lang];document.documentElement.lang=lang;
 document.getElementById('langBtn').textContent=t.btn;document.getElementById('lTemp').textContent=t.temp;document.getElementById('lHum').textContent=t.hum;
 document.getElementById('lPt').textContent=t.pt;document.getElementById('lPh').textContent=t.ph;document.getElementById('lFan').textContent=t.fan;
 document.getElementById('lMode').textContent=t.mode;document.getElementById('btnOn').textContent=t.on;document.getElementById('btnOff').textContent=t.off;
 document.getElementById('lPwm').textContent=t.pwm;document.getElementById('lAuto').textContent=t.auto;document.getElementById('lSensor').textContent=t.sensor;document.getElementById('lMlTime').textContent=t.mlTime;
 if(!lastData){document.getElementById('pt').textContent=t.wait;document.getElementById('ph').textContent=t.wait;document.getElementById('message').textContent=t.conn;}
 else renderStatus(lastData);}
function toggleLang(){lang=lang==='en'?'vi':'en';localStorage.setItem('smartroom_lang',lang);applyLang();}
function renderStatus(d){lastData=d;const t=T[lang];
document.getElementById('temp').textContent=d.temperature===null?'-- °C':d.temperature.toFixed(2)+' °C';
document.getElementById('hum').textContent=d.humidity===null?'-- %':d.humidity.toFixed(2)+' %';
document.getElementById('pt').textContent=d.pred_temperature_5m===null?t.wait:d.pred_temperature_5m.toFixed(2)+' °C';
document.getElementById('ph').textContent=d.pred_humidity_5m===null?t.wait:d.pred_humidity_5m.toFixed(2)+' %';
const f=document.getElementById('fan');f.textContent=d.fan?'ON':'OFF';f.className='state '+(d.fan?'on':'off');
const slider=document.getElementById('fanSpeed');slider.value=d.fan_speed;slider.disabled=d.mode!=='manual'||commandBusy;
document.getElementById('fanSpeedValue').textContent=d.fan_speed+'%';
document.getElementById('mode').textContent=d.mode.toUpperCase();document.getElementById('sensor').textContent=d.sensor_ok?t.ok:t.err;
document.getElementById('fw').textContent=d.firmware_version||'--';
document.getElementById('ota').textContent=d.ota_state||'--';
document.getElementById('mlUs').textContent=(d.tinyml_inference_us===null||d.tinyml_inference_us===undefined)?'--':d.tinyml_inference_us+' µs';
document.getElementById('btnOn').disabled=d.mode!=='manual'||commandBusy;
document.getElementById('btnOff').disabled=d.mode!=='manual'||commandBusy;
document.getElementById('message').textContent=t.ready;}
async function refresh(){if(commandBusy||polling)return;polling=true;const rev=revision;try{
const r=await fetch('/api/status',{cache:'no-store'});if(!r.ok)throw Error('HTTP '+r.status);
const d=await r.json();if(!commandBusy&&rev===revision)renderStatus(d);
}catch(e){if(!commandBusy)document.getElementById('message').textContent=T[lang].cfail+e.message;}finally{polling=false;}}
async function command(path){if(commandBusy)return;commandBusy=true;revision++;document.getElementById('message').textContent=T[lang].send;try{
const r=await fetch(path,{method:'POST',cache:'no-store'});if(!r.ok)throw Error(await r.text());const d=await r.json();commandBusy=false;renderStatus(d);
}catch(e){commandBusy=false;document.getElementById('message').textContent=T[lang].kfail+e.message;refresh();}}
function setMode(v){command('/api/mode?value='+v)}function setFan(v){command('/api/fan?state='+v)}
function setSpeed(v){command('/api/fan-speed?value='+encodeURIComponent(v))}
applyLang();refresh();setInterval(refresh,2000);
</script></main></body></html>
)HTML";

void setFanSpeed(uint8_t requested, bool rememberManual = false) {
  // This module reliably rotates from 40% PWM; avoid a stalled energized motor.
  uint8_t applied = requested == 0 ? 0 : max((int)FAN_MIN_RUNNING_PERCENT, (int)requested);
  if (rememberManual && applied > 0) manualFanSpeed = applied;
  if (fanSpeed == applied) return;
  fanSpeed = applied;
  fanOn = fanSpeed > 0;
  ledcWrite(FAN_PIN, (uint32_t)fanSpeed * 255 / 100);
  Serial.printf("Fan PWM: %u%% (%u/255)\n", fanSpeed, (unsigned)((uint32_t)fanSpeed * 255 / 100));
}

void setFan(bool on) {
  setFanSpeed(on ? manualFanSpeed : 0, false);
}

void applyAutoFan() {
  if (!autoMode) return;
  if (!sensorOK) { setFanSpeed(0); return; }
  const float boundaries[] = {28.0f, 30.0f, 32.0f, 35.0f};
  const uint8_t steps[] = {0, 40, 60, 80, 100};
  // Adjacent-step hysteresis avoids chattering near a threshold.
  while (autoFanStep < 4 && temperature >= boundaries[autoFanStep] + FAN_TEMP_HYSTERESIS) autoFanStep++;
  while (autoFanStep > 0 && temperature < boundaries[autoFanStep - 1] - FAN_TEMP_HYSTERESIS) autoFanStep--;
  setFanSpeed(steps[autoFanStep]);
}

void lcdLine(uint8_t row, const char* value) {
  if (row >= 2) return;
  char padded[17];
  snprintf(padded, sizeof(padded), "%-16.16s", value);
  if (strcmp(previousLCD[row], padded) == 0) return;
  lcd.setCursor(0, row);
  lcd.print(padded);
  strcpy(previousLCD[row], padded);
}

void updateLCD() {
  char a[32], b[32];
  if (sensorOK) snprintf(a, sizeof(a), "T:%.1fC H:%.0f%%", temperature, humidity);
  else snprintf(a, sizeof(a), "DHT20: READ ERR");
  snprintf(b, sizeof(b), "FAN:%3u%% %s", fanSpeed, autoMode?"AUTO":"MANUAL");
  lcdLine(0, a);
  lcdLine(1, b);
}

// Measure a single TinyML MLP forward pass in microseconds.
// Compiler memory barriers prevent reordering micros() across the inlined predict() call.
uint32_t runTinyMlInference(const float samples[12], float out[2]) {
  __asm__ __volatile__("" ::: "memory");
  const uint32_t startUs = micros();
  TinyRoom::predict(samples, out);
  __asm__ __volatile__("" ::: "memory");
  return micros() - startUs;
}

void recordInferenceTiming(uint32_t elapsedUs) {
  lastInferenceUs = elapsedUs;
  if (inferenceCount == 0) {
    minInferenceUs = elapsedUs;
    maxInferenceUs = elapsedUs;
  } else {
    if (elapsedUs < minInferenceUs) minInferenceUs = elapsedUs;
    if (elapsedUs > maxInferenceUs) maxInferenceUs = elapsedUs;
  }
  totalInferenceUs += elapsedUs;
  inferenceCount++;
}

float avgInferenceUs() {
  if (inferenceCount == 0) return 0.0f;
  return (float)totalInferenceUs / (float)inferenceCount;
}

// Runs every completed minute, independently of MQTT/Wi-Fi.
void finishMlMinute() {
  if (mlValidReads == 0) {
    // Missing a whole minute means time series is discontinuous.
    mlCount = 0;
    predictionOK = false;
    predTemperature = predHumidity = NAN;
    Serial.println("TinyML: missing minute, resetting history");
  } else {
    float minuteT = mlTempSum / mlValidReads;
    float minuteH = mlHumSum / mlValidReads;
    if (mlCount < 6) {
      mlSamples[mlCount*2] = minuteT;
      mlSamples[mlCount*2+1] = minuteH;
      mlCount++;
    } else {
      memmove(mlSamples, mlSamples+2, 10*sizeof(float));
      mlSamples[10] = minuteT;
      mlSamples[11] = minuteH;
    }
    if (mlCount == 6) {
      float forecast[2];
      const uint32_t inferUs = runTinyMlInference(mlSamples, forecast); // Real MLP inference on ESP32-S3.
      predictionOK = isfinite(forecast[0]) && isfinite(forecast[1]);
      if (predictionOK) {
        predTemperature = forecast[0];
        predHumidity = forecast[1];
        recordInferenceTiming(inferUs);
        Serial.printf("TinyML +5m: T=%.2f C | H=%.2f %% | Inference: %lu us (avg=%.1f us, min=%lu, max=%lu, n=%lu)\n",
                      predTemperature, predHumidity,
                      (unsigned long)lastInferenceUs, avgInferenceUs(),
                      (unsigned long)minInferenceUs, (unsigned long)maxInferenceUs,
                      (unsigned long)inferenceCount);
      } else {
        predTemperature = predHumidity = NAN;
        Serial.println("TinyML invalid prediction");
      }
    } else {
      Serial.printf("TinyML: collecting history (%u/6 minutes)\n",mlCount);
    }
  }
  mlTempSum = mlHumSum = 0;
  mlValidReads = 0;
}

void maintainMlSampling(uint32_t now) {
  if (now - mlBucketStartMs < ML_MINUTE_MS) return;
  // A stalled main loop must not generate fake observations for missing minutes.
  uint32_t elapsed = now - mlBucketStartMs;
  if (elapsed >= 2*ML_MINUTE_MS) {
    mlCount = 0;
    predictionOK = false;
    predTemperature = predHumidity = NAN;
    mlTempSum = mlHumSum = 0;
    mlValidReads = 0;
    mlBucketStartMs = now;
    Serial.println("TinyML: sampling stalled; resetting history");
    return;
  }
  finishMlMinute();
  mlBucketStartMs += ML_MINUTE_MS;
}

void readSensor() {
  int result = dht20.read();
  if (result == DHT20_OK) {
    float t = dht20.getTemperature(), h = dht20.getHumidity();
    sensorOK = isfinite(t) && isfinite(h) && h >= 0 && h <= 100;
    if (sensorOK) {
      temperature = t;
      humidity = h;
      mlTempSum += t;
      mlHumSum += h;
      mlValidReads++;
      Serial.printf("Temperature: %.2f C | Humidity: %.2f %%\n",temperature,humidity);
    }
  } else {
    sensorOK = false;
    Serial.printf("DHT20 read error: %d\n",result);
  }
  applyAutoFan();
  updateLCD();
  Serial.printf("Fan: %s | Mode: %s\n",fanOn?"ON":"OFF",autoMode?"AUTO":"MANUAL");
}

void sendTelemetry() {
  if (!mqtt.connected() || !sensorOK) return;
  StaticJsonDocument<512> doc;
  doc["temperature"] = temperature;
  doc["humidity"] = humidity;
  doc["fan"] = fanOn;
  doc["fan_speed"] = fanSpeed;
  doc["mode"] = autoMode ? "auto" : "manual";
  doc["firmware_version"] = FIRMWARE_VERSION;
  if (predictionOK) {
    doc["pred_temperature_5m"] = predTemperature;
    doc["pred_humidity_5m"] = predHumidity;
    doc["tinyml_inference_us"] = lastInferenceUs;
  }
  char payload[512];
  serializeJson(doc,payload,sizeof(payload));
  bool sent = mqtt.publish(TELEMETRY_TOPIC,payload);
  Serial.printf("Telemetry: %s | %s\n",sent?"SENT":"FAILED",payload);
}

void onMqttMessage(char* topic,byte* payload,unsigned int length) {
  String t(topic),prefix(RPC_REQUEST_PREFIX);
  if (!t.startsWith(prefix)) return;
  String requestId = t.substring(prefix.length());
  if (requestId.isEmpty()) return;
  StaticJsonDocument<256> doc;
  DeserializationError err = deserializeJson(doc,payload,length);
  String response;
  bool changed = false;
  if (err) response = "{\"success\":false,\"error\":\"Invalid JSON\"}";
  else {
    const char* method = doc["method"] | "";
    JsonVariant params = doc["params"];
    if (strcmp(method,"setFan") == 0) {
      if (!params.is<bool>()) response="{\"success\":false,\"error\":\"Boolean required\"}";
      else {
        autoMode = false;
        setFan(params.as<bool>());
        changed = true;
      }
    } else if (strcmp(method,"setFanSpeed") == 0) {
      if (!params.is<int>() || params.as<int>() < 0 || params.as<int>() > 100)
        response="{\"success\":false,\"error\":\"Integer 0..100 required\"}";
      else {
        autoMode = false;
        setFanSpeed(params.as<uint8_t>(), true);
        changed = true;
      }
    } else if (strcmp(method,"setMode") == 0) {
      if (!params.is<const char*>()) response="{\"success\":false,\"error\":\"String mode required\"}";
      else {
        const char* mode=params.as<const char*>();
        if (strcmp(mode,"auto") == 0) {autoMode=true;applyAutoFan();changed=true;}
        else if (strcmp(mode,"manual") == 0) {autoMode=false;changed=true;}
        else response="{\"success\":false,\"error\":\"Invalid mode\"}";
      }
    } else response="{\"success\":false,\"error\":\"Unknown method\"}";
  }
  if (changed) {
    updateLCD();
    response = String("{\"success\":true,\"fan\":")+(fanOn?"true":"false")+
               ",\"fan_speed\":"+String(fanSpeed)+
               ",\"mode\":\""+(autoMode?"auto":"manual")+"\"}";
  }
  String replyTopic=String(RPC_RESPONSE_PREFIX)+requestId;
  mqtt.publish(replyTopic.c_str(),response.c_str());
  Serial.printf("RPC %s -> %s\n",replyTopic.c_str(),response.c_str());
  if (changed) sendTelemetry();
}

void sendStatus() {
  StaticJsonDocument<1024> doc;
  if (sensorOK) { doc["temperature"]=temperature; doc["humidity"]=humidity; }
  else { doc["temperature"]=nullptr; doc["humidity"]=nullptr; }
  if (predictionOK) {
    doc["pred_temperature_5m"]=predTemperature;
    doc["pred_humidity_5m"]=predHumidity;
    doc["tinyml_inference_us"]=lastInferenceUs;
  } else {
    doc["pred_temperature_5m"]=nullptr;
    doc["pred_humidity_5m"]=nullptr;
    doc["tinyml_inference_us"]=nullptr;
  }
  if (inferenceCount > 0) {
    doc["tinyml_inference_avg_us"]=roundf(avgInferenceUs() * 10.0f) / 10.0f;
    doc["tinyml_inference_min_us"]=minInferenceUs;
    doc["tinyml_inference_max_us"]=maxInferenceUs;
  } else {
    doc["tinyml_inference_avg_us"]=nullptr;
    doc["tinyml_inference_min_us"]=nullptr;
    doc["tinyml_inference_max_us"]=nullptr;
  }
  doc["tinyml_inference_count"]=inferenceCount;
  doc["fan"]=fanOn;
  doc["fan_speed"]=fanSpeed;
  doc["mode"]=autoMode?"auto":"manual";
  doc["sensor_ok"]=sensorOK;
  doc["firmware_title"]=FIRMWARE_TITLE;
  doc["firmware_version"]=FIRMWARE_VERSION;
  doc["local_ota_ready"]=otaStarted;
  doc["coreiot_ota_enabled"]=CoreIotOta::isEnabled();
  doc["ota_state"]=CoreIotOta::isEnabled() ? CoreIotOta::state()
                                          : (otaStarted ? "LOCAL_READY" : "LOCAL_WAITING");
  if (CoreIotOta::targetVersion()[0] != '\0') doc["ota_target_version"]=CoreIotOta::targetVersion();
  else doc["ota_target_version"]=nullptr;
  if (CoreIotOta::error()[0] != '\0') doc["ota_error"]=CoreIotOta::error();
  else doc["ota_error"]=nullptr;
  String json;
  serializeJson(doc,json);
  server.sendHeader("Cache-Control","no-store");
  server.send(200,"application/json",json);
}

// On-demand TinyML microsecond latency benchmark without mutating room/controller state.
void handleTinyMlBenchmark() {
  uint16_t runs = 100;
  if (server.hasArg("runs")) {
    String raw = server.arg("runs");
    if (raw.isEmpty() || raw.length() > 4) {
      server.send(400, "text/plain", "Integer 1..1000 required");
      return;
    }
    for (size_t i = 0; i < raw.length(); i++) {
      if (raw[i] < '0' || raw[i] > '9') {
        server.send(400, "text/plain", "Integer 1..1000 required");
        return;
      }
    }
    int parsed = raw.toInt();
    if (parsed < 1 || parsed > 1000) {
      server.send(400, "text/plain", "Integer 1..1000 required");
      return;
    }
    runs = (uint16_t)parsed;
  }

  float benchInput[12];
  const bool liveWindow = (mlCount == 6);
  memcpy(benchInput, liveWindow ? mlSamples : TinyRoom::XMEAN, sizeof(benchInput));

  float forecast[2] = {0.0f, 0.0f};
  volatile float sink = 0.0f;
  uint32_t minUs = 0xFFFFFFFFu;
  uint32_t maxUs = 0;
  uint32_t sumUs = 0;

  // Warm up instruction/data caches before timing loop.
  runTinyMlInference(benchInput, forecast);
  sink += forecast[0] + forecast[1];

  for (uint16_t i = 0; i < runs; i++) {
    __asm__ __volatile__("" : "+m"(benchInput) :: "memory");
    const uint32_t dt = runTinyMlInference(benchInput, forecast);
    sink += forecast[0] + forecast[1];
    if (dt < minUs) minUs = dt;
    if (dt > maxUs) maxUs = dt;
    sumUs += dt;
  }
  (void)sink;

  const float avgUs = (float)sumUs / (float)runs;
  Serial.printf("[TinyML Benchmark] runs=%u | avg=%.2f us | min=%lu us | max=%lu us | total=%lu us\n",
                (unsigned)runs, avgUs, (unsigned long)minUs, (unsigned long)maxUs,
                (unsigned long)sumUs);

  StaticJsonDocument<512> doc;
  doc["runs"] = runs;
  doc["total_us"] = sumUs;
  doc["avg_us"] = roundf(avgUs * 100.0f) / 100.0f;
  doc["min_us"] = minUs;
  doc["max_us"] = maxUs;
  doc["model_bytes"] = (uint32_t)TINYML_MODEL_BYTES;
  doc["mac_ops"] = TINYML_MAC_OPS;
  doc["sample_source"] = liveWindow ? "live_6m_window" : "xmean_nominal";
  doc["pred_temperature_5m"] = roundf(forecast[0] * 100.0f) / 100.0f;
  doc["pred_humidity_5m"] = roundf(forecast[1] * 100.0f) / 100.0f;

  String json;
  serializeJson(doc, json);
  server.sendHeader("Cache-Control", "no-store");
  server.send(200, "application/json", json);
}

void handleMode() {
  String mode=server.arg("value");
  if (mode=="auto") autoMode=true;
  else if (mode=="manual") autoMode=false;
  else {server.send(400,"text/plain","Invalid mode");return;}
  applyAutoFan();
  updateLCD();
  sendStatus();
  sendTelemetry();
}

void handleFan() {
  if (autoMode) {server.send(409,"text/plain","Switch to MANUAL first");return;}
  String state=server.arg("state");
  if (state=="on") setFan(true);
  else if (state=="off") setFan(false);
  else {server.send(400,"text/plain","Invalid fan state");return;}
  updateLCD();
  sendStatus();
  sendTelemetry();
}

void handleFanSpeed() {
  if (autoMode) {server.send(409,"text/plain","Switch to MANUAL first");return;}
  String value = server.arg("value");
  if (value.isEmpty() || value.length() > 3) {server.send(400,"text/plain","Integer 0..100 required");return;}
  for (size_t i = 0; i < value.length(); i++) {
    if (value[i] < '0' || value[i] > '9') {server.send(400,"text/plain","Integer 0..100 required");return;}
  }
  int speed = value.toInt();
  if (speed > 100) {server.send(400,"text/plain","Integer 0..100 required");return;}
  setFanSpeed((uint8_t)speed, true);
  updateLCD();
  sendStatus();
  sendTelemetry();
}

void startWiFi() {
  WiFi.mode(WIFI_AP_STA);
  if (isPlaceholderSecret(AP_PASSWORD) || strlen(AP_PASSWORD) < 8) {
    Serial.println("[WiFi AP] Using open SoftAP (set >=8 char SECRET_AP_PASSWORD in include/secrets.h to secure)");
    if (WiFi.softAP(AP_SSID)) {
      Serial.printf("Local WiFi SSID: %s\n", AP_SSID);
      Serial.print("Web Server IP: ");
      Serial.println(WiFi.softAPIP());
    } else Serial.println("WiFi AP failed!");
  } else if (WiFi.softAP(AP_SSID, AP_PASSWORD)) {
    Serial.printf("Local WiFi SSID: %s\n", AP_SSID);
    Serial.print("Web Server IP: ");
    Serial.println(WiFi.softAPIP());
  } else Serial.println("WiFi AP failed!");

  if (isPlaceholderSecret(WIFI_SSID)) {
    if (!wifiWarningPrinted) {
      Serial.println("[WiFi] STA disabled: copy include/secrets.example.h to include/secrets.h and set SECRET_WIFI_SSID");
      wifiWarningPrinted = true;
    }
    return;
  }
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.println("Connecting to Internet WiFi...");
}

void maintainWiFi() {
  if (isPlaceholderSecret(WIFI_SSID)) return;
  if (WiFi.status()==WL_CONNECTED) return;
  uint32_t now=millis();
  if (now-lastWiFiRetryMs >= WIFI_RETRY_MS) {
    lastWiFiRetryMs=now;
    WiFi.reconnect();
  }
}

// ArduinoOTA listens only on the Internet/LAN (STA) connection.
// Do not activate with a placeholder or short password.
void maintainOTA() {
  if (CoreIotOta::isBusy()) return;
  if (WiFi.status() != WL_CONNECTED) return;
  if (!otaStarted) {
    if (isPlaceholderSecret(OTA_PASSWORD) || strlen(OTA_PASSWORD) < 8) {
      if (!otaPasswordWarningPrinted) {
        Serial.println("[OTA] Disabled: set a unique SECRET_OTA_PASSWORD (at least 8 characters) in include/secrets.h");
        otaPasswordWarningPrinted = true;
      }
      return;
    }
    ArduinoOTA.setHostname(OTA_HOSTNAME);
    ArduinoOTA.setPort(OTA_PORT);
    ArduinoOTA.setPassword(OTA_PASSWORD);
    ArduinoOTA.onStart([]() {
      localOtaInProgress = true;
      setFan(false); // Leave the fan in a safe known state during firmware upload.
      Serial.println("[OTA] Upload started; fan OFF");
    });
    ArduinoOTA.onEnd([]() {
      localOtaInProgress = false;
      Serial.println("\n[OTA] Upload complete; restarting");
    });
    ArduinoOTA.onProgress([](unsigned int progress, unsigned int total) {
      if (total == 0) return;
      static int previousPercent = -10;
      int percent = (int)((uint64_t)progress * 100 / total);
      if (percent >= previousPercent + 10 || percent == 100) {
        Serial.printf("[OTA] %d%%\n", percent);
        previousPercent = percent;
      }
    });
    ArduinoOTA.onError([](ota_error_t error) {
      localOtaInProgress = false;
      Serial.printf("[OTA] Error %u\n", (unsigned int)error);
    });
    ArduinoOTA.begin();
    otaStarted = true;
    Serial.printf("[OTA] Ready at %s:%u, hostname=%s\n",
                  WiFi.localIP().toString().c_str(), OTA_PORT, OTA_HOSTNAME);
  }
  ArduinoOTA.handle();
}

void maintainMQTT() {
  if (!DIRECT_COREIOT_ENABLED) return;
  if (isPlaceholderSecret(MQTT_TOKEN)) {
    if (!mqttTokenWarningPrinted) {
      Serial.println("[MQTT] Disabled: set SECRET_MQTT_TOKEN in include/secrets.h");
      mqttTokenWarningPrinted = true;
    }
    return;
  }
  if (WiFi.status()!=WL_CONNECTED) return;
  if (mqtt.connected()) { mqtt.loop(); return; }
  uint32_t now=millis();
  if (lastMQTTRetryMs!=0 && now-lastMQTTRetryMs<MQTT_RETRY_MS) return;
  lastMQTTRetryMs=now;
  String clientId="SmartRoom-"+WiFi.macAddress();
  clientId.replace(":","");
  if (mqtt.connect(clientId.c_str(),MQTT_TOKEN,"")) {
    Serial.println("MQTT connected!");
    Serial.printf("RPC subscription: %s\n",mqtt.subscribe(RPC_REQUEST_TOPIC)?"SUCCESS":"FAILED");
    sendTelemetry();
  } else Serial.printf("MQTT failed, state=%d\n",mqtt.state());
}

void setup() {
  Serial.begin(115200);
  delay(2000);
  Serial.printf("=== SMART ROOM: TinyML + CoreIOT + OTA | %s (%s) ===\n",
                FIRMWARE_VERSION, FIRMWARE_TITLE);
  if (!ledcAttach(FAN_PIN, FAN_PWM_HZ, FAN_PWM_BITS)) {
    Serial.println("ERROR: FAN PWM initialization failed");
  }
  ledcWrite(FAN_PIN, 0);
  setFan(false);
  Wire.begin(I2C_SDA,I2C_SCL);
  Wire.setClock(100000);
  lcd.init(); lcd.backlight();
  lcdLine(0,"SMART ROOM"); lcdLine(1,"Starting...");
  Serial.println(dht20.begin()?"DHT20 initialized":"DHT20 init failed");
  startWiFi();
  server.on("/",HTTP_GET,[](){server.send_P(200,"text/html",INDEX_HTML);});
  server.on("/api/status",HTTP_GET,sendStatus);
  server.on("/api/tinyml/benchmark",HTTP_GET,handleTinyMlBenchmark);
  server.on("/api/mode",HTTP_POST,handleMode);
  server.on("/api/fan",HTTP_POST,handleFan);
  server.on("/api/fan-speed",HTTP_POST,handleFanSpeed);
  server.onNotFound([](){server.send(404,"text/plain","Not found");});
  server.begin();
  mqtt.setServer(MQTT_HOST,MQTT_PORT);
  mqtt.setCallback(onMqttMessage);
  mqtt.setBufferSize(512);
  mqtt.setSocketTimeout(2);
  mqtt.setKeepAlive(30);
  mlBucketStartMs=millis();
  readSensor();
  lastReadMs=millis();
  lastTelemetryMs=millis();
  CoreIotOta::begin({
    SECRET_COREIOT_HTTP_URL,
    MQTT_TOKEN,
    FIRMWARE_TITLE,
    FIRMWARE_VERSION,
    COREIOT_OTA_POLL_MS,
    [](const char* targetVersion) {
      setFan(false);
      lcdLine(0, "CoreIOT OTA");
      lcdLine(1, targetVersion ? targetVersion : "Downloading...");
      Serial.printf("[CoreIOT OTA] Fan OFF for update -> %s\n",
                    targetVersion ? targetVersion : "");
    },
    [](const char* reason) {
      Serial.printf("[CoreIOT OTA] Resuming normal loop after failure: %s\n",
                    reason ? reason : "unknown");
      updateLCD();
    }
  });
  Serial.println("System ready. TinyML needs 6 full minutes of data.");
}

void loop() {
  server.handleClient();
  maintainOTA();
  CoreIotOta::loop(WiFi.status() == WL_CONNECTED, localOtaInProgress);
  uint32_t now=millis();
  maintainMlSampling(now); // Close the minute BEFORE the next sensor read.
  if (now-lastReadMs>=SENSOR_INTERVAL_MS) {
    lastReadMs=now;
    readSensor();
  }
  maintainWiFi();
  maintainMQTT();
  if (now-lastTelemetryMs>=TELEMETRY_INTERVAL_MS) {
    lastTelemetryMs=now;
    sendTelemetry();
  }
  delay(2);
}
