/**
 * ESP32 WiFi → UART bridge for arduCar (9600 baud, 5-char commands + newline).
 *
 * Pi POSTs JSON {"steps":[{"command":"GOFWD","delay_ms":2000},...]} to /execute
 *
 * IMPORTANT: request->send() must run in the AsyncWebServer / async_tcp context.
 * Do not call send() from another FreeRTOS task — that causes HTTP 501
 * "Handler did not handle the request".
 *
 * Long waits use delayWithYield() to reduce watchdog risk while blocking the
 * async handler (acceptable for a single-client robot bridge).
 */

#include <ArduinoJson.h>
#include <AsyncTCP.h>
#include <ESPAsyncWebServer.h>
#include <WiFi.h>
#include <esp_task_wdt.h>

#include "wifi_secrets.h"

#ifndef WIFI_SSID
#error "Create wifi_secrets.h from wifi_secrets.h.example"
#endif

static const int PIN_RX2 = 16;
static const int PIN_TX2 = 17;
static const uint32_t ARDUINO_BAUD = 9600;
static const uint32_t MAX_DELAY_MS = 300000;
/** Parsed on heap — do not put DynamicJsonDocument(JSON_CAPACITY) on async_tcp stack (tiny stack). */
static const size_t JSON_CAPACITY = 8192;

AsyncWebServer server(80);

static SemaphoreHandle_t s_executeMutex;

static void delayWithYield(uint32_t ms) {
  /* Short slices + WDT reset: async_tcp must not block > TWDT timeout (~5s default). */
  const uint32_t chunk = 80;
  while (ms > chunk) {
    delay(chunk);
    ms -= chunk;
    esp_task_wdt_reset();
    yield();
  }
  if (ms > 0) {
    delay(ms);
    esp_task_wdt_reset();
  }
}

static bool validCommand5(const char *s) {
  if (!s || strlen(s) != 5) return false;
  for (int i = 0; i < 5; i++) {
    char c = s[i];
    if ((c < 'A' || c > 'Z') && (c < '0' || c > '9')) return false;
  }
  return true;
}

static void upper5(char *s) {
  for (int i = 0; i < 5 && s[i]; i++) {
    if (s[i] >= 'a' && s[i] <= 'z') s[i] = (char)(s[i] - 'a' + 'A');
  }
}

static String runStepsJson(const String &jsonBody) {
  auto *doc = new DynamicJsonDocument(JSON_CAPACITY);
  if (!doc) {
    return String("{\"ok\":false,\"error\":\"oom\"}");
  }
  DeserializationError err = deserializeJson(*doc, jsonBody);
  if (err) {
    delete doc;
    return String("{\"ok\":false,\"error\":\"invalid json\"}");
  }

  JsonArray steps = (*doc)["steps"].as<JsonArray>();
  if (steps.isNull()) {
    delete doc;
    return String("{\"ok\":false,\"error\":\"missing steps\"}");
  }

  auto *out = new DynamicJsonDocument(4096);
  if (!out) {
    delete doc;
    return String("{\"ok\":false,\"error\":\"oom\"}");
  }
  (*out)["ok"] = true;
  JsonArray log = out->createNestedArray("log");

  for (size_t i = 0; i < steps.size(); i++) {
    JsonObject st = steps[i];
    const char *cmdRaw = st["command"] | "";
    char cmd[8] = {0};
    strncpy(cmd, cmdRaw, 5);
    cmd[5] = 0;
    upper5(cmd);

    if (!validCommand5(cmd)) {
      log.add(String("step ") + i + ": skip invalid " + cmdRaw);
      continue;
    }

    long delayMs = st["delay_ms"] | 0L;
    if (delayMs < 0) delayMs = 0;
    if (delayMs > (long)MAX_DELAY_MS) delayMs = (long)MAX_DELAY_MS;

    Serial2.print(cmd);
    Serial2.print('\n');
    Serial2.flush();

    log.add(String("step ") + i + ": sent " + cmd + ", wait " + delayMs + " ms");
    if (delayMs > 0) {
      delayWithYield((uint32_t)delayMs);
    }
  }

  String response;
  serializeJson(*out, response);
  delete out;
  delete doc;
  return response;
}

void setup() {
  Serial.begin(115200);
  delay(200);

  s_executeMutex = xSemaphoreCreateMutex();
  if (!s_executeMutex) {
    Serial.println("FATAL: mutex");
    while (true) delay(1000);
  }

  Serial2.begin(ARDUINO_BAUD, SERIAL_8N1, PIN_RX2, PIN_TX2);

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("WiFi ");
  for (int i = 0; i < 60 && WiFi.status() != WL_CONNECTED; i++) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("IP: ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("WiFi failed — edit wifi_secrets.h");
  }

  server.on("/health", HTTP_GET, [](AsyncWebServerRequest *request) {
    request->send(200, "application/json",
                  "{\"ok\":true,\"role\":\"esp32-uart-bridge\",\"arduino_baud\":9600}");
  });

  server.on(
      "/execute", HTTP_POST,
      [](AsyncWebServerRequest *request) {},
      NULL,
      [](AsyncWebServerRequest *request, uint8_t *data, size_t len, size_t index,
         size_t total) {
        static String body;

        if (index == 0) {
          if (xSemaphoreTake(s_executeMutex, pdMS_TO_TICKS(120000)) != pdTRUE) {
            request->send(503, "application/json",
                          "{\"ok\":false,\"error\":\"server busy\"}");
            return;
          }
          body = "";
          if (total == 0 || total > JSON_CAPACITY) {
            xSemaphoreGive(s_executeMutex);
            request->send(400, "application/json",
                          "{\"ok\":false,\"error\":\"bad body size\"}");
            return;
          }
          body.reserve(total);
        }

        for (size_t i = 0; i < len; i++) {
          body += (char)data[i];
        }

        if (index + len < total) {
          return;
        }

        String response = runStepsJson(body);
        bool ok = response.indexOf("\"ok\":true") >= 0;
        request->send(ok ? 200 : 400, "application/json", response);
        xSemaphoreGive(s_executeMutex);
      });

  server.begin();
  Serial.println("HTTP :80  POST /execute  GET /health");
}

void loop() {}
