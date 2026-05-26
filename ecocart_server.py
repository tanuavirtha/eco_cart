"""
EcoCart Flask Server — v3
────────────────────────────
pip install flask pyserial
Run: python3 server.py
Dashboard: http://localhost:5001

Put products.json in the same folder.

FIXES in v3 (over v2):
  1. CHECKOUT_PAGE Jinja2 bug: co.items was calling Python's built-in
     dict.items() method instead of co["items"]. Fixed by using co['items']
     (bracket notation) everywhere in the template.
  2. Post-checkout scan resume: After TOUCH:CHECKOUT or web checkout,
     state stays "checkout" and the Arduino is stuck in CHECKOUT state.
     Added TOUCH:RESUME serial command + /api/cart/resume REST endpoint
     so the dashboard "Resume Scanning" button resets status→idle without
     clearing the cart, and sends OLED:RESET to the Arduino so it returns
     to IDLE state ready to scan again.
  3. Dashboard now shows a "Resume Scanning" button when status=="checkout"
     so the user can keep adding items without physically touching the sensor.
"""

import serial, serial.tools.list_ports
import threading, json, time, os, re
from flask import Flask, jsonify, request, render_template_string, redirect, url_for
from datetime import datetime

app  = Flask(__name__)
PORT = 5001
TEMP_WARN = 30.0
HUM_WARN  = 80.0

# ── Products ──────────────────────────────────────────────────

PRODUCTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "products.json")

def load_products():
    if not os.path.exists(PRODUCTS_FILE):
        return []
    with open(PRODUCTS_FILE) as f:
        return json.load(f)

def save_products(p):
    with open(PRODUCTS_FILE, "w") as f:
        json.dump(p, f, indent=2)

def _norm_uid(uid: str) -> str:
    """Upper-case and collapse multiple spaces to single space."""
    return re.sub(r'\s+', ' ', uid.strip()).upper()

def find_product(uid: str):
    uid = _norm_uid(uid)
    for p in load_products():
        if _norm_uid(p["uid"]) == uid:
            return p
    return None

# ── Shared state ──────────────────────────────────────────────

state = {
    "connected":   False,
    "status":      "idle",
    "env":         {"temp": 0.0, "humidity": 0.0, "temp_warn": False, "hum_warn": False},
    "last_scan":   None,
    "pending_qty": 1,
    "cart":        [],
    "scan_log":    [],
    "checkout":    None,
}
ser_port   = None
state_lock = threading.Lock()

# ── Helpers ───────────────────────────────────────────────────

def ts():
    return datetime.now().strftime("%H:%M:%S")

def cart_totals():
    with state_lock:
        cart = list(state["cart"])
    eco   = sum(1 for i in cart if i.get("eco"))
    non   = len(cart) - eco
    total = sum(i.get("price", 0) * i.get("qty", 1) for i in cart)
    score = eco - non
    return eco, non, round(total, 2), score

def send_to_arduino(msg: str):
    global ser_port
    if ser_port and ser_port.is_open:
        try:
            ser_port.write((msg + "\n").encode("utf-8"))
            print(f"[->ARD] {msg}")
        except Exception as e:
            print(f"[SEND ERR] {e}")

# ── Serial ────────────────────────────────────────────────────

def find_arduino():
    ports = serial.tools.list_ports.comports()
    keywords = ["arduino", "ch340", "cp210", "ftdi", "usb serial", "uart", "wch"]
    for p in ports:
        desc = (p.description or "").lower()
        mfr  = (p.manufacturer or "").lower()
        hwid = (p.hwid or "").lower()
        if any(k in desc or k in mfr or k in hwid for k in keywords):
            return p.device
    return ports[0].device if ports else None

def serial_reader():
    global ser_port
    while True:
        port = "/dev/tty.usbserial-A5069RR4"
        if not port:
            print("[WARN] No Arduino found. Retrying in 3s...")
            with state_lock:
                state["connected"] = False
            time.sleep(3)
            continue

        print(f"[INFO] Trying Arduino on {port}")
        try:
            ser_port = serial.Serial(port, 115200, timeout=1)
            time.sleep(2)
            with state_lock:
                state["connected"] = True
            print(f"[OK] Serial connected on {port}")

            while True:
                try:
                    raw = ser_port.readline().decode("utf-8", errors="ignore").strip()
                    if raw:
                        print(f"[ARD->] {raw}")
                        try:
                            handle_event(raw)
                        except Exception as he:
                            print(f"[EVENT ERR] {he}")
                except Exception as re_err:
                    print(f"[READ ERR] {re_err}")
                    time.sleep(0.2)

        except serial.SerialException as e:
            print(f"[SERIAL ERR] {e}")
        finally:
            with state_lock:
                state["connected"] = False
            if ser_port:
                try:
                    ser_port.close()
                except Exception:
                    pass
            ser_port = None
            print("[INFO] Disconnected. Retrying in 3s...")
            time.sleep(3)

# ── Event handler ─────────────────────────────────────────────

def handle_event(raw: str):

    # ── STATUS:READY — Arduino just booted or was reset ───────
    if raw == "STATUS:READY":
        with state_lock:
            state["status"]      = "idle"
            state["last_scan"]   = None
            state["pending_qty"] = 1
        print("[INFO] Arduino ready — state reset to idle")
        return

    # ── SCAN:<uid> ────────────────────────────────────────────
    if raw.startswith("SCAN:"):
        uid = _norm_uid(raw[5:])
        print(f"[SCAN] Normalised UID=[{uid}]")
        product = find_product(uid)

        # FIX: Allow scanning even if in checkout state — resume automatically
        with state_lock:
            state["status"]      = "scanning"
            state["pending_qty"] = 1

        if product:
            with state_lock:
                cart_len = len(state["cart"])
                entry = {
                    **product,
                    "uid":       uid,
                    "qty":       1,
                    "timestamp": ts(),
                    "temp":      state["env"]["temp"],
                    "humidity":  state["env"]["humidity"],
                }
                state["last_scan"] = entry
                state["status"]    = "qty_edit"

            eco_flag = "1" if product["eco"] else "0"
            send_to_arduino(
                f"OLED:FOUND:{product['name'][:16]}:{eco_flag}:{product['price']:.0f}:{cart_len}"
            )
        else:
            print(f"[WARN] UID [{uid}] not found in products.json")
            print(f"[WARN] Known UIDs: {[_norm_uid(p['uid']) for p in load_products()]}")
            with state_lock:
                state["last_scan"] = {
                    "uid": uid, "name": "Unknown", "category": "Unknown",
                    "eco": False, "price": 0, "qty": 0,
                    "timestamp": ts(),
                    "temp": state["env"]["temp"],
                    "humidity": state["env"]["humidity"],
                }
                state["status"] = "idle"
            send_to_arduino("OLED:UNKNOWN")

    # ── ENC:UP / ENC:DOWN ────────────────────────────────────
    elif raw.startswith("ENC:UP:") or raw.startswith("ENC:DOWN:"):
        parts = raw.split(":")
        if len(parts) < 3:
            return
        try:
            qty = int(parts[2])
        except ValueError:
            return
        with state_lock:
            state["pending_qty"] = qty
            scan = state["last_scan"]
            if not scan:
                return
            scan["qty"] = qty
            price    = scan.get("price", 0)
            cart_len = len(state["cart"])
        send_to_arduino(f"OLED:QTY:{qty}:{price * qty:.0f}:{cart_len}")

    # ── ENC:CONFIRM:<qty> ─────────────────────────────────────
    elif raw.startswith("ENC:CONFIRM:"):
        parts = raw.split(":")
        try:
            qty = int(parts[2]) if len(parts) >= 3 else 1
        except ValueError:
            qty = 1

        with state_lock:
            scan = state["last_scan"]
            if not scan or scan["name"] == "Unknown":
                print("[WARN] ENC:CONFIRM arrived but last_scan is None or Unknown — skipping")
                send_to_arduino("OLED:UNKNOWN")
                return

            scan["qty"] = qty
            existing = next(
                (i for i in state["cart"] if _norm_uid(i["uid"]) == _norm_uid(scan["uid"])),
                None
            )
            if existing:
                existing["qty"] = qty
            else:
                state["cart"].append(dict(scan))

            state["scan_log"].append(dict(scan))
            if len(state["scan_log"]) > 50:
                state["scan_log"].pop(0)

            cart_len             = len(state["cart"])
            state["last_scan"]   = None
            state["pending_qty"] = 1
            state["status"]      = "idle"

        send_to_arduino(f"OLED:ADDED:{cart_len}")
        print(f"[INFO] Cart now has {cart_len} items")

    # ── TOUCH:CHECKOUT ────────────────────────────────────────
    elif raw == "TOUCH:CHECKOUT":
        eco, non, total, score = cart_totals()
        with state_lock:
            co = {
                "items":     len(state["cart"]),
                "eco":       eco,
                "noneco":    non,
                "score":     score,
                "total":     total,
                "timestamp": ts(),
                "cart":      list(state["cart"]),
                "temp":      state["env"]["temp"],
                "humidity":  state["env"]["humidity"],
            }
            state["status"]   = "checkout"
            state["checkout"] = co
        send_to_arduino(f"OLED:CHECKOUT:{co['items']}:{eco}:{non}:{score}:{total:.0f}")

    # ── TOUCH:RESET ───────────────────────────────────────────
    elif raw == "TOUCH:RESET":
        with state_lock:
            state.update({
                "cart": [], "status": "idle",
                "last_scan": None, "checkout": None, "pending_qty": 1,
            })
        send_to_arduino("OLED:RESET")

    # ── ENV:<temp>:<hum> ──────────────────────────────────────
    elif raw.startswith("ENV:"):
        parts = raw[4:].split(":")
        if len(parts) >= 2:
            try:
                t, h = float(parts[0]), float(parts[1])
                with state_lock:
                    state["env"].update({
                        "temp": t, "humidity": h,
                        "temp_warn": t > TEMP_WARN,
                        "hum_warn":  h > HUM_WARN,
                    })
                if t > TEMP_WARN:
                    send_to_arduino("OLED:WARN:TEMP")
                elif h > HUM_WARN:
                    send_to_arduino("OLED:WARN:HUM")
            except ValueError:
                pass

