/**
 * ESP32: OV7670 parallel camera → WiFi WebSocket stream (QQVGA 160×120 RGB565).
 *
 * Hardware: OV7670 with XCLK fed by ESP32 (LEDC). SCCB on Wire @ 7-bit 0x21.
 * RGB565 is streamed raw for a browser canvas (no JPEG encoder).
 *
 * Libraries (Arduino Library Manager):
 *   - ESPAsyncWebServer
 *   - AsyncTCP
 *
 * Copy wifi_secrets.h.example → wifi_secrets.h and set WiFi credentials.
 */

#include <Arduino.h>
#include <AsyncTCP.h>
#include <ESPAsyncWebServer.h>
#include <WiFi.h>
#include <Wire.h>
#include <driver/ledc.h>
#include <string.h>

#include "wifi_secrets.h"

#ifndef WIFI_SSID
#error "Create wifi_secrets.h from wifi_secrets.h.example"
#endif

// ----- Physical wiring (change to match your board) -----
static const int PIN_SIOD = 21;
static const int PIN_SIOC = 22;
static const int PIN_XCLK = 15;

static const int PIN_PCLK = 34;
static const int PIN_HREF = 35;
static const int PIN_VSYNC = 36;

static const int PIN_D0 = 32;
static const int PIN_D1 = 33;
static const int PIN_D2 = 25;
static const int PIN_D3 = 26;
static const int PIN_D4 = 27;
static const int PIN_D5 = 14;
static const int PIN_D6 = 12;
static const int PIN_D7 = 13;

// ----- Timing / image -----
static const int FRAME_W = 160;
static const int FRAME_H = 120;
static const size_t FRAME_BYTES = (size_t)FRAME_W * (size_t)FRAME_H * 2;

static const uint32_t XCLK_HZ = 16000000;
static const int LEDC_CH = 0;
static const int LEDC_TIMER = 0;

static const uint8_t OV7670_SCCB_7BIT = 0x21;

AsyncWebServer server(80);
AsyncWebSocket ws("/stream");

// Double frame buffers: capture into one while the last completed buffer may still be queued for WS.
static uint8_t *fbCapture = nullptr;
static uint8_t *fbReady = nullptr;
static volatile bool fbHasFrame = false;
static portMUX_TYPE fbMux = portMUX_INITIALIZER_UNLOCKED;

// ----- SCCB (I2C) -----

static bool sccbWrite(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(OV7670_SCCB_7BIT);
  Wire.write(reg);
  Wire.write(val);
  return Wire.endTransmission() == 0;
}

static void frameControl(int hStart, int hStop, int vStart, int vStop) {
  sccbWrite(0x17, (uint8_t)(hStart >> 3));
  sccbWrite(0x18, (uint8_t)(hStop >> 3));
  sccbWrite(0x32, (uint8_t)(((hStop & 7) << 3) | (hStart & 7)));
  sccbWrite(0x19, (uint8_t)(vStart >> 2));
  sccbWrite(0x1a, (uint8_t)(vStop >> 2));
  /* REG_VREF 0x03: low bits of vertical window (Linux driver layout). */
  sccbWrite(0x03, (uint8_t)(((vStop & 3) << 2) | (vStart & 3)));
}

static void saturation(int s) {
  sccbWrite(0x4f, (uint8_t)(0x80 + 0x20 * s));
  sccbWrite(0x50, (uint8_t)(0x80 + 0x20 * s));
  sccbWrite(0x51, 0x00);
  sccbWrite(0x52, (uint8_t)(0x22 + (0x11 * s) / 2));
  sccbWrite(0x53, (uint8_t)(0x5e + (0x2f * s) / 2));
  sccbWrite(0x54, (uint8_t)(0x80 + 0x20 * s));
  sccbWrite(0x58, 0x9e);
}

