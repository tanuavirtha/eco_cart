/*
 * ECOCART ARDUINO — FIXED
 *
 * ROOT CAUSE OF "No response / Check Flask app":
 *   oledLine1[] was declared but never written to in processFlaskCmd().
 *   strlen(oledLine1) was always 0, so the 3-second timeout in SHOW_RESULT
 *   fired every time — even when Flask had already responded correctly.
 *   Fix: replaced the oledLine1 check with a bool `gotResponse` flag.
 *
 * PINS:
 *  IR      → D2
 *  DHT22   → D3   (+10kΩ pull-up between DATA and VCC)
 *  Touch   → D7
 *  RFID    SDA→D10  SCK→D13  MOSI→D11  MISO→D12  RST→D9  VCC→3.3V
 *  OLED    SDA→A4   SCL→A5   VCC→5V    GND→GND
 *  Encoder CLK→D4   DT→D5    SW→D6
 */

#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <SPI.h>
#include <MFRC522.h>
#include <DHT.h>

// ── Pins ──────────────────────────────────────────────────────
#define IR_PIN     2
#define DHT_PIN    3
#define TOUCH_PIN  7
#define RFID_SS    10
#define RFID_RST   9
#define ENC_CLK    4
#define ENC_DT     5
#define ENC_SW     6
#define SCREEN_W   128
#define SCREEN_H   64

// ── Thresholds ────────────────────────────────────────────────
#define TEMP_WARN  30.0
#define HUM_WARN   80.0

// ── Objects ───────────────────────────────────────────────────
Adafruit_SSD1306 display(SCREEN_W, SCREEN_H, &Wire, -1);
MFRC522          rfid(RFID_SS, RFID_RST);
DHT              dht(DHT_PIN, DHT22);

// ── State ─────────────────────────────────────────────────────
enum State : uint8_t { IDLE, WAIT_RFID, SHOW_RESULT, SHOW_QTY, CHECKOUT };
State state = IDLE;

// ── Timers ────────────────────────────────────────────────────
unsigned long scanStart    = 0;
unsigned long resultTimer  = 0;
unsigned long lastDHT      = 0;
unsigned long lastEnvSend  = 0;
unsigned long lastEncCheck = 0;

// ── DHT ───────────────────────────────────────────────────────
float envTemp = 0, envHum = 0;
bool  tempWarn = false, humWarn = false;

// ── Encoder ───────────────────────────────────────────────────
int  lastCLK    = HIGH;
int  pendingQty = 1;

// ── Cart count (sent back from Flask) ─────────────────────────
int cartItems = 0;

// ── FIX: flag set when Flask responds to a SCAN ───────────────
// Previously, oledLine1[] was checked (strlen==0) but was NEVER written,
// so the timeout always fired. This bool replaces that broken check.
bool gotResponse = false;

// ── Incoming serial buffer ────────────────────────────────────
String incomingCmd = "";

// ─────────────────────────────────────────────────────────────
void setup() {
  Serial.begin(115200);

  pinMode(IR_PIN,    INPUT);
  pinMode(TOUCH_PIN, INPUT);
  pinMode(ENC_CLK,   INPUT_PULLUP);
  pinMode(ENC_DT,    INPUT_PULLUP);
  pinMode(ENC_SW,    INPUT_PULLUP);
  lastCLK = digitalRead(ENC_CLK);

  // OLED — Wire before SPI
  Wire.begin();
  delay(50);
  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    // Try alternate address before giving up
    if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3D)) {
      Serial.println(F("ERR:OLED"));
      // Don't hang — RFID must still work
    }
  }
  oledBoot(F("EcoCart"), F("OLED OK"));

  // RFID — after OLED
  SPI.begin();
  rfid.PCD_Init();
  delay(100);
  byte v = rfid.PCD_ReadRegister(MFRC522::VersionReg);
  if (v == 0x00 || v == 0xFF) {
    oledBoot(F("RFID ERROR"), F("Check 3.3V wiring"));
    Serial.println(F("ERR:RFID"));
    // Don't hang — continue anyway so we can debug via serial
  } else {
    oledBoot(F("EcoCart"), F("RFID OK"));
  }

  // DHT
  dht.begin();
  delay(2000);
  readDHT();
  oledBoot(F("EcoCart"), F("DHT22 OK"));

  Serial.println(F("STATUS:READY"));
  showIdle();
}

