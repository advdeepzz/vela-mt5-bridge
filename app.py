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
    "USTEC": "USTEC",   # IC:USTEC -> Exness USTEC
    "XAUUSD": "XAUUSD", # Gold -> Exness XAUUSD
    "GC": "XAUUSD",     # COMEX:GC1! -> Exness XAUUSD
}

# Environment Variables (Render Dashboard)
SYMBOL_SUFFIX = os.environ.get("SYMBOL_SUFFIX", "")
MT_API_KEY = os.environ.get("MT_API_KEY", "")
MT_ACCOUNT_ID = os.environ.get("MT_ACCOUNT_ID", "")
DEFAULT_LOT = float(os.environ.get("LOT_SIZE", "0.01"))

# Symbol-wise Lot Size (Bhavishyat Render Env Var madhun pan badalta yeil)
SYMBOL_LOTS = {
    "USTEC": float(os.environ.get("USTEC_LOT", "0.05")),
    "XAUUSD": float(os.environ.get("XAUUSD_LOT", "0.01")),
}

MT_BASE_URL = "https://api.metatraderapi.net"

def map_symbol(raw_ticker):
    if not raw_ticker:
        return None
    upper = raw_ticker.upper()
    for key, exness_sym in SYMBOL_MAP.items():
        if key in upper:
            return f"{exness_sym}{SYMBOL_SUFFIX}"
    return raw_ticker

def get_lot_size(exness_symbol, data):
    # Jar TradingView alert madhun qty/lot yet asel tar te, nahitar symbol nusar lot
    for base_sym, lot in SYMBOL_LOTS.items():
        if exness_symbol and exness_symbol.upper().startswith(base_sym):
            return lot
    return float(data.get("qty", data.get("lot", DEFAULT_LOT)))

def mt_headers():
    return {
        "auth-token": MT_API_KEY,
        "Content-Type": "application/json"
    }

def get_live_price(symbol):
    url = f"{MT_BASE_URL}/users/current/accounts/{MT_ACCOUNT_ID}/symbols/{symbol}/current-price"
    try:
        res = requests.get(url, headers=mt_headers(), timeout=10)
        if res.status_code == 200:
            return res.json()
        logging.error(f"Price fetch failed ({res.status_code}): {res.text}")
    except Exception as e:
        logging.error(f"Price fetch exception: {e}")
    return None

def place_market_order(symbol, order_type, volume, sl=None, tp=None, comment=""):
    url = f"{MT_BASE_URL}/users/current/accounts/{MT_ACCOUNT_ID}/trade"
    action_type = "ORDER_TYPE_BUY" if order_type == "BUY" else "ORDER_TYPE_SELL"
    payload = {
        "actionType": action_type,
        "symbol": symbol,
        "volume": volume,
        "comment": comment[:30]
    }
    if sl is not None:
        payload["stopLoss"] = round(sl, 2)
    if tp is not None:
        payload["takeProfit"] = round(tp, 2)

    try:
        res = requests.post(url, headers=mt_headers(), json=payload, timeout=15)
        logging.info(f"MT5 TRADE RESPONSE ({res.status_code}): {res.text}")
        return res.status_code, res.text
    except Exception as e:
        logging.error(f"MT5 trade exception: {e}")
        return 500, str(e)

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

    # 1. Ticker map karne (e.g. IC:USTEC -> USTEC)
    exness_symbol = map_symbol(raw_ticker)

    # Vela 'order' kiva 'entry' donhi event support
    if event in ("entry", "order"):
        try:
            entry_price = float(data.get("entry"))
            sl_price = float(data.get("sl"))
            # tp1 vapraycha (hava asel tar tp2/tp3 karu shaktos)
            tp_price = float(data.get("tp1")) if data.get("tp1") else None
        except (TypeError, ValueError) as e:
            logging.error(f"Price conversion error: {e}")
            return jsonify({"status": "error", "message": "Invalid prices"}), 400

        # Distance / Buffer calculation (Points madhe)
        sl_distance = round(abs(entry_price - sl_price), 2)
        tp_distance = round(abs(tp_price - entry_price), 2) if tp_price else None

        order_type = "BUY" if side == "long" else "SELL"
        volume = get_lot_size(exness_symbol, data)

        logging.info(
            f"MARKET ORDER READY | {trade_id} | {order_type} {exness_symbol} "
            f"(from {raw_ticker}) | Vol: {volume} | SL Buffer: {sl_distance} pts | TP Buffer: {tp_distance} pts"
        )

        # Credentials aslya tar direct live MT5 order place karne
        if MT_API_KEY and MT_ACCOUNT_ID:
            price_data = get_live_price(exness_symbol)
            live_sl = sl_price
            live_tp = tp_price

            if price_data and "ask" in price_data and "bid" in price_data:
                live_ask = float(price_data["ask"])
                live_bid = float(price_data["bid"])
                if order_type == "BUY":
                    live_sl = live_ask - sl_distance
                    live_tp = (live_ask + tp_distance) if tp_distance else None
                else:
                    live_sl = live_bid + sl_distance
                    live_tp = (live_bid - tp_distance) if tp_distance else None

            status_code, resp_text = place_market_order(
                symbol=exness_symbol,
                order_type=order_type,
                volume=volume,
                sl=live_sl,
                tp=live_tp,
                comment=trade_id
            )
            return jsonify({
                "status": "executed" if status_code in (200, 201) else "error",
                "symbol": exness_symbol,
                "side": order_type,
                "volume": volume,
                "mt5_response": resp_text
            }), 200
        else:
            logging.warning("MT_API_KEY or MT_ACCOUNT_ID missing!")
            return jsonify({"status": "error", "message": "Missing MT credentials"}), 500

    elif event == "be":
        logging.info(f"MOVE TO BE | {trade_id} | Symbol: {exness_symbol} (SL -> Open Entry Price)")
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
