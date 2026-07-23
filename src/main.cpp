// ---------------------------------------------------------------------------
//  Adafruit ESP32 Feather V2 — BLE demo
//  Board: https://www.adafruit.com/product/5400
//
//  Exposes the Nordic UART Service (NUS) over BLE, so any generic BLE serial
//  app (nRF Connect, LightBlue, Bluefruit Connect) can talk to the board
//  without needing a custom mobile app.
//
//  Commands (send as UTF-8 to the RX characteristic, newline-terminated
//  or single writes are both fine):
//      set <n>            -> counter = n
//      inc [n]            -> counter += n   (default 1)
//      reset              -> counter = 0
//      color <name|hex>   -> name: red|green|blue|white|off
//                            hex : RRGGBB (e.g. 1F0500)
//      status             -> re-send current state
//
//  Notifications sent on TX characteristic after any state change:
//      counter=<n> color=<RRGGBB> presses=<n>
//
//  Physical button (optional): wire a momentary switch between GPIO 27
//  and GND. INPUT_PULLUP is used, so no external resistor needed. If
//  nothing is wired, the pin idles HIGH and nothing happens — the rest
//  of the firmware still works over BLE.
// ---------------------------------------------------------------------------

#include <Arduino.h>
#include <Adafruit_NeoPixel.h>
#include <BLEDevice.h>
#include <BLEServer.h>
#include <BLEUtils.h>
#include <BLE2902.h>

// ----- Pins -----
static constexpr uint8_t kButtonPin = 27;   // active-low, INPUT_PULLUP

// ----- Nordic UART Service UUIDs (standard, well-known) -----
#define NUS_SERVICE_UUID  "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
#define NUS_RX_CHAR_UUID  "6E400002-B5A3-F393-E0A9-E50E24DCCA9E" // phone -> board (write)
#define NUS_TX_CHAR_UUID  "6E400003-B5A3-F393-E0A9-E50E24DCCA9E" // board -> phone (notify)

// ----- Hardware -----
static Adafruit_NeoPixel pixel(1, PIN_NEOPIXEL, NEO_GRB + NEO_KHZ800);

// ----- State -----
static uint32_t g_counter    = 0;
static uint32_t g_presses    = 0;
static uint32_t g_colorRgb   = 0x200000;   // start red
static bool     g_connected  = false;

static BLECharacteristic* g_txChar = nullptr;

// ----- Forward declarations -----
static void notifyStatus();
static void applyColor(uint32_t rgb);
static void handleCommand(String line);

// ---------------------------------------------------------------------------
//  BLE callbacks
// ---------------------------------------------------------------------------
class ServerCallbacks : public BLEServerCallbacks {
    void onConnect(BLEServer*) override {
        g_connected = true;
        Serial.println(F("[ble] central connected"));
    }
    void onDisconnect(BLEServer*) override {
        g_connected = false;
        Serial.println(F("[ble] central disconnected -> re-advertising"));
        BLEDevice::startAdvertising();
    }
};

class RxCallbacks : public BLECharacteristicCallbacks {
    void onWrite(BLECharacteristic* c) override {
        // Arduino-ESP32 v2.x returns std::string here; wrap into Arduino String.
        std::string raw = c->getValue();
        if (raw.empty()) return;
        Serial.printf("[ble] rx (%u bytes): %s\n",
                      (unsigned) raw.size(), raw.c_str());

        // Split on '\n' so batched writes with multiple commands work.
        size_t start = 0;
        while (start < raw.size()) {
            size_t nl = raw.find('\n', start);
            size_t end = (nl == std::string::npos) ? raw.size() : nl;
            String line(raw.substr(start, end - start).c_str());
            line.trim();
            if (line.length() > 0) handleCommand(line);
            if (nl == std::string::npos) break;
            start = nl + 1;
        }
    }
};

// ---------------------------------------------------------------------------
//  Helpers
// ---------------------------------------------------------------------------
static void applyColor(uint32_t rgb) {
    g_colorRgb = rgb & 0xFFFFFFu;
    pixel.setPixelColor(0, g_colorRgb);
    pixel.show();
}

static uint32_t parseColor(String s) {
    s.trim();
    s.toLowerCase();
    if (s == "red")   return 0x200000;
    if (s == "green") return 0x002000;
    if (s == "blue")  return 0x000020;
    if (s == "white") return 0x202020;
    if (s == "off")   return 0x000000;
    // hex fallback
    return (uint32_t) strtoul(s.c_str(), nullptr, 16);
}