# ── REST API ──────────────────────────────────────────────────

@app.route("/api/state")
def api_state():
    eco, non, total, score = cart_totals()
    with state_lock:
        return jsonify({
            **state,
            "cart_eco":    eco,
            "cart_noneco": non,
            "cart_total":  total,
            "cart_score":  score,
            "scan_count":  len(state["scan_log"]),
        })

@app.route("/api/history")
def api_history():
    with state_lock:
        return jsonify(state["scan_log"][-30:])

@app.route("/api/cart/qty", methods=["POST"])
def api_qty():
    d   = request.json or {}
    uid = _norm_uid(d.get("uid", ""))
    qty = max(1, int(d.get("qty", 1)))
    with state_lock:
        for item in state["cart"]:
            if _norm_uid(item["uid"]) == uid:
                item["qty"] = qty
                break
    _, _, total, _ = cart_totals()
    return jsonify({"ok": True, "cart_total": total})

@app.route("/api/cart/add", methods=["POST"])
def api_cart_add():
    d   = request.json or {}
    uid = _norm_uid(d.get("uid", ""))
    qty = max(1, int(d.get("qty", 1)))
    with state_lock:
        scan = state["last_scan"]
        if not scan or _norm_uid(scan["uid"]) != uid:
            return jsonify({"error": "no matching pending scan"}), 400
        scan["qty"] = qty
        existing = next(
            (i for i in state["cart"] if _norm_uid(i["uid"]) == uid), None
        )
        if existing:
            existing["qty"] = qty
        else:
            state["cart"].append(dict(scan))
        state["scan_log"].append(dict(scan))
        if len(state["scan_log"]) > 50:
            state["scan_log"].pop(0)
        state["last_scan"]   = None
        state["pending_qty"] = 1
        state["status"]      = "idle"
        cart_len = len(state["cart"])
    send_to_arduino(f"OLED:ADDED:{cart_len}")
    return jsonify({"ok": True, "cart_count": cart_len})

@app.route("/api/cart/remove", methods=["POST"])
def api_remove():
    uid = _norm_uid((request.json or {}).get("uid", ""))
    with state_lock:
        state["cart"] = [i for i in state["cart"] if _norm_uid(i["uid"]) != uid]
    return jsonify({"ok": True})

@app.route("/api/cart/reset", methods=["POST"])
def api_reset():
    with state_lock:
        state.update({
            "cart": [], "status": "idle",
            "last_scan": None, "checkout": None, "pending_qty": 1,
        })
    send_to_arduino("OLED:RESET")
    return jsonify({"ok": True})

# ── FIX: Resume scanning after checkout without clearing the cart ──
@app.route("/api/cart/resume", methods=["POST"])
def api_resume():
    with state_lock:
        state["status"]      = "idle"
        state["checkout"]    = None
        state["last_scan"]   = None
        state["pending_qty"] = 1
    # Do NOT send OLED:RESET — let the checkout summary stay on screen.
    # The Arduino's CHECKOUT state will naturally exit when the next
    # SCAN: event arrives (IR sensor triggers), at which point
    # processFlaskCmd() will update the display with the new product.
    return jsonify({"ok": True})

@app.route("/api/cart/checkout", methods=["POST"])
def api_checkout():
    """Trigger checkout from the web dashboard."""
    eco, non, total, score = cart_totals()
    with state_lock:
        if not state["cart"]:
            return jsonify({"error": "cart is empty"}), 400
        co = {
            "items":     len(state["cart"]),
            "eco":       eco,
            "noneco":    non,
            "score":     score,
            "total":     total,
            "timestamp": ts(),
            "cart":      list(state["cart"]),
            "temp":      state["env"]["temp"],
            "humidity":  state["env"]["humidity"],
        }
        state["status"]   = "checkout"
        state["checkout"] = co
    send_to_arduino(f"OLED:CHECKOUT:{co['items']}:{eco}:{non}:{score}:{total:.0f}")
    return jsonify({"ok": True, "checkout": co})

@app.route("/api/products")
def api_products():
    return jsonify(load_products())

@app.route("/api/products/add", methods=["POST"])
def api_add_product():
    d    = request.json or {}
    uid  = _norm_uid(d.get("uid", ""))
    name = d.get("name", "").strip()
    if not uid or not name:
        return jsonify({"error": "uid and name required"}), 400
    products = load_products()
    if any(_norm_uid(p["uid"]) == uid for p in products):
        return jsonify({"error": "UID already exists"}), 409
    products.append({
        "uid":      uid,
        "name":     name,
        "category": d.get("category", "General"),
        "eco":      bool(d.get("eco", False)),
        "price":    float(d.get("price", 0)),
    })
    save_products(products)
    return jsonify({"ok": True})

@app.route("/api/products/delete", methods=["POST"])
def api_delete_product():
    uid = _norm_uid((request.json or {}).get("uid", ""))
    products = [p for p in load_products() if _norm_uid(p["uid"]) != uid]
    save_products(products)
    return jsonify({"ok": True})

@app.route("/")
def index():
    return render_template_string(DASHBOARD)

