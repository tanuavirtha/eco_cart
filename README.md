# 🛒 EcoCart

An RFID-based smart shopping cart that tracks your eco-friendliness in real time. Scan products, adjust quantities with a rotary encoder, and get an eco-score at checkout — all displayed on an OLED screen and a web dashboard.

---

## Features

- **RFID product scanning** — tap any tagged item to look it up instantly
- **Eco scoring** — every product is flagged eco or non-eco; your score updates live
- **Rotary encoder quantity selector** — dial in how many units before adding to cart
- **DHT22 environment monitoring** — warns you if temperature or humidity could affect perishables
- **Flask web dashboard** — view cart, scan history, and checkout from your browser
- **Touch sensor checkout** — tap to trigger checkout from the physical cart
- **UPI / Card / Cash payment UI** — dummy payment flow with success animation
- **Resume scanning** — continue adding items after checkout without clearing the cart

---

## Hardware

| Component | Pin |
|---|---|
| IR sensor | D2 |
| DHT22 | D3 |
| Touch sensor | D7 |
| RFID (MFRC522) SDA | D10 |
| RFID SCK / MOSI / MISO / RST | D13 / D11 / D12 / D9 |
| OLED (SSD1306 128×64) SDA / SCL | A4 / A5 |
| Rotary encoder CLK / DT / SW | D4 / D5 / D6 |

> **Note:** RFID VCC must be 3.3V. OLED VCC is 5V.

---

## Software Requirements

### Arduino libraries
- `Adafruit_GFX`
- `Adafruit_SSD1306`
- `MFRC522`
- `DHT sensor library`

### Python
```
pip install flask pyserial
```

---

## Setup

1. Flash `ecocart_arduino_final.ino` to your Arduino Uno via the Arduino IDE.
2. Place `ecocart_server.py` and `products.json` in the same folder.
3. Update the serial port in `ecocart_server.py` (line 113) to match your system:
   - macOS: `/dev/tty.usbserial-XXXXXX`
   - Linux: `/dev/ttyUSB0`
   - Windows: `COM3` (or whichever COM port)
4. Run the server:
   ```
   python3 ecocart_server.py
   ```
5. Open the dashboard at `http://localhost:5001`

---

## Adding Products

Edit `products.json` to register new RFID tags:

```json
{
  "uid": "AB CD EF 12",
  "name": "Your Product",
  "category": "Category",
  "eco": true,
  "price": 49.00
}
```

To find a tag's UID, scan it and check the serial monitor — the server prints the normalised UID when a scan is not found.

---

## How It Works

```
IR detects item → RFID scan → Flask looks up product
      → OLED shows name + eco status
      → Encoder sets quantity → confirmed to Flask
      → Cart updated → Touch sensor triggers checkout
      → Web dashboard shows payment UI
```

---

## Project Structure

```
ecocart/
├── ecocart_arduino_final.ino   # Arduino firmware
├── ecocart_server.py           # Flask server + web dashboard
└── products.json               # Product database
```

---

## Built With

- Arduino Uno
- Python 3 + Flask
- MFRC522 RFID module
- SSD1306 OLED display
- DHT22 temperature & humidity sensor