static void notifyStatus() {
    char buf[80];
    int n = snprintf(buf, sizeof(buf),
                     "counter=%lu color=%06lX presses=%lu\n",
                     (unsigned long) g_counter,
                     (unsigned long) g_colorRgb,
                     (unsigned long) g_presses);
    Serial.printf("[state] %s", buf);
    if (g_connected && g_txChar) {
        g_txChar->setValue((uint8_t*) buf, n);
        g_txChar->notify();
    }
}

static void handleCommand(String line) {
    int sp = line.indexOf(' ');
    String cmd = (sp < 0) ? line : line.substring(0, sp);
    String arg = (sp < 0) ? String() : line.substring(sp + 1);
    cmd.toLowerCase();
    arg.trim();

    if (cmd == "set") {
        g_counter = (uint32_t) arg.toInt();
    } else if (cmd == "inc") {
        g_counter += (arg.length() ? (uint32_t) arg.toInt() : 1u);
    } else if (cmd == "reset") {
        g_counter = 0;
    } else if (cmd == "color") {
        applyColor(parseColor(arg));
    } else if (cmd == "status") {
        /* fall through: just re-notify */
    } else {
        Serial.printf("[cmd] unknown: '%s'\n", cmd.c_str());
    }
    notifyStatus();
}

// ---------------------------------------------------------------------------
//  Setup
// ---------------------------------------------------------------------------
void setup() {
    Serial.begin(115200);
    delay(200);
    Serial.println();
    Serial.println(F("[boot] Feather V2 BLE demo"));
    Serial.printf("[boot] chip=%s cores=%u rev=%u flash=%uMB\n",
                  ESP.getChipModel(), ESP.getChipCores(),
                  ESP.getChipRevision(),
                  ESP.getFlashChipSize() / (1024 * 1024));

    // GPIO
    pinMode(LED_BUILTIN, OUTPUT);
    pinMode(kButtonPin, INPUT_PULLUP);

    // NeoPixel power rail on GPIO 2 must be HIGH before the pixel responds.
    pinMode(NEOPIXEL_I2C_POWER, OUTPUT);
    digitalWrite(NEOPIXEL_I2C_POWER, HIGH);
    pixel.begin();
    pixel.setBrightness(64);
    applyColor(g_colorRgb);

    // ----- BLE -----
    BLEDevice::init("Feather-V2");
    BLEServer* server = BLEDevice::createServer();
    server->setCallbacks(new ServerCallbacks());

    BLEService* svc = server->createService(NUS_SERVICE_UUID);

    // TX: notify (board -> phone)
    g_txChar = svc->createCharacteristic(
        NUS_TX_CHAR_UUID, BLECharacteristic::PROPERTY_NOTIFY);
    g_txChar->addDescriptor(new BLE2902());

    // RX: write and write-without-response (phone -> board)
    BLECharacteristic* rxChar = svc->createCharacteristic(
        NUS_RX_CHAR_UUID,
        BLECharacteristic::PROPERTY_WRITE | BLECharacteristic::PROPERTY_WRITE_NR);
    rxChar->setCallbacks(new RxCallbacks());

    svc->start();

    BLEAdvertising* adv = BLEDevice::getAdvertising();
    adv->addServiceUUID(NUS_SERVICE_UUID);
    adv->setScanResponse(true);
    adv->setMinPreferred(0x06);  // Apple-friendly connection interval
    adv->setMinPreferred(0x12);
    BLEDevice::startAdvertising();

    Serial.println(F("[ble] advertising as \"Feather-V2\""));
    Serial.println(F("[ble] connect with nRF Connect / LightBlue and write to"));
    Serial.println(F("      the NUS RX characteristic (6E400002-...)"));
}

// ---------------------------------------------------------------------------
//  Loop
// ---------------------------------------------------------------------------
void loop() {
    // ----- Button (debounced, active-low) -----
    static int      lastState  = HIGH;
    static uint32_t lastEdgeMs = 0;
    constexpr uint32_t kDebounceMs = 40;

    int state = digitalRead(kButtonPin);
    uint32_t now = millis();
    if (state != lastState && (now - lastEdgeMs) > kDebounceMs) {
        lastEdgeMs = now;
        if (state == LOW) {   // press edge
            g_presses++;
            g_counter++;
            Serial.printf("[btn] press #%lu\n", (unsigned long) g_presses);
            notifyStatus();
        }
        lastState = state;
    }

    // ----- Status LED: slow blink when idle, solid ON when connected -----
    static uint32_t lastBlink = 0;
    if (g_connected) {
        digitalWrite(LED_BUILTIN, HIGH);
    } else if (now - lastBlink >= 500) {
        digitalWrite(LED_BUILTIN, !digitalRead(LED_BUILTIN));
        lastBlink = now;
    }

    delay(5);
}