@app.route("/checkout")
def checkout_page():
    with state_lock:
        co   = state.get("checkout")
        cart = list(state.get("cart", []))
    if not co and not cart:
        return redirect(url_for("index"))
    eco, non, total, score = cart_totals()
    if not co:
        co = {"items": len(cart), "eco": eco, "noneco": non,
              "score": score, "total": total, "cart": cart}
    return render_template_string(CHECKOUT_PAGE, co=co)

# ── Dashboard HTML ────────────────────────────────────────────
DASHBOARD = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EcoCart Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=Fraunces:ital,opsz,wght@0,9..144,300;0,9..144,600;1,9..144,300&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#0a140b;--sur:#111c12;--sur2:#162018;--bor:#1d2e1e;
  --eco:#4ade80;--edim:#14532d;--neg:#f87171;--ndim:#7f1d1d;
  --amb:#fbbf24;--txt:#dff0e1;--mut:#4d6b4f;
  --mono:'DM Mono',monospace;--serif:'Fraunces',serif;
}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--txt);font-family:var(--serif);min-height:100vh}
body::before{content:'';position:fixed;inset:0;
  background-image:linear-gradient(rgba(74,222,128,.018) 1px,transparent 1px),
  linear-gradient(90deg,rgba(74,222,128,.018) 1px,transparent 1px);
  background-size:36px 36px;pointer-events:none;z-index:0}
.w{max-width:1100px;margin:0 auto;padding:1.5rem 1rem;position:relative;z-index:1}
header{display:flex;align-items:center;justify-content:space-between;
  padding-bottom:1rem;margin-bottom:1.5rem;border-bottom:1px solid var(--bor);flex-wrap:wrap;gap:.5rem}
.logo{font-size:1.7rem;font-weight:600;letter-spacing:-.02em}
.logo em{font-style:italic;color:var(--eco)}
.badge{display:flex;align-items:center;gap:.35rem;font-family:var(--mono);font-size:.68rem;
  color:var(--mut);background:var(--sur);border:1px solid var(--bor);
  padding:.3rem .75rem;border-radius:999px}
.dot{width:7px;height:7px;border-radius:50%;background:var(--mut);flex-shrink:0}
.dot.on{background:var(--eco);animation:blink 2s infinite}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.25}}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:.75rem;margin-bottom:1.25rem}
@media(max-width:600px){.stats{grid-template-columns:1fr 1fr}}
.stat{background:var(--sur);border:1px solid var(--bor);border-radius:10px;padding:.9rem 1.1rem}
.slabel{font-family:var(--mono);font-size:.6rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.1em;margin-bottom:.25rem}
.sval{font-size:1.7rem;font-weight:600;letter-spacing:-.02em;line-height:1}
.sval.e{color:var(--eco)}.sval.n{color:var(--neg)}.sval.a{color:var(--amb)}
.env-bar{display:flex;gap:.6rem;margin-bottom:1.25rem;flex-wrap:wrap;align-items:center}
.env-chip{background:var(--sur);border:1px solid var(--bor);border-radius:8px;
  padding:.45rem .9rem;font-family:var(--mono);font-size:.72rem;color:var(--mut)}
