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
    "MNQ": "USTEC",      # CME:MNQ1! -> Exness USTEC
    "NQ": "USTEC",       # NQ1! -> Exness USTEC
    "NAS100": "USTEC",
    "US100": "USTEC",
    "USTEC": "USTEC",    # IC:USTEC -> Exness USTEC
    "XAUUSD": "XAUUSD",  # Gold -> Exness XAUUSD
    "GC": "XAUUSD",      # COMEX:GC1! -> Exness XAUUSD
    "BTCUSDT": "BTCUSD", # Crypto BTCUSDT -> Exness BTCUSD
    "BTCUSD": "BTCUSD",  # Crypto BTCUSD -> Exness BTCUSD
    "BTC": "BTCUSD",     # CME:BTC1! / BTC -> Exness BTCUSD
}

# Environment Variables (Render Dashboard)
SYMBOL_SUFFIX = os.environ.get("SYMBOL_SUFFIX", "")
MT_API_KEY = os.environ.get("MT_API_KEY", "")
MT_ACCOUNT_ID = os.environ.get("MT_ACCOUNT_ID", "")
DEFAULT_LOT = float(os.environ.get("LOT_SIZE", "0.01"))
SLIPPAGE = os.environ.get("SLIPPAGE", "100")  # USTEC वर 100 pts = 1.00 प्राईज

