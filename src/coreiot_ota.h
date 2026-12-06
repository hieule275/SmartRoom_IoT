#pragma once

#include <Arduino.h>

namespace CoreIotOta {

struct Config {
  const char* baseUrl;
  const char* accessToken;
  const char* fwTitle;
  const char* fwVersion;
  uint32_t pollIntervalMs;
  void (*onBeforeUpdate)(const char* targetVersion);
  void (*onUpdateFailed)(const char* reason);
};

void begin(const Config& cfg);
void loop(bool wifiConnected, bool localOtaBusy);

bool isEnabled();
bool isBusy();
const char* state();
const char* error();
const char* targetVersion();

}  // namespace CoreIotOta