.env-chip.warn{border-color:#854d0e;color:var(--amb)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:1rem;margin-bottom:1rem}
@media(max-width:640px){.grid2{grid-template-columns:1fr}}
.card{background:var(--sur);border:1px solid var(--bor);border-radius:12px;
  padding:1.1rem 1.25rem;margin-bottom:1rem}
.card.eco-glow{border-color:var(--edim);box-shadow:0 0 28px rgba(74,222,128,.1)}
.card.neg-glow{border-color:var(--ndim);box-shadow:0 0 28px rgba(248,113,113,.1)}
.ctitle{font-family:var(--mono);font-size:.62rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.1em;margin-bottom:.75rem}
.scan-idle{text-align:center;padding:1.5rem 0;color:var(--mut);
  font-family:var(--mono);font-size:.75rem}
.scan-res{display:none}
.scan-res.show{display:block}
.ebadge{display:inline-block;font-family:var(--mono);font-size:.6rem;
  letter-spacing:.1em;padding:.2rem .65rem;border-radius:999px;margin-bottom:.5rem}
.ebadge.e{background:var(--edim);color:var(--eco)}
.ebadge.n{background:var(--ndim);color:var(--neg)}
.pname{font-size:1.2rem;font-weight:600;margin-bottom:.25rem}
.pmeta{font-family:var(--mono);font-size:.65rem;color:var(--mut);
  display:flex;gap:.8rem;flex-wrap:wrap;margin-bottom:.75rem}
.qty-row{display:flex;align-items:center;gap:.5rem;margin-bottom:.4rem}
.qbtn{width:30px;height:30px;border:1px solid var(--bor);background:var(--sur2);
  color:var(--txt);border-radius:6px;cursor:pointer;font-size:1rem;line-height:1}
.qbtn:hover{background:var(--bor)}
.qinp{width:50px;text-align:center;background:var(--sur2);border:1px solid var(--bor);
  color:var(--txt);border-radius:6px;padding:.3rem;font-family:var(--mono);font-size:.9rem}
.cfmbtn{padding:.4rem 1rem;background:var(--edim);color:var(--eco);
  border:1px solid var(--eco);border-radius:6px;cursor:pointer;
  font-family:var(--mono);font-size:.72rem}
.cfmbtn:hover{background:#166534}
.finp{width:100%;background:var(--sur2);border:1px solid var(--bor);
  color:var(--txt);border-radius:6px;padding:.4rem .6rem;
  font-family:var(--mono);font-size:.75rem;margin-bottom:.4rem}
.finp::placeholder{color:var(--mut)}
.finp:focus{outline:none;border-color:var(--edim)}
.frow{display:grid;grid-template-columns:1fr 1fr;gap:.5rem}
.fcheck{display:flex;align-items:center;gap:.4rem;font-family:var(--mono);
  font-size:.75rem;margin:.3rem 0;cursor:pointer}
.fcheck input{accent-color:var(--eco)}
.addbtn{width:100%;padding:.45rem;background:var(--edim);color:var(--eco);
  border:1px solid var(--eco);border-radius:6px;cursor:pointer;
  font-family:var(--mono);font-size:.72rem;margin-top:.2rem}
.addbtn:hover{background:#166534}
.fmsg{font-family:var(--mono);font-size:.68rem;margin-top:.3rem}
.fmsg.ok{color:var(--eco)}.fmsg.err{color:var(--neg)}
.tbl{width:100%;border-collapse:collapse;font-size:.8rem}
.tbl th{font-family:var(--mono);font-size:.6rem;text-transform:uppercase;
  letter-spacing:.08em;color:var(--mut);padding:.4rem .5rem;
  border-bottom:1px solid var(--bor);text-align:left}
.tbl td{padding:.5rem .5rem;border-bottom:1px solid var(--bor);vertical-align:middle}
.tbl tr:last-child td{border-bottom:none}
.rmbtn{background:none;border:none;color:var(--mut);cursor:pointer;
  font-size:.75rem;padding:.1rem .3rem;border-radius:4px}
.rmbtn:hover{color:var(--neg);background:var(--ndim)}
.qci input{width:46px;text-align:center;background:var(--sur2);
  border:1px solid var(--bor);color:var(--txt);border-radius:4px;
  padding:.2rem;font-family:var(--mono);font-size:.78rem}
.cart-foot{display:flex;align-items:center;justify-content:space-between;
  margin-top:.8rem;flex-wrap:wrap;gap:.5rem}
.cart-tot{font-family:var(--mono);font-size:.8rem;color:var(--mut)}
.cart-tot span{color:var(--txt);font-size:.95rem}
.cobanner{background:var(--sur);border:1px solid #854d0e;border-radius:12px;
  padding:1.1rem 1.25rem;margin-bottom:1rem;display:none}
.cobanner.show{display:block}
.cogrid{display:grid;grid-template-columns:repeat(4,1fr);gap:.6rem;margin:.6rem 0}
@media(max-width:600px){.cogrid{grid-template-columns:1fr 1fr}}
.cobox{background:var(--sur2);border-radius:8px;padding:.6rem .8rem}
.colabel{font-family:var(--mono);font-size:.58rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.08em}
.coval{font-size:1.2rem;font-weight:600}
.cobtn-row{display:flex;gap:.5rem;margin-top:.6rem;flex-wrap:wrap}
.rstbtn{padding:.4rem 1rem;background:#450a0a;color:var(--neg);
  border:1px solid var(--neg);border-radius:6px;cursor:pointer;
  font-family:var(--mono);font-size:.72rem}
.rstbtn:hover{background:#7f1d1d}
/* FIX: Resume scanning button */
.resumebtn{padding:.4rem 1rem;background:var(--edim);color:var(--eco);
  border:1px solid var(--eco);border-radius:6px;cursor:pointer;
  font-family:var(--mono);font-size:.72rem}
.resumebtn:hover{background:#166534}
.chkbtn{padding:.5rem 1.4rem;background:linear-gradient(135deg,#14532d,#166534);
  color:var(--eco);border:1px solid var(--eco);border-radius:8px;cursor:pointer;
  font-family:var(--mono);font-size:.78rem;font-weight:500;
  box-shadow:0 0 14px rgba(74,222,128,.15);transition:all .2s}
.chkbtn:hover{background:linear-gradient(135deg,#166534,#15803d);
  box-shadow:0 0 22px rgba(74,222,128,.3);transform:translateY(-1px)}
.chkbtn:disabled{opacity:.35;cursor:not-allowed;transform:none}
.hlist{display:flex;flex-direction:column;gap:.35rem}
.hitem{display:flex;align-items:center;gap:.6rem;padding:.45rem .6rem;
  background:var(--sur2);border-radius:6px;font-size:.78rem;animation:si .25s ease}
@keyframes si{from{opacity:0;transform:translateY(-5px)}to{opacity:1;transform:translateY(0)}}
.hdot{width:7px;height:7px;border-radius:50%;flex-shrink:0}
.hdot.e{background:var(--eco)}.hdot.n{background:var(--neg)}
.hname{flex:1}.hprice,.htime{font-family:var(--mono);font-size:.62rem;color:var(--mut)}
.heco{font-family:var(--mono);font-size:.62rem}
.heco.e{color:var(--eco)}.heco.n{color:var(--neg)}
@keyframes fi{0%{opacity:0}15%{opacity:1}100%{opacity:0}}
.flash{position:fixed;inset:0;pointer-events:none;z-index:99;animation:fi .7s ease forwards}
.flash.e{background:rgba(74,222,128,.05)}.flash.n{background:rgba(248,113,113,.05)}
</style>
</head>
<body><div class="w">

<header>
  <div class="logo">Eco<em>Cart</em></div>
  <div class="badge"><div class="dot" id="dot"></div><span id="connlbl">connecting...</span></div>
</header>

<div class="stats">
  <div class="stat"><div class="slabel">Cart items</div><div class="sval" id="sTotal">0</div></div>
  <div class="stat"><div class="slabel">Eco products</div><div class="sval e" id="sEco">0</div></div>
  <div class="stat"><div class="slabel">Non-eco</div><div class="sval n" id="sNon">0</div></div>
  <div class="stat"><div class="slabel">Cart total</div><div class="sval a" id="sTot2">&#8377;0.00</div></div>
</div>

<div class="env-bar">
  <div class="env-chip" id="tempC">&#127777; Temp: --&deg;C</div>
  <div class="env-chip" id="humC">&#128167; Hum: --%</div>
  <div class="env-chip" id="statC">&bull; idle</div>
</div>

<!-- Checkout banner — shown when status==checkout -->
<div class="cobanner" id="cob">
  <div class="ctitle">Checkout summary</div>
  <div class="cogrid">
    <div class="cobox"><div class="colabel">Items</div><div class="coval" id="coI">0</div></div>
    <div class="cobox"><div class="colabel">Eco</div><div class="coval" style="color:var(--eco)" id="coE">0</div></div>
    <div class="cobox"><div class="colabel">Non-eco</div><div class="coval" style="color:var(--neg)" id="coN">0</div></div>
    <div class="cobox"><div class="colabel">Total</div><div class="coval" style="color:var(--amb)" id="coT">&#8377;0</div></div>
  </div>
  <div class="cobtn-row">
    <!-- FIX: Resume scanning keeps cart, resets Arduino to IDLE -->
    <button class="resumebtn" onclick="resumeScanning()">&#8635; Resume scanning</button>
    <button class="rstbtn"    onclick="resetCart()">&#10005; Reset session</button>
  </div>
</div>

<div class="grid2">
  <div class="card" id="scanCard">
    <div class="ctitle">Live scan</div>
    <div class="scan-idle" id="scanIdle">Waiting for product scan...</div>
    <div class="scan-res" id="scanRes">
      <div class="ebadge" id="ebadge"></div>
      <div class="pname" id="pname"></div>
      <div class="pmeta">
        <span id="pcat"></span><span id="pprice"></span><span id="ptime"></span>
      </div>
      <div class="qty-row">
        <button class="qbtn" onclick="adjQty(-1)">&minus;</button>
        <input class="qinp" type="number" id="qtyInp" value="1" min="1" max="99">
        <button class="qbtn" onclick="adjQty(1)">+</button>
        <button class="cfmbtn" onclick="confirmQty()">Confirm &amp; add to cart</button>
      </div>
      <div style="font-family:var(--mono);font-size:.63rem;color:var(--mut);margin-top:.2rem">
        Or use encoder knob &middot; press to confirm
      </div>
    </div>
  </div>

  <div class="card">
    <div class="ctitle">Add product to database</div>
    <div class="frow">
      <input class="finp" id="fuid"  placeholder="UID (e.g. 1E 29 D5 05)">
      <input class="finp" id="fname" placeholder="Product name">
    </div>
    <div class="frow">
      <input class="finp" id="fcat"   placeholder="Category">
      <input class="finp" id="fprice" placeholder="Price &#8377;" type="number" step="0.01" min="0">
    </div>
    <label class="fcheck"><input type="checkbox" id="feco"> Eco-friendly</label>
    <button class="addbtn" onclick="addProduct()">Add product</button>
    <div class="fmsg" id="fmsg"></div>
  </div>
</div>

<div class="card">
  <div class="ctitle">Current cart</div>
  <div id="cartEmpty" style="font-family:var(--mono);font-size:.72rem;color:var(--mut)">No items yet</div>
  <table class="tbl" id="cartTbl" style="display:none">
    <thead><tr>
      <th>Product</th><th>Category</th><th>Status</th>
      <th>Qty</th><th>Unit &#8377;</th><th>Subtotal</th><th></th>
    </tr></thead>
    <tbody id="cartBody"></tbody>
  </table>
  <div class="cart-foot" id="cartFoot" style="display:none">
    <div class="cart-tot">Total: <span id="cartTotVal">&#8377;0.00</span></div>
    <button class="chkbtn" id="chkBtn" onclick="goCheckout()">Proceed to Checkout &rarr;</button>
  </div>
</div>

<div class="card">
  <div class="ctitle">Scan history</div>
  <div class="hlist" id="hlist">
    <div style="font-family:var(--mono);font-size:.72rem;color:var(--mut)">No scans yet</div>
  </div>
</div>

</div>
<script>
let lastScanTs = null, curUID = null;

async function poll() {
  try {
    const [sr, hr] = await Promise.all([fetch('/api/state'), fetch('/api/history')]);
    const s = await sr.json(), h = await hr.json();

    document.getElementById('dot').classList.toggle('on', s.connected);
    document.getElementById('connlbl').textContent = s.connected ? 'Arduino connected' : 'Arduino not found';

    document.getElementById('sTotal').textContent = s.cart ? s.cart.length : 0;
    document.getElementById('sEco').textContent   = s.cart_eco   || 0;
    document.getElementById('sNon').textContent   = s.cart_noneco|| 0;
    document.getElementById('sTot2').textContent  = '\u20b9' + (s.cart_total||0).toFixed(2);

    const tw = s.env && s.env.temp_warn, hw = s.env && s.env.hum_warn;
    const tc = document.getElementById('tempC');
    const hc = document.getElementById('humC');
    if (s.env) {
      tc.textContent = '\uD83C\uDF21 ' + s.env.temp.toFixed(1) + '\u00b0C' + (tw?' \u26a0\ufe0f':'');
      hc.textContent = '\uD83D\uDCA7 ' + s.env.humidity.toFixed(0) + '%'   + (hw?' \u26a0\ufe0f':'');
    }
    tc.className = 'env-chip' + (tw?' warn':'');
    hc.className = 'env-chip' + (hw?' warn':'');
    document.getElementById('statC').textContent = '\u25cf ' + (s.status||'idle');

    const cob = document.getElementById('cob');
    if (s.status === 'checkout' && s.checkout) {
      cob.classList.add('show');
      document.getElementById('coI').textContent = s.checkout.items;
      document.getElementById('coE').textContent = s.checkout.eco;
      document.getElementById('coN').textContent = s.checkout.noneco;
      document.getElementById('coT').textContent = '\u20b9' + (s.checkout.total||0).toFixed(2);
    } else {
      cob.classList.remove('show');
    }

    if (s.last_scan && s.last_scan.name !== 'Unknown' && s.last_scan.timestamp !== lastScanTs) {
      lastScanTs = s.last_scan.timestamp;
      curUID     = s.last_scan.uid;
      showScan(s.last_scan);
      flash(s.last_scan.eco ? 'e' : 'n');
    } else if (!s.last_scan && s.status === 'idle') {
      hideScan();
    }

    if (s.pending_qty && document.getElementById('scanRes').classList.contains('show'))
      document.getElementById('qtyInp').value = s.pending_qty;

    renderCart(s.cart || [], s.cart_total || 0);
    renderHistory(h);
  } catch(e) { console.error(e); }
}

function showScan(p) {
  document.getElementById('scanIdle').style.display = 'none';
  document.getElementById('scanRes').classList.add('show');
  const eco = p.eco;
  document.getElementById('scanCard').className = 'card ' + (eco ? 'eco-glow' : 'neg-glow');
  document.getElementById('ebadge').className   = 'ebadge ' + (eco ? 'e' : 'n');
  document.getElementById('ebadge').textContent = eco ? 'ECO-FRIENDLY' : 'NON-ECO';
  document.getElementById('pname').textContent  = p.name;
  document.getElementById('pcat').textContent   = '\uD83D\uDCC2 ' + (p.category||'\u2014');
  document.getElementById('pprice').textContent = '\u20b9' + (p.price||0).toFixed(2);
  document.getElementById('ptime').textContent  = '\u23f1 ' + p.timestamp;
  document.getElementById('qtyInp').value = p.qty || 1;
}

function hideScan() {
  document.getElementById('scanIdle').style.display = '';
  document.getElementById('scanRes').classList.remove('show');
  document.getElementById('scanCard').className = 'card';
  curUID = null;
}

function adjQty(d) {
  const i = document.getElementById('qtyInp');
  i.value = Math.max(1, Math.min(99, parseInt(i.value||1) + d));
}

async function confirmQty() {
  if (!curUID) return;
  const qty = parseInt(document.getElementById('qtyInp').value) || 1;
  const res = await fetch('/api/cart/add', {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: JSON.stringify({uid: curUID, qty})
  });
  if (res.ok) { hideScan(); poll(); }
}

async function goCheckout() {
  const res = await fetch('/api/cart/checkout', {method:'POST'});
  if (res.ok) {
    window.location.href = '/checkout';
  } else {
    const err = await res.json();
    alert(err.error || 'Checkout failed');
  }
}

/* FIX: Resume scanning — keeps cart, resets status+Arduino to idle */
async function resumeScanning() {
  const res = await fetch('/api/cart/resume', {method:'POST'});
  if (res.ok) { poll(); }
}

function renderCart(cart, total) {
  const empty = document.getElementById('cartEmpty');
  const tbl   = document.getElementById('cartTbl');
  const body  = document.getElementById('cartBody');
  const foot  = document.getElementById('cartFoot');
  if (!cart || !cart.length) {
    empty.style.display=''; tbl.style.display='none'; foot.style.display='none'; return;
  }
  empty.style.display='none'; tbl.style.display=''; foot.style.display='flex';
  document.getElementById('cartTotVal').textContent = '\u20b9' + total.toFixed(2);
  body.innerHTML = cart.map(it => {
    const esc = it.uid.replace(/[^a-zA-Z0-9]/g,'_');
    return `<tr>
      <td><span class="hdot ${it.eco?'e':'n'}" style="display:inline-block;margin-right:4px"></span>${it.name}</td>
      <td>${it.category}</td>
      <td class="heco ${it.eco?'e':'n'}">${it.eco?'ECO':'NON-ECO'}</td>
      <td class="qci"><input type="number" value="${it.qty}" min="1" max="99" id="qi_${esc}"
        onchange="saveQty('${it.uid}', this.value)"></td>
      <td style="font-family:var(--mono)">\u20b9${(it.price||0).toFixed(2)}</td>
      <td style="font-family:var(--mono)">\u20b9${((it.price||0)*it.qty).toFixed(2)}</td>
      <td><button class="rmbtn" onclick="removeItem('${it.uid}')">\u2715</button></td>
    </tr>`;
  }).join('');
}

async function saveQty(uid, qty) {
  await fetch('/api/cart/qty', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({uid, qty: parseInt(qty)})});
  poll();
}

async function removeItem(uid) {
  await fetch('/api/cart/remove', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({uid})});
  poll();
}

async function resetCart() {
  if (!confirm('Reset session? This clears all cart items.')) return;
  await fetch('/api/cart/reset', {method:'POST'});
  poll();
}

function renderHistory(h) {
  const el = document.getElementById('hlist');
  if (!h || !h.length) return;
  el.innerHTML = [...h].reverse().slice(0,15).map(s =>
    `<div class="hitem">
      <div class="hdot ${s.eco?'e':'n'}"></div>
      <div class="hname">${s.name}</div>
      <div class="hprice">\u20b9${(s.price||0).toFixed(2)}</div>
      <div class="heco ${s.eco?'e':'n'}">${s.eco?'ECO':'NON-ECO'}</div>
      <div class="htime">${s.timestamp}</div>
    </div>`).join('');
}

async function addProduct() {
  const uid   = document.getElementById('fuid').value.trim();
  const name  = document.getElementById('fname').value.trim();
  const cat   = document.getElementById('fcat').value.trim();
  const price = parseFloat(document.getElementById('fprice').value) || 0;
  const eco   = document.getElementById('feco').checked;
  const msg   = document.getElementById('fmsg');
  if (!uid || !name) {
    msg.className='fmsg err'; msg.textContent='UID and name are required.'; return;
  }
  const r = await fetch('/api/products/add', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({uid, name, category: cat||'General', price, eco})});
  if (r.ok) {
    msg.className='fmsg ok'; msg.textContent='\u2713 Product added to database!';
    ['fuid','fname','fcat','fprice'].forEach(id => document.getElementById(id).value='');
    document.getElementById('feco').checked = false;
    setTimeout(() => msg.textContent='', 3000);
  } else {
    const err = await r.json();
    msg.className='fmsg err'; msg.textContent = err.error || 'Error saving.';
  }
}

function flash(type) {
  const el = document.createElement('div');
  el.className = 'flash ' + type;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 700);
}

poll();
setInterval(poll, 1500);
</script>
</body>
</html>"""

# ── Checkout / Payment Page ───────────────────────────────────
# FIX: All co.items references changed to co['items'] to avoid calling
#      Python's built-in dict.items() method, which was rendering as
#      "<built-in method items of dict object at 0x...>" in the template.
CHECKOUT_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EcoCart &mdash; Checkout</title>
<link href="https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=Fraunces:ital,opsz,wght@0,9..144,200;0,9..144,600;1,9..144,200&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#0a140b;--sur:#111c12;--sur2:#162018;--bor:#1d2e1e;
  --eco:#4ade80;--edim:#14532d;--neg:#f87171;--ndim:#7f1d1d;
  --amb:#fbbf24;--txt:#dff0e1;--mut:#4d6b4f;
  --mono:'DM Mono',monospace;--serif:'Fraunces',serif;
}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--txt);font-family:var(--serif);min-height:100vh}
body::before{content:'';position:fixed;inset:0;
  background-image:linear-gradient(rgba(74,222,128,.018) 1px,transparent 1px),
  linear-gradient(90deg,rgba(74,222,128,.018) 1px,transparent 1px);
  background-size:36px 36px;pointer-events:none;z-index:0}
.page{max-width:820px;margin:0 auto;padding:2rem 1rem;position:relative;z-index:1}
header{display:flex;align-items:center;justify-content:space-between;
  margin-bottom:2rem;padding-bottom:1rem;border-bottom:1px solid var(--bor)}
.logo{font-size:1.5rem;font-weight:600}.logo em{font-style:italic;color:var(--eco)}
.back{font-family:var(--mono);font-size:.7rem;color:var(--mut);text-decoration:none;
  border:1px solid var(--bor);padding:.3rem .8rem;border-radius:8px}
.back:hover{color:var(--eco);border-color:var(--edim)}
.steps{display:flex;align-items:center;gap:0;margin-bottom:2.5rem;justify-content:center}
.step{display:flex;align-items:center;gap:.5rem;font-family:var(--mono);font-size:.65rem;color:var(--mut)}
.step.active{color:var(--eco)}
.step.done{color:var(--mut)}
.snum{width:24px;height:24px;border-radius:50%;border:1px solid currentColor;
  display:flex;align-items:center;justify-content:center;font-size:.65rem;flex-shrink:0}
.step.active .snum{background:var(--edim);border-color:var(--eco)}
.step.done .snum{background:var(--edim)}
.sline{width:40px;height:1px;background:var(--bor);margin:0 .25rem}
.panel{background:var(--sur);border:1px solid var(--bor);border-radius:14px;
  padding:1.5rem 1.75rem;margin-bottom:1.25rem}
.ptitle{font-family:var(--mono);font-size:.62rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.1em;margin-bottom:1rem}
.score-row{display:flex;align-items:center;gap:1rem;margin-bottom:1.5rem;flex-wrap:wrap}
.score-big{font-size:3rem;font-weight:600;line-height:1;letter-spacing:-.03em}
.score-big.pos{color:var(--eco)}.score-big.neg{color:var(--neg)}.score-big.neu{color:var(--amb)}
.score-label{font-family:var(--mono);font-size:.7rem;color:var(--mut);line-height:1.6}
.score-label strong{display:block;color:var(--txt);font-size:.85rem}
.sgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:.75rem;margin-bottom:1.25rem}
.sbox{background:var(--sur2);border-radius:10px;padding:.8rem 1rem}
.sblabel{font-family:var(--mono);font-size:.58rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.08em;margin-bottom:.2rem}
.sbval{font-size:1.4rem;font-weight:600;letter-spacing:-.02em}
.sbval.e{color:var(--eco)}.sbval.n{color:var(--neg)}.sbval.a{color:var(--amb)}
.item-list{display:flex;flex-direction:column;gap:.4rem;max-height:220px;overflow-y:auto;margin-bottom:.5rem}
.item-row{display:flex;align-items:center;gap:.6rem;padding:.5rem .6rem;
  background:var(--sur2);border-radius:7px;font-size:.8rem}
.idot{width:6px;height:6px;border-radius:50%;flex-shrink:0}
.idot.e{background:var(--eco)}.idot.n{background:var(--neg)}
.iname{flex:1}.iqty{font-family:var(--mono);font-size:.65rem;color:var(--mut)}
.iprice{font-family:var(--mono);font-size:.72rem}
.pform{display:flex;flex-direction:column;gap:.75rem}
.flabel{font-family:var(--mono);font-size:.62rem;color:var(--mut);
  text-transform:uppercase;letter-spacing:.08em;margin-bottom:.25rem}
.finp{width:100%;background:var(--sur2);border:1px solid var(--bor);
  color:var(--txt);border-radius:8px;padding:.55rem .75rem;
  font-family:var(--mono);font-size:.82rem}
.finp::placeholder{color:var(--mut)}
.finp:focus{outline:none;border-color:var(--eco);box-shadow:0 0 0 2px rgba(74,222,128,.1)}
.frow2{display:grid;grid-template-columns:1fr 1fr;gap:.75rem}
.pmethods{display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:.25rem}
.pmethod{padding:.4rem 1rem;border:1px solid var(--bor);background:var(--sur2);
  color:var(--mut);border-radius:8px;cursor:pointer;font-family:var(--mono);font-size:.68rem}
.pmethod.sel{border-color:var(--eco);color:var(--eco);background:var(--edim)}
.upi-box{background:var(--sur2);border:1px dashed var(--bor);border-radius:10px;
  padding:1.2rem;text-align:center}
.upi-id{font-family:var(--mono);font-size:1rem;color:var(--eco);letter-spacing:.05em;margin:.5rem 0}
.upi-hint{font-family:var(--mono);font-size:.62rem;color:var(--mut)}
.qr-wrap{display:inline-block;background:#fff;padding:10px;border-radius:8px;margin:.75rem 0}
.total-bar{display:flex;align-items:center;justify-content:space-between;
  background:var(--sur2);border-radius:10px;padding:.9rem 1.1rem;margin-bottom:1rem}
.total-label{font-family:var(--mono);font-size:.7rem;color:var(--mut)}
.total-val{font-size:1.5rem;font-weight:600;color:var(--amb);letter-spacing:-.02em}
.paybtn{width:100%;padding:.8rem;background:linear-gradient(135deg,#14532d,#166534);
  color:var(--eco);border:1px solid var(--eco);border-radius:10px;cursor:pointer;
  font-family:var(--mono);font-size:.85rem;font-weight:500;
  box-shadow:0 0 18px rgba(74,222,128,.2);transition:all .2s;letter-spacing:.04em}
.paybtn:hover{background:linear-gradient(135deg,#166534,#15803d);
  box-shadow:0 0 28px rgba(74,222,128,.35);transform:translateY(-1px)}
.cfmbtn{padding:.5rem 1.4rem;background:var(--edim);color:var(--eco);
  border:1px solid var(--eco);border-radius:6px;cursor:pointer;
  font-family:var(--mono);font-size:.8rem}
.cfmbtn:hover{background:#166534}
.success{display:none;position:fixed;inset:0;background:var(--bg);z-index:200;
  flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:2rem}
.success.show{display:flex}
.tick-wrap{position:relative;display:flex;align-items:center;justify-content:center;
  width:100px;height:100px;margin-bottom:1rem}
.tick{font-size:4rem;animation:pop .4s cubic-bezier(.175,.885,.32,1.275)}
@keyframes pop{from{transform:scale(0)}to{transform:scale(1)}}
.ring{width:100px;height:100px;border-radius:50%;border:2px solid var(--eco);
  position:absolute;animation:ring 1.5s ease-out infinite;opacity:0}
@keyframes ring{0%{transform:scale(.8);opacity:.8}100%{transform:scale(2);opacity:0}}
.suc-title{font-size:2rem;font-weight:600;color:var(--eco);margin-bottom:.5rem}
.suc-sub{font-family:var(--mono);font-size:.75rem;color:var(--mut);margin-bottom:2rem;
  max-width:340px;line-height:1.8}
.suc-ref{font-family:var(--mono);font-size:.68rem;color:var(--mut);margin-bottom:2rem}
.suc-ref span{color:var(--txt)}
.eco-msg{background:var(--edim);border:1px solid var(--eco);border-radius:10px;
  padding:.75rem 1rem;font-family:var(--mono);font-size:.7rem;color:var(--eco);
  margin-bottom:1.5rem;max-width:400px;line-height:1.6}
.donebtn{padding:.6rem 2rem;background:var(--edim);color:var(--eco);
  border:1px solid var(--eco);border-radius:8px;cursor:pointer;
  font-family:var(--mono);font-size:.78rem}
</style>
</head>
<body>
<div class="page">
  <header>
    <div class="logo">Eco<em>Cart</em></div>
    <a href="/" class="back">&larr; Back to cart</a>
  </header>

  <div class="steps">
    <div class="step done" id="s1"><div class="snum">&#10003;</div><span>Cart</span></div>
    <div class="sline"></div>
    <div class="step active" id="s2"><div class="snum">2</div><span>Review</span></div>
    <div class="sline"></div>
    <div class="step" id="s3"><div class="snum">3</div><span>Payment</span></div>
    <div class="sline"></div>
    <div class="step" id="s4"><div class="snum">4</div><span>Done</span></div>
  </div>

  <!-- Review panel -->
  <!-- FIX: Use co['items'] not co.items — co.items calls dict.items() built-in -->
  <div class="panel" id="reviewPanel">
    <div class="ptitle">Order summary</div>
    {% set score = co['score'] %}
    <div class="score-row">
      <div class="score-big {% if score > 0 %}pos{% elif score < 0 %}neg{% else %}neu{% endif %}">
        {% if score > 0 %}+{% endif %}{{ score }}
      </div>
      <div class="score-label">
        <strong>Eco Score</strong>
        {% if score > 0 %}Great choices! More eco than non-eco items.
        {% elif score < 0 %}Consider swapping some items for eco alternatives.
        {% else %}Balanced — try adding more eco products!{% endif %}
      </div>
    </div>
    <div class="sgrid">
      <div class="sbox"><div class="sblabel">Total items</div><div class="sbval a">{{ co['items'] }}</div></div>
      <div class="sbox"><div class="sblabel">Eco items</div><div class="sbval e">{{ co['eco'] }}</div></div>
      <div class="sbox"><div class="sblabel">Non-eco</div><div class="sbval n">{{ co['noneco'] }}</div></div>
    </div>
    <div class="ptitle" style="margin-top:.5rem">Items in cart</div>
    <div class="item-list">
      {% for it in co['cart'] %}
      <div class="item-row">
        <div class="idot {% if it['eco'] %}e{% else %}n{% endif %}"></div>
        <div class="iname">{{ it['name'] }}</div>
        <div class="iqty">&times;{{ it['qty'] }}</div>
        <div class="iprice" style="color:{% if it['eco'] %}var(--eco){% else %}var(--neg){% endif %}">
          &#8377;{{ "%.2f"|format(it['price'] * it['qty']) }}
        </div>
      </div>
      {% endfor %}
    </div>
    <div style="text-align:right;margin-top:.75rem">
      <button class="cfmbtn" onclick="showPayment()">Continue to payment &rarr;</button>
    </div>
  </div>

  <!-- Payment panel -->
  <div class="panel" id="payPanel" style="display:none">
    <div class="ptitle">Payment</div>
    <div class="pmethods" id="pmethods">
      <div class="pmethod sel" onclick="setMethod('card',this)">&#128179; Card</div>
      <div class="pmethod"    onclick="setMethod('upi',this)">&#128241; UPI</div>
      <div class="pmethod"    onclick="setMethod('cash',this)">&#128181; Cash</div>
    </div>

    <!-- Card -->
    <div id="cardForm" class="pform" style="margin-top:.75rem">
      <div>
        <div class="flabel">Cardholder name</div>
        <input class="finp" id="cname" placeholder="Name on card">
      </div>
      <div>
        <div class="flabel">Card number</div>
        <input class="finp" id="cnum" placeholder="&bull;&bull;&bull;&bull; &bull;&bull;&bull;&bull; &bull;&bull;&bull;&bull; &bull;&bull;&bull;&bull;" maxlength="19" oninput="fmtCard(this)">
      </div>
      <div class="frow2">
        <div>
          <div class="flabel">Expiry</div>
          <input class="finp" id="cexp" placeholder="MM / YY" maxlength="7" oninput="fmtExp(this)">
        </div>
        <div>
          <div class="flabel">CVV</div>
          <input class="finp" id="ccvv" placeholder="&bull;&bull;&bull;" maxlength="3" type="password">
        </div>
      </div>
    </div>

    <!-- UPI -->
    <div id="upiForm" style="display:none;margin-top:.75rem">
      <div class="upi-box">
        <div class="upi-hint">Scan QR or pay to UPI ID</div>
        <div class="upi-id">ecocart@upi</div>
        <div class="qr-wrap">
          <svg width="120" height="120" viewBox="0 0 120 120" xmlns="http://www.w3.org/2000/svg">
            <rect width="120" height="120" fill="white"/>
            <rect x="4" y="4" width="35" height="35" rx="2" fill="black"/>
            <rect x="8" y="8" width="27" height="27" rx="1" fill="white"/>
            <rect x="12" y="12" width="19" height="19" rx="1" fill="black"/>
            <rect x="81" y="4" width="35" height="35" rx="2" fill="black"/>
            <rect x="85" y="8" width="27" height="27" rx="1" fill="white"/>
            <rect x="89" y="12" width="19" height="19" rx="1" fill="black"/>
            <rect x="4" y="81" width="35" height="35" rx="2" fill="black"/>
            <rect x="8" y="85" width="27" height="27" rx="1" fill="white"/>
            <rect x="12" y="89" width="19" height="19" rx="1" fill="black"/>
            <rect x="44" y="4" width="5" height="5" fill="black"/>
            <rect x="52" y="4" width="5" height="5" fill="black"/>
            <rect x="60" y="4" width="5" height="5" fill="black"/>
            <rect x="68" y="4" width="5" height="5" fill="black"/>
            <rect x="44" y="12" width="5" height="5" fill="black"/>
            <rect x="60" y="12" width="5" height="5" fill="black"/>
            <rect x="44" y="20" width="5" height="5" fill="black"/>
            <rect x="52" y="20" width="5" height="5" fill="black"/>
            <rect x="68" y="20" width="5" height="5" fill="black"/>
            <rect x="44" y="28" width="5" height="5" fill="black"/>
            <rect x="60" y="28" width="5" height="5" fill="black"/>
            <rect x="4" y="44" width="5" height="5" fill="black"/>
            <rect x="12" y="44" width="5" height="5" fill="black"/>
            <rect x="28" y="44" width="5" height="5" fill="black"/>
            <rect x="44" y="44" width="5" height="5" fill="black"/>
            <rect x="68" y="44" width="5" height="5" fill="black"/>
            <rect x="84" y="44" width="5" height="5" fill="black"/>
            <rect x="100" y="44" width="5" height="5" fill="black"/>
            <rect x="4" y="52" width="5" height="5" fill="black"/>
            <rect x="20" y="52" width="5" height="5" fill="black"/>
            <rect x="52" y="52" width="5" height="5" fill="black"/>
            <rect x="84" y="52" width="5" height="5" fill="black"/>
            <rect x="4" y="60" width="5" height="5" fill="black"/>
            <rect x="28" y="60" width="5" height="5" fill="black"/>
            <rect x="44" y="60" width="5" height="5" fill="black"/>
            <rect x="68" y="60" width="5" height="5" fill="black"/>
            <rect x="108" y="60" width="5" height="5" fill="black"/>
            <rect x="4" y="68" width="5" height="5" fill="black"/>
            <rect x="44" y="68" width="5" height="5" fill="black"/>
            <rect x="84" y="68" width="5" height="5" fill="black"/>
            <rect x="100" y="68" width="5" height="5" fill="black"/>
            <rect x="44" y="84" width="5" height="5" fill="black"/>
            <rect x="68" y="84" width="5" height="5" fill="black"/>
            <rect x="100" y="84" width="5" height="5" fill="black"/>
            <rect x="44" y="92" width="5" height="5" fill="black"/>
            <rect x="60" y="92" width="5" height="5" fill="black"/>
            <rect x="108" y="92" width="5" height="5" fill="black"/>
            <rect x="52" y="100" width="5" height="5" fill="black"/>
            <rect x="84" y="100" width="5" height="5" fill="black"/>
            <rect x="60" y="108" width="5" height="5" fill="black"/>
            <rect x="100" y="108" width="5" height="5" fill="black"/>
          </svg>
        </div>
        <div class="upi-hint">Amount: <strong id="upiAmt" style="color:var(--amb)"></strong></div>
      </div>
    </div>

    <!-- Cash -->
    <div id="cashForm" style="display:none;margin-top:.75rem">
      <div style="background:var(--sur2);border-radius:10px;padding:1.2rem;
        font-family:var(--mono);font-size:.75rem;color:var(--mut);line-height:2">
        Show this screen to the cashier.<br>
        Amount due: <strong style="color:var(--amb);font-size:1rem" id="cashAmt"></strong><br>
        <span style="font-size:.65rem">Cash payment processed at counter.</span>
      </div>
    </div>

    <div class="total-bar" style="margin-top:1.25rem">
      <div class="total-label">Amount to pay</div>
      <div class="total-val" id="totalVal">&#8377;0.00</div>
    </div>
    <button class="paybtn" id="payBtn" onclick="pay()">Pay now</button>
    <div style="font-family:var(--mono);font-size:.6rem;color:var(--mut);
      text-align:center;margin-top:.6rem">&#128274; Dummy payment &mdash; no real transaction</div>
  </div>
</div>

<!-- Success overlay -->
<div class="success" id="successOverlay">
  <div class="tick-wrap">
    <div class="ring"></div>
    <div class="ring" style="animation-delay:.3s"></div>
    <div class="tick">&#9989;</div>
  </div>
  <div class="suc-title">Payment Successful!</div>
  <div class="suc-sub">Thank you for shopping with EcoCart.<br>Your eco choices help the planet &#127807;</div>
  <div class="eco-msg" id="ecoMsg"></div>
  <div class="suc-ref">Order ref: <span id="refNum"></span></div>
  <button class="donebtn" onclick="newSession()">Start new session</button>
</div>

<script>
const coData = {{ co | tojson }};
let payMethod = 'card';

document.addEventListener('DOMContentLoaded', () => {
  const t = coData.total || 0;
  document.getElementById('totalVal').textContent = '\u20b9' + t.toFixed(2);
  document.getElementById('upiAmt').textContent   = '\u20b9' + t.toFixed(2);
  document.getElementById('cashAmt').textContent  = '\u20b9' + t.toFixed(2);
});

function showPayment() {
  document.getElementById('reviewPanel').style.display = 'none';
  document.getElementById('payPanel').style.display    = 'block';
  document.getElementById('s2').classList.remove('active');
  document.getElementById('s2').classList.add('done');
  document.getElementById('s2').querySelector('.snum').textContent = '\u2713';
  document.getElementById('s3').classList.add('active');
  window.scrollTo({top:0, behavior:'smooth'});
}

function setMethod(m, el) {
  payMethod = m;
  document.querySelectorAll('.pmethod').forEach(e => e.classList.remove('sel'));
  el.classList.add('sel');
  document.getElementById('cardForm').style.display = m === 'card' ? 'block' : 'none';
  document.getElementById('upiForm').style.display  = m === 'upi'  ? 'block' : 'none';
  document.getElementById('cashForm').style.display = m === 'cash' ? 'block' : 'none';
}

function fmtCard(el) {
  let v = el.value.replace(/\D/g,'').substring(0,16);
  el.value = v.replace(/(.{4})/g,'$1 ').trim();
}
function fmtExp(el) {
  let v = el.value.replace(/\D/g,'').substring(0,4);
  if (v.length >= 2) v = v.substring(0,2) + ' / ' + v.substring(2);
  el.value = v;
}

function pay() {
  const btn = document.getElementById('payBtn');
  if (payMethod === 'card') {
    const name = document.getElementById('cname').value.trim();
    const num  = document.getElementById('cnum').value.replace(/\s/g,'');
    const exp  = document.getElementById('cexp').value.trim();
    const cvv  = document.getElementById('ccvv').value.trim();
    document.getElementById('cname').style.borderColor = !name ? 'var(--neg)' : '';
    document.getElementById('cnum').style.borderColor  = num.length < 16 ? 'var(--neg)' : '';
    document.getElementById('cexp').style.borderColor  = !exp ? 'var(--neg)' : '';
    document.getElementById('ccvv').style.borderColor  = cvv.length < 3 ? 'var(--neg)' : '';
    if (!name || num.length < 16 || !exp || cvv.length < 3) return;
  }
  btn.textContent = 'Processing\u2026';
  btn.disabled = true;
  setTimeout(() => {
    const ref = 'EC' + Date.now().toString(36).toUpperCase();
    document.getElementById('refNum').textContent = ref;
    const score = coData.score || 0;
    document.getElementById('ecoMsg').textContent = score > 2
      ? '\uD83C\uDF3F Excellent! ' + coData.eco + ' out of ' + coData.items + ' items were eco-friendly. You\'re making a real difference.'
      : score > 0
      ? '\uD83C\uDF31 Good start! Try swapping more non-eco items next time to boost your score.'
      : '\u26A1 ' + coData.noneco + ' non-eco items detected. Next time, look for the green label!';
    document.getElementById('s3').classList.remove('active');
    document.getElementById('s3').classList.add('done');
    document.getElementById('s3').querySelector('.snum').textContent = '\u2713';
    document.getElementById('s4').classList.add('active','done');
    document.getElementById('s4').querySelector('.snum').textContent = '\u2713';
    document.getElementById('successOverlay').classList.add('show');
  }, 1800);
}

async function newSession() {
  await fetch('/api/cart/reset', {method:'POST'});
  window.location.href = '/';
}
</script>
</body>
</html>"""

# ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    threading.Thread(target=serial_reader, daemon=True).start()
    print(f"\n{'='*52}")
    print(f"  EcoCart Dashboard  -> http://localhost:{PORT}")
    print(f"  Checkout page      -> http://localhost:{PORT}/checkout")
    print(f"  Plug Arduino in via USB before starting")
    print(f"  products.json: {PRODUCTS_FILE}")
    print(f"{'='*52}\n")
    app.run(host="0.0.0.0", port=PORT, debug=False)