/** QQVGA RGB565 (160×120): based on common ESP32 OV7670 sequences (e.g. bitluni). */
static void ov7670InitQQVGArgb565() {
  sccbWrite(0x12, 0x80);  // COM7 reset
  delay(10);

  sccbWrite(0x11, (uint8_t)0x80);  // CLKRC: external clock (CLK_EXT)
  sccbWrite(0x3b, (uint8_t)(0x08 | 0x02));  // COM11
  sccbWrite(0x3a, 0x04);                    // TSLB

  sccbWrite(0x12, 0x04);                           // COM7: RGB
  sccbWrite(0x40, (uint8_t)(0xc0 | 0x10));          // COM15: RGB565, full range

  frameControl(192, 48, 8, 488);

  sccbWrite(0x15, 0x02);   // COM10: VSYNC negative
  sccbWrite(0x0c, 0x04);   // COM3: DCW enable

  /* Orientation: set 0x1E to 0x00 if image is mirrored/flipped vs your lens. */
  sccbWrite(0x1e, 0x00);   // MVFP (was 0x2b in some demos)

  sccbWrite(0x3e, 0x1a);   // COM14: PCLK/scale for QQVGA
  sccbWrite(0x72, 0x22);   // SCALING_DCWCTR
  sccbWrite(0x73, 0xf2);  // SCALING_PCLK_DIV

  sccbWrite(0xb0, 0x84);
  saturation(0);
  sccbWrite(0x13, 0xe7);  // COM8-ish block in demos: AWB on
  sccbWrite(0x6f, 0x9f);
}

static void startXclk() {
  ledc_timer_config_t t;
  memset(&t, 0, sizeof(t));
  t.speed_mode = LEDC_LOW_SPEED_MODE;
  t.duty_resolution = LEDC_TIMER_1_BIT;
  t.timer_num = (ledc_timer_t)LEDC_TIMER;
  t.freq_hz = XCLK_HZ;
  t.clk_cfg = LEDC_AUTO_CLK;
  ledc_timer_config(&t);

  ledc_channel_config_t ch;
  memset(&ch, 0, sizeof(ch));
  ch.gpio_num = (gpio_num_t)PIN_XCLK;
  ch.speed_mode = LEDC_LOW_SPEED_MODE;
  ch.channel = (ledc_channel_t)LEDC_CH;
  ch.intr_type = LEDC_INTR_DISABLE;
  ch.timer_sel = (ledc_timer_t)LEDC_TIMER;
  ch.duty = 1;
  ch.hpoint = 0;
  ledc_channel_config(&ch);
}

static inline void waitPclkRising() {
  while (digitalRead(PIN_PCLK))
    ;
  while (!digitalRead(PIN_PCLK))
    ;
}

static inline uint8_t readDataBus() {
  return (uint8_t)((digitalRead(PIN_D0) << 0) | (digitalRead(PIN_D1) << 1) |
                   (digitalRead(PIN_D2) << 2) | (digitalRead(PIN_D3) << 3) |
                   (digitalRead(PIN_D4) << 4) | (digitalRead(PIN_D5) << 5) |
                   (digitalRead(PIN_D6) << 6) | (digitalRead(PIN_D7) << 7));
}

/**
 * Blocking capture: one full frame into `buf` (LINEAR layout, row-major,
 * RGB565 little-endian per pixel: lo byte first, matching common TFT/Web decode).
 */
static void captureFrameRgb565(uint8_t *buf) {
  /* Same VSYNC arm as many FIFO sketches: wait high, then low (frame start). */
  while (!digitalRead(PIN_VSYNC)) {
  }
  while (digitalRead(PIN_VSYNC)) {
  }

  size_t i = 0;
  for (int y = 0; y < FRAME_H; y++) {
    while (!digitalRead(PIN_HREF)) {
    }
    for (int x = 0; x < FRAME_W; x++) {
      waitPclkRising();
      uint8_t b0 = readDataBus();
      waitPclkRising();
      uint8_t b1 = readDataBus();
      buf[i++] = b0;
      buf[i++] = b1;
    }
    while (digitalRead(PIN_HREF)) {
    }
  }
}

static void attachBusPins() {
  pinMode(PIN_VSYNC, INPUT);
  pinMode(PIN_HREF, INPUT);
  pinMode(PIN_PCLK, INPUT);
  pinMode(PIN_D0, INPUT);
  pinMode(PIN_D1, INPUT);
  pinMode(PIN_D2, INPUT);
  pinMode(PIN_D3, INPUT);
  pinMode(PIN_D4, INPUT);
  pinMode(PIN_D5, INPUT);
  pinMode(PIN_D6, INPUT);
  pinMode(PIN_D7, INPUT);
}

// ----- HTTP / WebSocket -----