// ─────────────────────────────────────────────────────────────
void loop() {

  // ── Read incoming commands from Flask (always first) ──────
  readFlaskCommand();

  // ── DHT every 3s ─────────────────────────────────────────
  if (millis() - lastDHT > 3000) readDHT();

  // ── Send ENV every 10s ───────────────────────────────────
  if (millis() - lastEnvSend > 10000) {
    Serial.print(F("ENV:"));
    Serial.print(envTemp, 1);
    Serial.print(':');
    Serial.println(envHum, 1);
    lastEnvSend = millis();
  }

  // ── Encoder poll every 5ms ───────────────────────────────
  if (millis() - lastEncCheck > 5) {
    handleEncoder();
    lastEncCheck = millis();
  }

  // ── Touch sensor (debounced) ─────────────────────────────
  if (digitalRead(TOUCH_PIN) == HIGH) {
    delay(40);
    if (digitalRead(TOUCH_PIN) == HIGH) {
      handleTouch();
      delay(400);
      return;
    }
  }

  // ── State machine ────────────────────────────────────────
  switch (state) {

    case IDLE:
      if (digitalRead(IR_PIN) == LOW) {
        state       = WAIT_RFID;
        scanStart   = millis();
        pendingQty  = 1;
        gotResponse = false;
        showPrompt(F("Item detected!"), F("Scan RFID tag..."));
      }
      break;

    case WAIT_RFID:
      if (millis() - scanStart > 5000) {
        state = IDLE;
        showIdle();
        break;
      }
      if (rfid.PICC_IsNewCardPresent() && rfid.PICC_ReadCardSerial()) {
        char uid[32] = "";
        for (byte i = 0; i < rfid.uid.size; i++) {
          char buf[4];
          sprintf(buf, "%02X", rfid.uid.uidByte[i]);
          strncat(uid, buf, sizeof(uid) - strlen(uid) - 1);
          if (i < rfid.uid.size - 1)
            strncat(uid, " ", sizeof(uid) - strlen(uid) - 1);
        }
        rfid.PICC_HaltA();
        rfid.PCD_StopCrypto1();

        Serial.print(F("SCAN:"));
        Serial.println(uid);

        showPrompt(F("Looking up..."), F("Please wait"));
        gotResponse = false;      // ← reset flag before waiting
        state       = SHOW_RESULT;
        resultTimer = millis();
      }
      break;

    case SHOW_RESULT:
      // ── FIX: use gotResponse flag, not strlen(oledLine1) ──
      // gotResponse is set to true inside processFlaskCmd()
      // when OLED:FOUND or OLED:UNKNOWN is received.
      // Previously oledLine1 was checked but NEVER written → always 0 → always timed out.
      if (!gotResponse && millis() - resultTimer > 4000) {
        showPrompt(F("No response"), F("Check Flask app"));
        delay(1500);
        state = IDLE;
        showIdle();
      }
      // If gotResponse==true, processFlaskCmd already updated the display
      // and moved state to SHOW_QTY or IDLE. Nothing to do here.
      break;

    case SHOW_QTY:
      // Waiting for encoder confirm — display handled in handleEncoder
      break;

    case CHECKOUT:
      // Display handled by Flask OLED:CHECKOUT command
      break;
  }
}

// ─────────────────────────────────────────────────────────────
//  READ COMMANDS FROM FLASK
// ─────────────────────────────────────────────────────────────
void readFlaskCommand() {
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n') {
      incomingCmd.trim();
      if (incomingCmd.length() > 0)
        processFlaskCmd(incomingCmd);
      incomingCmd = "";
    } else if (c != '\r') {
      incomingCmd += c;
    }
  }
}