# Symbol-wise Lot Size
SYMBOL_LOTS = {
    "USTEC": float(os.environ.get("USTEC_LOT", "0.10")),
    "XAUUSD": float(os.environ.get("XAUUSD_LOT", "0.01")),
    "BTCUSD": float(os.environ.get("BTCUSD_LOT", "0.04")),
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
    for base_sym, lot in SYMBOL_LOTS.items():
        if exness_symbol and exness_symbol.upper().startswith(base_sym):
            return lot
    return float(data.get("qty", data.get("lot", DEFAULT_LOT)))


def mt_headers():
    return {
        "x-api-key": MT_API_KEY
    }


def _safe_float(val):
    try:
        if val is None or val == "":
            return None
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_mt5_success(http_status, resp_text):
    """MetaTrader API returns state=10009 when the broker actually executes the call."""
    if http_status not in (200, 201):
        return False, None
    try:
        parsed = json.loads(resp_text)
        if isinstance(parsed, dict) and "state" in parsed:
            state = parsed.get("state")
            return state == 10009, state
    except (ValueError, TypeError):
        pass
    return True, None


def _extract_order_list(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("orders", "positions", "data", "result"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
    return []


def _get_order_side(order):
    otype = str(
        order.get("orderType")
        or order.get("type")
        or order.get("operation")
        or ""
    ).lower()
    if "buy" in otype or otype == "0":
        return "long"
    if "sell" in otype or otype == "1":
        return "short"
    return ""


def _order_matches_side(order, side):
    if not side:
        return True
    order_side = _get_order_side(order)
    if not order_side:
        return True
    return order_side == side


def _sanitize_client_order_id(event_id, trade_id):
    raw = str(event_id or trade_id or "").strip()
    if not raw:
        return None
    cleaned = re.sub(r'[^a-zA-Z0-9_\-]', '-', raw)
    return cleaned[:64] if cleaned else None


def get_live_price(symbol):
    url = f"{MT_BASE_URL}/GetQuote"
    params = {
        "id": MT_ACCOUNT_ID,
        "symbol": symbol
    }
    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=15)
        if res.status_code == 200:
            return res.json()
        logging.error(f"Price fetch failed ({res.status_code}): {res.text}")
    except Exception as e:
        logging.error(f"Price fetch exception: {e}")
    return None


def get_opened_orders():
    url = f"{MT_BASE_URL}/OpenedOrders"
    params = {
        "id": MT_ACCOUNT_ID
    }
    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
        logging.info(f"MT5 OPENED ORDERS ({res.status_code}): {res.text}")
        if res.status_code == 200:
            return _extract_order_list(res.json())
    except Exception as e:
        logging.error(f"OpenedOrders exception: {e}")
    return []


def find_matching_orders(exness_symbol, trade_id="", side=""):
    orders = get_opened_orders()
    if not orders:
        return []

    target_comment = (trade_id or "")[:30].strip().lower()
    target_sym = (exness_symbol or "").strip().lower()

    # 1. Exact/comment match by trade_id (most reliable)
    if target_comment:
        comment_matches = []
        for o in orders:
            comment = str(o.get("comment") or "").strip().lower()
            if comment and (comment == target_comment or target_comment in comment):
                comment_matches.append(o)
        if comment_matches:
            return comment_matches

    # 2. Fallback match by symbol + side (in case broker stripped comment)
    fallback_matches = []
    for o in orders:
        sym = str(o.get("symbol") or "").strip().lower()
        if target_sym and sym == target_sym and _order_matches_side(o, side):
            fallback_matches.append(o)
    return fallback_matches


def place_market_order(symbol, order_type, volume, sl=None, tp=None, comment="", client_order_id=None):
    url = f"{MT_BASE_URL}/OrderSend"
    operation = "Buy" if order_type == "BUY" else "Sell"
    max_attempts = 3
    status_code, resp_text, ok, state = 500, "", False, None

    for attempt in range(1, max_attempts + 1):
        params = {
            "id": MT_ACCOUNT_ID,
            "symbol": symbol,
            "operation": operation,
            "volume": str(volume),
            "slippage": str(SLIPPAGE),
            "comment": (comment or "")[:30]
        }
        if sl is not None:
            params["stoploss"] = str(round(sl, 2))
        if tp is not None:
            params["takeprofit"] = str(round(tp, 2))
        if client_order_id:
            params["clientOrderId"] = (
                client_order_id if attempt == 1 else f"{client_order_id[:58]}-r{attempt}"
            )

        try:
            res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
            status_code, resp_text = res.status_code, res.text
            ok, state = _parse_mt5_success(status_code, resp_text)
            logging.info(
                f"MT5 TRADE RESPONSE (attempt {attempt}/{max_attempts}, "
                f"http={status_code}, ok={ok}, state={state}): {resp_text}"
            )

            # Stop on success or permanent rejection; retry only on Requote (10004) / No prices (10021)
            if ok or state not in (10004, 10021):
                return status_code, resp_text, ok, state

            logging.warning(f"Temporary MT5 error state={state}, retrying order ({attempt}/{max_attempts})...")
        except Exception as e:
            logging.error(f"MT5 trade exception (attempt {attempt}): {e}")
            return 500, str(e), False, None

    return status_code, resp_text, ok, state


def place_limit_order(symbol, side, volume, price, sl=None, tp=None, comment="", client_order_id=None):
    """Places a pending BuyLimit or SellLimit order on MT5 via /OrderSend."""
    url = f"{MT_BASE_URL}/OrderSend"
    operation = "BuyLimit" if side == "long" else "SellLimit"
    params = {
        "id": MT_ACCOUNT_ID,
        "symbol": symbol,
        "operation": operation,
        "volume": str(volume),
        "price": str(round(price, 2)),
        "comment": (comment or "")[:30]
    }
    if sl is not None and sl > 0:
        params["stoploss"] = str(round(sl, 2))
    if tp is not None and tp > 0:
        params["takeprofit"] = str(round(tp, 2))
    if client_order_id:
        params["clientOrderId"] = client_order_id

    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
        ok, state = _parse_mt5_success(res.status_code, res.text)
        logging.info(
            f"MT5 LIMIT ORDER ({operation}) RESPONSE ({res.status_code}, ok={ok}, state={state}) "
            f"price={round(price, 2)} sl={round(sl, 2) if sl else None}: {res.text}"
        )
        return res.status_code, res.text, ok, state
    except Exception as e:
        logging.error(f"MT5 limit order exception: {e}")
        return 500, str(e), False, None


def delete_pending_order(ticket):
    """Cancels a pending MT5 limit order via /OrderDelete."""
    url = f"{MT_BASE_URL}/OrderDelete"
    params = {
        "id": MT_ACCOUNT_ID,
        "ticket": str(ticket)
    }
    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
        ok, state = _parse_mt5_success(res.status_code, res.text)
        logging.info(f"MT5 ORDER DELETE ({res.status_code}, ok={ok}, state={state}) ticket={ticket}: {res.text}")
        return res.status_code, res.text, ok, state
    except Exception as e:
        logging.error(f"MT5 delete pending exception (ticket={ticket}): {e}")
        return 500, str(e), False, None


def _is_pending_limit_order(order):
    otype = str(order.get("orderType") or order.get("type") or order.get("operation") or "").lower()
    return ("limit" in otype) or (otype in ("2", "3"))


def modify_order_sl(ticket, new_sl, current_tp=None):
    url = f"{MT_BASE_URL}/OrderModify"
    params = {
        "id": MT_ACCOUNT_ID,
        "ticket": str(ticket),
        "stoploss": str(round(new_sl, 2)),
    }
    if current_tp is not None and current_tp > 0:
        params["takeprofit"] = str(round(current_tp, 2))

    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
        ok, state = _parse_mt5_success(res.status_code, res.text)
        logging.info(
            f"MT5 MODIFY SL RESPONSE ({res.status_code}, ok={ok}, state={state}) "
            f"ticket={ticket} sl={round(new_sl, 2)}: {res.text}"
        )
        return res.status_code, res.text, ok, state
    except Exception as e:
        logging.error(f"MT5 modify exception (ticket={ticket}): {e}")
        return 500, str(e), False, None


def close_order(ticket):
    url = f"{MT_BASE_URL}/OrderClose"
    params = {
        "id": MT_ACCOUNT_ID,
        "ticket": str(ticket),
    }
    try:
        res = requests.get(url, headers=mt_headers(), params=params, timeout=30)
        ok, state = _parse_mt5_success(res.status_code, res.text)
        logging.info(
            f"MT5 CLOSE ORDER RESPONSE ({res.status_code}, ok={ok}, state={state}) "
            f"ticket={ticket}: {res.text}"
        )
        return res.status_code, res.text, ok, state
    except Exception as e:
        logging.error(f"MT5 close exception (ticket={ticket}): {e}")
        return 500, str(e), False, None


@app.route('/', methods=['GET'])
def home():
    return "Vela -> Exness Market + Limit Pending Order Bridge Running!", 200


@app.route('/webhook', methods=['POST'])
def webhook():
    raw_data = request.get_data(as_text=True)
    logging.info(f"RAW ALERT RECEIVED: {raw_data}")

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

    event = str(data.get("event") or "").strip().lower()
    side = str(data.get("side") or "").strip().lower()
    raw_ticker = data.get("ticker", "")
    trade_id = str(data.get("trade_id") or "")

    exness_symbol = map_symbol(raw_ticker)

    if not (MT_API_KEY and MT_ACCOUNT_ID):
        logging.warning("MT_API_KEY or MT_ACCOUNT_ID missing!")
        return jsonify({"status": "error", "message": "Missing MT credentials"}), 500

    # ==========================================
    # 1. ENTRY / ORDER (SL/TP aligned to live Exness bid/ask via distance)
    # ==========================================
    if event in ("entry", "order"):
        try:
            entry_price = float(data.get("entry"))
            sl_price = float(data.get("sl"))
            raw_tp = data.get("tp1") if data.get("tp1") is not None else data.get("tp")
            tp_price = float(raw_tp) if raw_tp else None
        except (TypeError, ValueError) as e:
            logging.error(f"Price conversion error: {e}")
            return jsonify({"status": "error", "message": "Invalid prices"}), 400

        # Use actual candle close ("price") instead of trendline ("entry") so SL/TP never sit too tight
        signal_price = _safe_float(data.get("price"))
        if signal_price is not None and (
            (side == "long" and signal_price > sl_price) or
            (side == "short" and signal_price < sl_price)
        ):
            ref_price = signal_price
        else:
            ref_price = entry_price

        sl_distance = round(abs(ref_price - sl_price), 2)
        tp_distance = round(abs(tp_price - ref_price), 2) if tp_price else None

        order_type = "BUY" if side == "long" else "SELL"
        volume = get_lot_size(exness_symbol, data)

        logging.info(
            f"MARKET ORDER READY | {trade_id} | {order_type} {exness_symbol} "
            f"(ref={ref_price} from {'close' if ref_price == signal_price else 'entry'}) | "
            f"Vol: {volume} | SL Dist: {sl_distance} pts | TP Dist: {tp_distance} pts"
        )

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

        client_order_id = _sanitize_client_order_id(event_id, trade_id)
        status_code, resp_text, ok, state = place_market_order(
            symbol=exness_symbol,
            order_type=order_type,
            volume=volume,
            sl=live_sl,
            tp=live_tp,
            comment=trade_id,
            client_order_id=client_order_id
        )
        return jsonify({
            "status": "executed" if ok else "rejected_or_error",
            "state": state,
            "symbol": exness_symbol,
            "side": order_type,
            "volume": volume,
            "mt5_response": resp_text
        }), 200

    # ==========================================
    # 1B. LIMIT PENDING ORDER (BuyLimit / SellLimit)
    # ==========================================
    elif event in ("limit_entry", "buy_limit", "sell_limit", "pending_limit"):
        if not side:
            if event == "buy_limit":
                side = "long"
            elif event == "sell_limit":
                side = "short"

        limit_price = _safe_float(data.get("price") or data.get("entry"))
        sl_price = _safe_float(data.get("sl"))
        tp_price = _safe_float(data.get("tp3") or data.get("tp1") or data.get("tp"))
        volume = get_lot_size(exness_symbol, data)

        if limit_price is None or limit_price <= 0:
            logging.error(f"LIMIT ENTRY SKIPPED: Missing limit price for {trade_id}")
            return jsonify({"status": "error", "reason": "missing_limit_price"}), 200

        price_data = get_live_price(exness_symbol)
        live_ask = _safe_float(price_data.get("ask")) if isinstance(price_data, dict) else None
        live_bid = _safe_float(price_data.get("bid")) if isinstance(price_data, dict) else None

        # MT5 rule: BuyLimit must be strictly BELOW live ask; SellLimit strictly ABOVE live bid
        if side == "long" and live_ask is not None and limit_price >= live_ask:
            logging.info(
                f"LIMIT BUY SKIPPED (already at/below limit): {trade_id} "
                f"limit={limit_price} >= ask={live_ask}"
            )
            return jsonify({
                "status": "skipped_price_already_passed",
                "side": "long",
                "limit_price": limit_price,
                "ask": live_ask
            }), 200

        if side == "short" and live_bid is not None and limit_price <= live_bid:
            logging.info(
                f"LIMIT SELL SKIPPED (already at/above limit): {trade_id} "
                f"limit={limit_price} <= bid={live_bid}"
            )
            return jsonify({
                "status": "skipped_price_already_passed",
                "side": "short",
                "limit_price": limit_price,
                "bid": live_bid
            }), 200

        client_order_id = _sanitize_client_order_id(event_id, trade_id)
        status_code, resp_text, ok, state = place_limit_order(
            symbol=exness_symbol,
            side=side,
            volume=volume,
            price=limit_price,
            sl=sl_price,
            tp=tp_price,
            comment=trade_id,
            client_order_id=client_order_id
        )
        return jsonify({
            "status": "pending_placed" if ok else "rejected_or_error",
            "state": state,
            "symbol": exness_symbol,
            "side": "BuyLimit" if side == "long" else "SellLimit",
            "volume": volume,
            "price": round(limit_price, 2),
            "sl": round(sl_price, 2) if sl_price else None,
            "tp": round(tp_price, 2) if tp_price else None,
            "mt5_response": resp_text
        }), 200

    # ==========================================
    # 1C. CANCEL PENDING LIMIT ORDER
    # ==========================================
    elif event in ("cancel_limit", "delete_limit", "cancel_pending"):
        logging.info(f"CANCEL PENDING | {trade_id} | Symbol: {exness_symbol} | Side: {side}")
        matching_orders = find_matching_orders(exness_symbol, trade_id, side)
        cancelled = []
        for o in matching_orders:
            if not _is_pending_limit_order(o):
                continue
            ticket = o.get("ticket")
            if ticket is None:
                continue
            sc, rt, ok, st = delete_pending_order(ticket)
            cancelled.append({
                "ticket": ticket,
                "executed": ok,
                "state": st,
                "http_status": sc,
                "mt5_response": rt
            })
        return jsonify({
            "status": "processed",
            "action": "cancel_limit",
            "trade_id": trade_id,
            "cancelled": cancelled
        }), 200

    # ==========================================
    # 2. HALF-SL AT +1.5R (CUT INITIAL RISK IN HALF: -1.0R -> -0.5R)
    # ==========================================
    elif event in ("half_sl", "sl_half"):
        logging.info(f"HALF-SL (-0.5R) | {trade_id} | Symbol: {exness_symbol} | Side: {side}")
        matching_orders = find_matching_orders(exness_symbol, trade_id, side)

        if not matching_orders:
            logging.warning(f"HALF-SL SKIPPED: No open order found for {trade_id} ({exness_symbol})")
            return jsonify({
                "status": "not_found",
                "action": "half_sl",
                "trade_id": trade_id,
                "symbol": exness_symbol
            }), 200

        results = []
        for o in matching_orders:
            ticket = o.get("ticket")
            open_price = _safe_float(o.get("openPrice") or o.get("open_price"))
            current_sl = _safe_float(o.get("stopLoss") or o.get("stoploss") or o.get("sl"))
            current_tp = _safe_float(o.get("takeProfit") or o.get("takeprofit") or o.get("tp"))
            order_side = _get_order_side(o) or side

            if ticket is None or open_price is None or current_sl is None or current_sl <= 0:
                logging.error(f"HALF-SL SKIPPED: Missing ticket/openPrice/current_sl in order: {o}")
                results.append({"ticket": ticket, "status": "error", "reason": "missing_fields"})
                continue

            # Only tighten risk if SL is still on the loss side of entry
            if order_side == "long" and current_sl >= open_price:
                logging.info(f"HALF-SL SKIPPED: ticket={ticket} SL already at/above entry ({current_sl} >= {open_price})")
                results.append({"ticket": ticket, "status": "already_at_or_above_be", "current_sl": current_sl})
                continue
            if order_side == "short" and current_sl <= open_price:
                logging.info(f"HALF-SL SKIPPED: ticket={ticket} SL already at/below entry ({current_sl} <= {open_price})")
                results.append({"ticket": ticket, "status": "already_at_or_below_be", "current_sl": current_sl})
                continue

            # Exact midpoint between MT5 openPrice and current SL (-0.5R)
            half_sl = (open_price + current_sl) / 2.0

            status_code, resp_text, ok, state = modify_order_sl(ticket, half_sl, current_tp)
            results.append({
                "ticket": ticket,
                "old_sl": round(current_sl, 2),
                "new_sl": round(half_sl, 2),
                "preserved_tp": round(current_tp, 2) if current_tp else None,
                "executed": ok,
                "state": state,
                "http_status": status_code,
                "mt5_response": resp_text
            })

        return jsonify({
            "status": "processed",
            "action": "half_sl",
            "trade_id": trade_id,
            "symbol": exness_symbol,
            "results": results
        }), 200

    # ==========================================
    # 3. TRAILING SL / BREAK-EVEN (OFFSET-ADJUSTED TO EXNESS open_price!)
    # ==========================================
    elif event in ("reversal_be", "be", "breakeven", "sl_be", "move_to_be", "tsl", "trail", "trail_sl", "trailing_sl"):
        incoming_sl = _safe_float(data.get("sl"))
        tv_entry = _safe_float(data.get("entry"))
        mode_tag = "TRAIL_SL" if (incoming_sl is not None and incoming_sl > 0) else "MOVE_TO_BE"
        logging.info(
            f"{mode_tag} ({event}) | {trade_id} | Symbol: {exness_symbol} | "
            f"Side: {side} | tv_entry={tv_entry} | incoming_sl={incoming_sl}"
        )
        matching_orders = find_matching_orders(exness_symbol, trade_id, side)

        if not matching_orders:
            logging.warning(f"{mode_tag} SKIPPED: No open order found for {trade_id} ({exness_symbol})")
            return jsonify({
                "status": "not_found",
                "action": mode_tag.lower(),
                "trade_id": trade_id,
                "symbol": exness_symbol
            }), 200

        price_data = get_live_price(exness_symbol)
        live_bid = _safe_float(price_data.get("bid")) if isinstance(price_data, dict) else None
        live_ask = _safe_float(price_data.get("ask")) if isinstance(price_data, dict) else None

        results = []
        for o in matching_orders:
            ticket = o.get("ticket")
            mt5_open = _safe_float(o.get("openPrice") or o.get("open_price"))
            current_sl = _safe_float(o.get("stopLoss") or o.get("stoploss") or o.get("sl"))
            current_tp = _safe_float(o.get("takeProfit") or o.get("takeprofit") or o.get("tp"))
            order_side = _get_order_side(o) or side

            # For explicit BE events, ALWAYS anchor directly to Exness mt5_open!
            # For trailing SL events, offset-adjust using TradingView entry -> Exness mt5_open.
            is_be_event = event in ("reversal_be", "be", "breakeven", "sl_be", "move_to_be")
            if is_be_event and mt5_open is not None and mt5_open > 0:
                target_sl = mt5_open
                logging.info(f"{mode_tag} BE ANCHORED TO EXNESS OPEN | ticket={ticket} target_sl={round(target_sl, 2)}")
            elif incoming_sl is not None and incoming_sl > 0:
                if tv_entry is not None and tv_entry > 0 and mt5_open is not None and mt5_open > 0:
                    sl_offset = incoming_sl - tv_entry
                    target_sl = mt5_open + sl_offset
                    logging.info(
                        f"{mode_tag} OFFSET ADJUSTED | ticket={ticket} | "
                        f"tv_entry={tv_entry} tv_sl={incoming_sl} offset={round(sl_offset, 2)} | "
                        f"mt5_open={mt5_open} -> target_sl={round(target_sl, 2)}"
                    )
                else:
                    target_sl = incoming_sl
            else:
                target_sl = mt5_open if (mt5_open is not None and mt5_open > 0) else tv_entry

            if ticket is None or target_sl is None or target_sl <= 0:
                logging.error(f"{mode_tag} SKIPPED: Missing ticket or target_sl in order/payload: {o}")
                results.append({"ticket": ticket, "status": "error", "reason": "missing_ticket_or_sl"})
                continue

            # MT5 safety: SL must be strictly on the valid side of live bid/ask
            if order_side == "long" and live_bid is not None and target_sl >= live_bid:
                logging.info(f"{mode_tag} SKIPPED (SL >= bid): ticket={ticket} target_sl={round(target_sl, 2)} >= bid={live_bid}")
                results.append({"ticket": ticket, "status": "skipped_invalid_sl_vs_bid", "bid": live_bid, "target_sl": round(target_sl, 2)})
                continue
            if order_side == "short" and live_ask is not None and target_sl <= live_ask:
                logging.info(f"{mode_tag} SKIPPED (SL <= ask): ticket={ticket} target_sl={round(target_sl, 2)} <= ask={live_ask}")
                results.append({"ticket": ticket, "status": "skipped_invalid_sl_vs_ask", "ask": live_ask, "target_sl": round(target_sl, 2)})
                continue

            # Only tighten SL forward — never loosen/move SL backward
            if current_sl is not None and current_sl > 0:
                if order_side == "long" and target_sl <= current_sl:
                    logging.info(f"{mode_tag} SKIPPED (not tighter): ticket={ticket} target_sl={round(target_sl, 2)} <= current_sl={current_sl}")
                    results.append({"ticket": ticket, "status": "already_better_than_target", "current_sl": current_sl, "target_sl": round(target_sl, 2)})
                    continue
                if order_side == "short" and target_sl >= current_sl:
                    logging.info(f"{mode_tag} SKIPPED (not tighter): ticket={ticket} target_sl={round(target_sl, 2)} >= current_sl={current_sl}")
                    results.append({"ticket": ticket, "status": "already_better_than_target", "current_sl": current_sl, "target_sl": round(target_sl, 2)})
                    continue

            status_code, resp_text, ok, state = modify_order_sl(ticket, target_sl, current_tp)
            results.append({
                "ticket": ticket,
                "mode": mode_tag.lower(),
                "old_sl": round(current_sl, 2) if current_sl else None,
                "new_sl": round(target_sl, 2),
                "preserved_tp": round(current_tp, 2) if current_tp else None,
                "executed": ok,
                "state": state,
                "http_status": status_code,
                "mt5_response": resp_text
            })

        return jsonify({
            "status": "processed",
            "action": mode_tag.lower(),
            "trade_id": trade_id,
            "symbol": exness_symbol,
            "results": results
        }), 200

    # ==========================================
    # 4. TP / SL / BE-EXIT / EXIT -> CLOSE POSITION ON MT5
    # ==========================================
    elif event in ("tp", "tp1", "tp2", "tp3", "take_profit", "takeprofit", "sl", "sl_hit", "be_exit", "breakeven_exit", "exit", "close"):
        reason = data.get("reason", event)
        logging.info(f"CLOSE EVENT ({event}) | {trade_id} | Symbol: {exness_symbol} | Reason: {reason}")
        matching_orders = find_matching_orders(exness_symbol, trade_id, side)

        if not matching_orders:
            logging.info(f"CLOSE SKIPPED: No open order found (maybe already closed) for {trade_id} ({exness_symbol})")
            return jsonify({
                "status": "already_closed_or_not_found",
                "action": f"close_{event}",
                "trade_id": trade_id,
                "symbol": exness_symbol
            }), 200

        results = []
        for o in matching_orders:
            ticket = o.get("ticket")
            if ticket is None:
                continue
            status_code, resp_text, ok, state = close_order(ticket)
            results.append({
                "ticket": ticket,
                "executed": ok,
                "state": state,
                "http_status": status_code,
                "mt5_response": resp_text
            })

        return jsonify({
            "status": "processed",
            "action": f"close_{event}",
            "trade_id": trade_id,
            "symbol": exness_symbol,
            "results": results
        }), 200

    else:
        logging.info(f"OTHER EVENT: {data}")
        return jsonify({"status": "success", "received_event": event}), 200


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 10000))
    app.run(host='0.0.0.0', port=port)