static const char INDEX_HTML[] PROGMEM = R"rawliteral(
<!DOCTYPE html>
<html><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width"/>
<title>OV7670</title>
<style>
  body{font-family:sans-serif;background:#111;color:#ddd;text-align:center;margin:16px;}
  canvas{border:1px solid #444;image-rendering:pixelated;max-width:100%;height:auto;}
  #s{font-size:14px;color:#888;margin-top:8px;}
</style></head>
<body>
<h3>OV7670 QQVGA (160×120 RGB565)</h3>
<canvas id="c" width="160" height="120"></canvas>
<div id="s">connecting…</div>
<script>
const W=160,H=120,P=W*H*2,URL='ws://'+location.host+'/stream';
let ws,canvas=document.getElementById('c'),ctx=canvas.getContext('2d'),img=ctx.createImageData(W,H);
function paint(u8){
  const dv=new DataView(u8.buffer,u8.byteOffset,u8.byteLength);
  let o=0;
  for(let i=0;i<P;i+=2){
    const v=dv.getUint16(i,true);
    let r=(v>>11)&0x1f,g=(v>>5)&0x3f,b=v&0x1f;
    img.data[o++]=(r<<3)|(r>>2);
    img.data[o++]=(g<<2)|(g>>4);
    img.data[o++]=(b<<3)|(b>>2);
    img.data[o++]=255;
  }
  ctx.putImageData(img,0,0);
}
function connect(){
  document.getElementById('s').textContent='connecting '+URL+' …';
  ws=new WebSocket(URL); ws.binaryType='arraybuffer';
  let n=0,t0=performance.now();
  ws.onopen=()=>document.getElementById('s').textContent='connected';
  ws.onclose=()=>{document.getElementById('s').textContent='closed; retry in 2s'; setTimeout(connect,2000);};
  ws.onerror=()=>{};
  ws.onmessage=(ev)=>{
    if(ev.data.byteLength!==P)return;
    paint(new Uint8Array(ev.data));
    n++; if(n%30===0){
      const fps=30/((performance.now()-t0)/1000); t0=performance.now();
      document.getElementById('s').textContent='streaming ~'+fps.toFixed(1)+' fps (burst)';
    }
  };
}
connect();
</script>
</body></html>
)rawliteral";

static void onWsEvent(AsyncWebSocket *srv, AsyncWebSocketClient *client, AwsEventType type,
                      void *arg, uint8_t *data, size_t len) {
  (void)srv;
  (void)client;
  (void)arg;
  (void)data;
  (void)len;
  if (type == WS_EVT_CONNECT) {
    /* Push latest complete frame immediately if available. */
    portENTER_CRITICAL(&fbMux);
    bool have = fbHasFrame;
    portEXIT_CRITICAL(&fbMux);
    if (have && fbReady) {
      client->binary((const char *)fbReady, FRAME_BYTES);
    }
  }
}

void setup() {
  Serial.begin(115200);
  delay(200);

  fbCapture = (uint8_t *)malloc(FRAME_BYTES);
  fbReady = (uint8_t *)malloc(FRAME_BYTES);
  if (!fbCapture || !fbReady) {
    Serial.println("malloc frame failed");
    while (1) delay(1000);
  }

  Wire.begin(PIN_SIOD, PIN_SIOC);
  Wire.setClock(400000);

  startXclk();
  delay(50);
  ov7670InitQQVGArgb565();
  attachBusPins();

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.print("WiFi");
  while (WiFi.status() != WL_CONNECTED) {
    delay(400);
    Serial.print(".");
  }
  Serial.println();
  Serial.println(WiFi.localIP());

  ws.onEvent(onWsEvent);
  server.addHandler(&ws);

  server.on("/", HTTP_GET, [](AsyncWebServerRequest *req) {
    req->send_P(200, "text/html", INDEX_HTML);
  });

  server.begin();
}

void loop() {
  ws.cleanupClients();

  captureFrameRgb565(fbCapture);

  portENTER_CRITICAL(&fbMux);
  memcpy(fbReady, fbCapture, FRAME_BYTES);
  fbHasFrame = true;
  portEXIT_CRITICAL(&fbMux);

  if (ws.count() > 0) {
    ws.binaryAll((const char *)fbReady, FRAME_BYTES);
  }

  /* Yield so WiFi / LWIP can run; adjust if you prefer max FPS vs radio stability. */
  yield();
}