void processFlaskCmd(String cmd) {

  if (cmd.startsWith(F("OLED:FOUND:"))) {
    // Format: OLED:FOUND:<name>:<eco>:<price>:<cartcount>
    // name is first field — use indexOf from right-side fields to be safe
    String data = cmd.substring(11);

    // Parse from the right: last 3 colons are cart, price, eco
    int sLast  = data.lastIndexOf(':');
    int s2Last = data.lastIndexOf(':', sLast - 1);
    int s3Last = data.lastIndexOf(':', s2Last - 1);

    String name  = data.substring(0, s3Last);
    String eco   = data.substring(s3Last + 1, s2Last);
    String price = data.substring(s2Last + 1, sLast);
    cartItems    = data.substring(sLast + 1).toInt();

    // ── FIX: set the flag so SHOW_RESULT doesn't time out ──
    gotResponse  = true;

    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 0);  display.println(F("Product found!"));
    display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
    display.setCursor(0, 13); display.println(name);
    display.setTextSize(2);
    display.setCursor(0, 28);
    display.println(eco == "1" ? F("ECO") : F("NON-ECO"));
    display.setTextSize(1);
    display.setCursor(0, 48);
    display.print(F("Rs.")); display.print(price);
    display.print(F("  Cart:")); display.println(cartItems);
    display.display();

    state      = SHOW_QTY;
    pendingQty = 1;
    showQtyPrompt();

  } else if (cmd.startsWith(F("OLED:UNKNOWN"))) {
    gotResponse = true;   // ← also set here so timeout doesn't double-fire
    showPrompt(F("Unknown product"), F("Add in app first"));
    delay(2000);
    state = IDLE;
    showIdle();

  } else if (cmd.startsWith(F("OLED:QTY:"))) {
    // OLED:QTY:<qty>:<total_price>:<cartcount>
    String data = cmd.substring(9);
    int s1 = data.indexOf(':');
    int s2 = data.indexOf(':', s1 + 1);
    int qty    = data.substring(0, s1).toInt();
    String tot = data.substring(s1 + 1, s2);
    cartItems  = data.substring(s2 + 1).toInt();

    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 0);  display.println(F("Quantity set!"));
    display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
    display.setCursor(0, 14); display.print(F("Qty: ")); display.println(qty);
    display.setCursor(0, 26); display.print(F("Total: Rs.")); display.println(tot);
    display.setCursor(0, 38); display.print(F("Cart: ")); display.print(cartItems); display.println(F(" items"));
    display.setCursor(0, 50); display.println(F("Press btn=confirm"));
    display.display();

  } else if (cmd == F("OLED:ADDED")) {
    // Sent by Flask after ENC:CONFIRM is processed and item added to cart
    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 20); display.println(F("Added to cart!"));
    display.setCursor(0, 34); display.print(F("Cart: ")); display.print(cartItems); display.println(F(" items"));
    display.display();
    delay(1200);
    state = IDLE;
    showIdle();

  } else if (cmd == F("OLED:WARN:TEMP")) {
    showWarning(F("!! TEMP HIGH !!"), F("Cold foods at risk"));

  } else if (cmd == F("OLED:WARN:HUM")) {
    showWarning(F("!! HUM HIGH !!"), F("Check packaging"));

  } else if (cmd.startsWith(F("OLED:CHECKOUT:"))) {
    // OLED:CHECKOUT:<items>:<eco>:<noneco>:<score>:<total>
    String data = cmd.substring(14);
    int s1 = data.indexOf(':');
    int s2 = data.indexOf(':', s1 + 1);
    int s3 = data.indexOf(':', s2 + 1);
    int s4 = data.indexOf(':', s3 + 1);
    String items = data.substring(0, s1);
    String eco   = data.substring(s1 + 1, s2);
    String nonec = data.substring(s2 + 1, s3);
    String score = data.substring(s3 + 1, s4);
    String total = data.substring(s4 + 1);

    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 0);  display.println(F("-- CHECKOUT --"));
    display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
    display.setCursor(0, 13); display.print(F("Items:   ")); display.println(items);
    display.setCursor(0, 23); display.print(F("Eco:     ")); display.println(eco);
    display.setCursor(0, 33); display.print(F("Non-eco: ")); display.println(nonec);
    display.setCursor(0, 43); display.print(F("Score:   ")); display.println(score);
    display.setCursor(0, 55); display.print(F("Total: Rs.")); display.println(total);
    display.display();
    state = CHECKOUT;

  } else if (cmd == F("OLED:RESET")) {
    cartItems   = 0;
    gotResponse = false;
    state       = IDLE;
    showIdle();
  }
}

