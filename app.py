import re
import json
import os
import logging
import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# Duplicate alert rokhnyasathi
processed_events = set()

# ==========================================
# SYMBOL MAPPING (Vela -> Exness MT5)
# ==========================================
SYMBOL_MAP = {
    "MNQ": "USTEC",     # CME:MNQ1! -> Exness USTEC
    "NQ": "USTEC",      # NQ1! -> Exness USTEC
    "NAS100": "USTEC",
    "US100": "USTEC",
    "XAUUSD": "XAUUSD", # Gold -> Exness XAUUSD
    "GC": "XAUUSD",     # COMEX:GC1! -> Exness XAUUSD
}

# Exness account cent (XAUUSDc / USTECc) asel tar env var madhe suffix tak (e.g. "c" kiva "m")
SYMBOL_SUFFIX = os.environ.get("SYMBOL_SUFFIX", "")

# metatraderapi.net credentials (seat ghetlyavar Render Environment Variables madhe tak)
MT_API_KEY = os.environ.get("MT_API_KEY", "")
MT_ACCOUNT_ID = os.environ.get("MT_ACCOUNT_ID", "")
MT_BASE_URL = "https://api.metatraderapi.net"

def map_symbol(raw_ticker):
    if not raw_ticker:
        return None
    upper = raw_ticker.upper()
    for key, exness_sym in SYMBOL_MAP.items():
        if key in upper:
            return f"{exness_sym}{SYMBOL_SUFFIX}"
    return raw_ticker

@app.route('/', methods=['GET'])
def home():
    return "Vela -> Exness Market Order Bridge Running!", 200

@app.route('/webhook', methods=['POST'])
def webhook():
    raw_data = request.get_data(as_text=True)
    logging.info(f"RAW ALERT RECEIVED: {raw_data}")

    # Extra text kadhun fakt {...} madhla JSON extract karne
    match = re.search(r'\{.*\}', raw_data, re.DOTALL)
    if not match:
        logging.warning("No JSON found in alert")
        return jsonify({"status": "error", "message": "No JSON found"}), 400

    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as e:
        logging.error(f"JSON Parse Error: {e}")
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    event_id = data.get("event_id")
    if event_id:
        if event_id in processed_events:
            logging.info(f"Duplicate event ignored: {event_id}")
            return jsonify({"status": "ignored", "reason": "duplicate"}), 200
        processed_events.add(event_id)

    event = data.get("event")
    side = data.get("side", "").lower()   # "long" kiva "short"
    raw_ticker = data.get("ticker", "")
    trade_id = data.get("trade_id", "")

    # 1. Ticker map karne (e.g. CME:MNQ1! -> USTEC)
    exness_symbol = map_symbol(raw_ticker)

    if event == "entry":
        try:
            entry_price = float(data.get("entry"))
            sl_price = float(data.get("sl"))
            # tp1 vapraycha (hava asel tar tp2/tp3 karu shaktos)
            tp_price = float(data.get("tp1")) if data.get("tp1") else None
        except (TypeError, ValueError) as e:
            logging.error(f"Price conversion error: {e}")
            return jsonify({"status": "error", "message": "Invalid prices"}), 400

        # ==========================================
        # DISTANCE / BUFFER CALCULATION (Points madhe)
        # ==========================================
        sl_distance = round(abs(entry_price - sl_price), 2)
        tp_distance = round(abs(tp_price - entry_price), 2) if tp_price else None

        order_type = "BUY" if side == "long" else "SELL"

        logging.info(
            f"MARKET ORDER READY | {trade_id} | {order_type} {exness_symbol} "
            f"(from {raw_ticker}) | SL Buffer: {sl_distance} pts | TP Buffer: {tp_distance} pts"
        )

        # Seat ghetlyavar ithe metatraderapi.net cha live quote gheun:
        # BUY sathi:  live_sl = live_ask - sl_distance | live_tp = live_ask + tp_distance
        # SELL sathi: live_sl = live_bid + sl_distance | live_tp = live_bid - tp_distance

        return jsonify({
            "status": "success",
            "action": "market_order",
            "symbol": exness_symbol,
            "side": order_type,
            "sl_distance": sl_distance,
            "tp_distance": tp_distance
        }), 200

    elif event == "be":
        logging.info(f"MOVE TO BE | {trade_id} | Symbol: {exness_symbol} (SL -> Open Entry Price)")
        # Live execution chalu kelyavar: open position cha SL = position chi openPrice set hoil
        return jsonify({"status": "success", "action": "move_to_be", "symbol": exness_symbol}), 200

    elif event == "sl":
        reason = data.get("reason")
        logging.info(f"SL / EXIT | {trade_id} | Symbol: {exness_symbol} | Reason: {reason}")
        return jsonify({"status": "success", "action": "sl_event", "symbol": exness_symbol}), 200

    else:
        logging.info(f"OTHER EVENT: {data}")
        return jsonify({"status": "success", "received_event": event}), 200

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 10000))
    app.run(host='0.0.0.0', port=port)