// ─────────────────────────────────────────────────────────────
//  ENCODER
// ─────────────────────────────────────────────────────────────
void handleEncoder() {
  int clk = digitalRead(ENC_CLK);
  if (clk != lastCLK && clk == LOW) {
    int dt = digitalRead(ENC_DT);
    if (state == SHOW_QTY) {
      if (dt == HIGH) {
        pendingQty = min(99, pendingQty + 1);
        Serial.print(F("ENC:UP:")); Serial.println(pendingQty);
      } else {
        pendingQty = max(1, pendingQty - 1);
        Serial.print(F("ENC:DOWN:")); Serial.println(pendingQty);
      }
      showQtyPrompt();
    }
  }
  lastCLK = clk;

  // Button press → confirm
  if (digitalRead(ENC_SW) == LOW) {
    delay(50);
    if (digitalRead(ENC_SW) == LOW) {
      if (state == SHOW_QTY) {
        Serial.print(F("ENC:CONFIRM:")); Serial.println(pendingQty);
        showConfirming();
      }
      while (digitalRead(ENC_SW) == LOW);
    }
  }
}

// ─────────────────────────────────────────────────────────────
//  TOUCH
// ─────────────────────────────────────────────────────────────
void handleTouch() {
  if (state == CHECKOUT) {
    Serial.println(F("TOUCH:RESET"));
  } else {
    Serial.println(F("TOUCH:CHECKOUT"));
    showPrompt(F("Processing..."), F("Sending to app"));
  }
}

// ─────────────────────────────────────────────────────────────
//  DHT
// ─────────────────────────────────────────────────────────────
void readDHT() {
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (!isnan(t)) { envTemp = t;  tempWarn = (t > TEMP_WARN); }
  if (!isnan(h)) { envHum  = h;  humWarn  = (h > HUM_WARN);  }
  lastDHT = millis();
}

// ─────────────────────────────────────────────────────────────
//  OLED HELPERS
// ─────────────────────────────────────────────────────────────
void showIdle() {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0);
  display.print(F("EcoCart  T:"));
  display.print(envTemp, 1); display.println(F("C"));
  display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
  display.setCursor(0, 13);
  display.print(F("Hum: ")); display.print(envHum, 0); display.println(F("%"));
  display.setCursor(0, 24);
  display.print(F("Cart: ")); display.print(cartItems); display.println(F(" items"));

  if (tempWarn) {
    display.setCursor(0, 36); display.println(F("!! TEMP HIGH !!"));
    display.setCursor(0, 46); display.println(F("Cold foods at risk"));
  } else if (humWarn) {
    display.setCursor(0, 36); display.println(F("!! HUM HIGH !!"));
    display.setCursor(0, 46); display.println(F("Check packaging"));
  } else {
    display.setCursor(0, 36); display.println(F("Place item near IR"));
    display.setCursor(0, 46); display.println(F("Touch=checkout"));
  }
  display.display();
}

void showPrompt(const __FlashStringHelper* l1,
                const __FlashStringHelper* l2) {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0);  display.println(l1);
  display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
  display.setCursor(0, 20); display.println(l2);
  display.display();
}

void showQtyPrompt() {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0); display.println(F("Set quantity:"));
  display.drawLine(0, 9, 128, 9, SSD1306_WHITE);
  display.setTextSize(3);
  display.setCursor(44, 18); display.println(pendingQty);
  display.setTextSize(1);
  display.setCursor(0, 50); display.println(F("< Enc  Enc >"));
  display.setCursor(0, 58); display.println(F("Press=confirm"));
  display.display();
}

void showConfirming() {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 20); display.println(F("Adding to cart..."));
  display.setCursor(0, 32); display.print(F("Qty: ")); display.println(pendingQty);
  display.display();
}

void showWarning(const __FlashStringHelper* l1,
                 const __FlashStringHelper* l2) {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 10); display.println(l1);
  display.setCursor(0, 26); display.println(l2);
  display.display();
  delay(2000);
  showIdle();
}

void oledBoot(const __FlashStringHelper* l1,
              const __FlashStringHelper* l2) {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(0, 0);  display.println(l1);
  display.setCursor(0, 20); display.println(l2);
  display.display();
  delay(700);
}