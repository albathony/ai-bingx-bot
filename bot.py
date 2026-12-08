import os
import time
import hmac
import hashlib
import json
import urllib.parse
from datetime import datetime, timezone
import requests

API_KEY = os.environ.get("BINGX_API_KEY", "")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

BASE_URL = "https://open-api.bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

SYMBOLS = ["BTC-USDT", "1000PEPE-USDT"]
LEVERAGE_MAP = {
    "BTC-USDT": 5,
    "1000PEPE-USDT": 4,
}
MARGIN_MODE = "ISOLATED"
RISK_PER_TRADE = 0.25
MAX_OPEN_POSITIONS = 2

FEE_ROUND_TRIP = 0.0010
MIN_NET_PROFIT_PCT = 0.0025
TOTAL_MIN_DISTANCE_PCT = FEE_ROUND_TRIP + MIN_NET_PROFIT_PCT


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=10)
    except Exception:
        pass


def log_weekly_report(text):
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    line = f"[{now_str}] {text}\n"
    try:
        with open(REPORT_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"positions": {}, "last_run": None}


def save_state(state):
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


def sign_params(params):
    sorted_keys = sorted(params.keys())
    query_string = "&".join(f"{k}={params[k]}" for k in sorted_keys)
    signature = hmac.new(
        SECRET_KEY.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"{query_string}&signature={signature}"


def bingx_request(method, path, params=None, signed=False):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        query = sign_params(params)
        url = f"{BASE_URL}{path}?{query}"
    else:
        query = urllib.parse.urlencode(params)
        url = f"{BASE_URL}{path}?{query}" if query else f"{BASE_URL}{path}"
    try:
        if method.upper() == "GET":
            resp = requests.get(url, headers=headers, timeout=15)
        elif method.upper() == "POST":
            resp = requests.post(url, headers=headers, timeout=15)
        elif method.upper() == "DELETE":
            resp = requests.delete(url, headers=headers, timeout=15)
        else:
            return None
        return resp.json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}


def get_usdt_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res and res.get("code") == 0:
        data = res.get("data", {})
        balance_info = data.get("balance", {})
        if isinstance(balance_info, dict):
            return float(balance_info.get("availableMargin", balance_info.get("balance", 0.0)))
        elif isinstance(balance_info, list):
            for item in balance_info:
                if item.get("asset") == "USDT":
                    return float(item.get("availableMargin", item.get("balance", 0.0)))
    return 0.0


def get_contract_info(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts", {"symbol": symbol}, signed=False)
    if res and res.get("code") == 0:
        for c in res.get("data", []):
            if c.get("symbol") == symbol:
                return c
    return {}


def get_open_positions():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    positions = {}
    if res and res.get("code") == 0:
        for p in res.get("data", []):
            amt = float(p.get("positionAmt", 0))
            if abs(amt) > 0:
                sym = p.get("symbol")
                side = p.get("positionSide", "LONG" if amt > 0 else "SHORT")
                positions[sym] = {
                    "symbol": sym,
                    "side": side,
                    "amount": abs(amt),
                    "entry_price": float(p.get("avgPrice", p.get("entryPrice", 0))),
                    "unrealized_pnl": float(p.get("unrealizedProfit", 0)),
                    "leverage": int(float(p.get("leverage", LEVERAGE_MAP.get(sym, 4)))),
                }
    return positions


def setup_margin_and_leverage(symbol, leverage):
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/marginType",
        {"symbol": symbol, "marginType": MARGIN_MODE},
        signed=True
    )
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/leverage",
        {"symbol": symbol, "side": "LONG", "leverage": leverage},
        signed=True
    )
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/leverage",
        {"symbol": symbol, "side": "SHORT", "leverage": leverage},
        signed=True
    )


def get_klines(symbol, interval, limit=100):
    res = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
        signed=False
    )
    candles = []
    if res and res.get("code") == 0:
        raw = res.get("data", [])
        for k in raw:
            if isinstance(k, dict):
                candles.append({
                    "time": int(k.get("time", 0)),
                    "open": float(k.get("open", 0)),
                    "high": float(k.get("high", 0)),
                    "low": float(k.get("low", 0)),
                    "close": float(k.get("close", 0)),
                    "volume": float(k.get("volume", 0)),
                })
            elif isinstance(k, list) and len(k) >= 6:
                candles.append({
                    "time": int(k[0]),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "volume": float(k[5]),
                })
        candles.sort(key=lambda x: x["time"])
    return candles


def calculate_atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
    return sum(trs[-period:]) / period


def calculate_ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def calculate_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def get_ladder_levels(candles_15m, candles_1h):
    if len(candles_15m) < 96 or len(candles_1h) < 48:
        return None

    short_window = candles_15m[-16:-1]
    day_window = candles_15m[-96:-1]
    macro_window = candles_1h[-72:-1]

    l10_high = max(c["high"] for c in short_window)
    l10_low = min(c["low"] for c in short_window)

    l15_high = max(c["high"] for c in day_window)
    l15_low = min(c["low"] for c in day_window)

    l20_high = max(c["high"] for c in macro_window)
    l20_low = min(c["low"] for c in macro_window)

    return {
        "long": {
            "angka_10": l10_high,
            "angka_15": max(l15_high, l10_high),
            "angka_20": max(l20_high, l15_high, l10_high),
            "support_10": l10_low,
        },
        "short": {
            "angka_10": l10_low,
            "angka_15": min(l15_low, l10_low),
            "angka_20": min(l20_low, l15_low, l10_low),
            "resistance_10": l10_high,
        }
    }


def evaluasi_anatomi_candle(candle, direction):
    high = candle["high"]
    low = candle["low"]
    open_p = candle["open"]
    close_p = candle["close"]
    total_range = high - low
    if total_range <= 0:
        return {"valid": False, "body_ratio": 0.0, "wick_trap": True}

    body = abs(close_p - open_p)
    body_ratio = body / total_range

    if direction == "LONG":
        upper_wick = high - max(open_p, close_p)
        is_bullish = close_p > open_p
        wick_trap = (upper_wick / total_range) > 0.42
        valid = is_bullish and body_ratio >= 0.45 and not wick_trap
    else:
        lower_wick = min(open_p, close_p) - low
        is_bearish = close_p < open_p
        wick_trap = (lower_wick / total_range) > 0.42
        valid = is_bearish and body_ratio >= 0.45 and not wick_trap

    return {
        "valid": valid,
        "body_ratio": round(body_ratio, 3),
        "wick_trap": wick_trap,
    }


def cek_tenaga_pasar(candles_15m, candles_5m, direction):
    if len(candles_15m) < 25 or len(candles_5m) < 20:
        return {"strong": False, "reversal_heavy": False, "score": 0}

    c15_curr = candles_15m[-2]
    c5_curr = candles_5m[-2]

    vols_15 = [c["volume"] for c in candles_15m[-21:-1]]
    avg_vol_15 = sum(vols_15) / len(vols_15) if vols_15 else 1.0
    vol_ratio_15 = c15_curr["volume"] / avg_vol_15 if avg_vol_15 > 0 else 1.0

    vols_5 = [c["volume"] for c in candles_5m[-16:-1]]
    avg_vol_5 = sum(vols_5) / len(vols_5) if vols_5 else 1.0
    vol_ratio_5 = c5_curr["volume"] / avg_vol_5 if avg_vol_5 > 0 else 1.0

    closes_15 = [c["close"] for c in candles_15m[:-1]]
    ema9 = calculate_ema(closes_15, 9)
    ema21 = calculate_ema(closes_15, 21)
    rsi15 = calculate_rsi(closes_15, 14)

    anat_15 = evaluasi_anatomi_candle(c15_curr, direction)
    anat_5 = evaluasi_anatomi_candle(c5_curr, direction)

    opp_dir = "SHORT" if direction == "LONG" else "LONG"
    opp_anat_5 = evaluasi_anatomi_candle(c5_curr, opp_dir)
    opp_anat_15 = evaluasi_anatomi_candle(c15_curr, opp_dir)

    score = 0
    if anat_15["valid"]:
        score += 2
    if anat_5["valid"]:
        score += 1
    if vol_ratio_15 >= 1.15:
        score += 1
    if vol_ratio_5 >= 1.15:
        score += 1
    if direction == "LONG" and ema9 > ema21 and 50 <= rsi15 <= 74:
        score += 1
    if direction == "SHORT" and ema9 < ema21 and 26 <= rsi15 <= 50:
        score += 1

    reversal_heavy = (
        (opp_anat_5["valid"] and vol_ratio_5 >= 1.35)
        or (opp_anat_15["valid"] and vol_ratio_15 >= 1.25)
    )

    return {
        "strong": score >= 4 and not reversal_heavy,
        "reversal_heavy": reversal_heavy,
        "score": score,
        "vol_ratio_15": round(vol_ratio_15, 2),
        "vol_ratio_5": round(vol_ratio_5, 2),
        "rsi15": round(rsi15, 2),
    }


def check_news_circuit_breaker():
    if not GEMINI_API_KEY:
        return {"halt": False, "reason": "No Gemini key"}
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        prompt = (
            "Evaluate current crypto market conditions for BTC and PEPE. "
            "Reply strictly in JSON: {"halt": true/false, "reason": "short text"}. "
            "Set halt to true ONLY if there is an extreme black swan crash, exchange outage, "
            "or major emergency regulatory ban happening right now."
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=12)
        if resp.status_code == 200:
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            text = text.replace("```json", "").replace("```", "").strip()
            parsed = json.loads(text)
            return {"halt": bool(parsed.get("halt", False)), "reason": parsed.get("reason", "")}
    except Exception:
        pass
    return {"halt": False, "reason": "OK"}


def place_market_order(symbol, side, position_side, quantity):
    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": quantity,
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)


def cancel_all_open_orders(symbol):
    return bingx_request("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": symbol}, signed=True)


def place_stop_loss_order(symbol, position_side, stop_price, quantity):
    cancel_all_open_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "STOP_MARKET",
        "stopPrice": stop_price,
        "quantity": quantity,
        "workingType": "MARK_PRICE",
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)


def round_qty(symbol, qty, contract_info):
    step = float(contract_info.get("size", contract_info.get("quantityPrecision", 0)))
    if "quantityPrecision" in contract_info:
        prec = int(contract_info["quantityPrecision"])
        return round(qty, prec)
    if step > 0:
        return round(qty - (qty % step), 6)
    return round(qty, 4 if "BTC" in symbol else 0)


def round_price(price, contract_info):
    if "pricePrecision" in contract_info:
        prec = int(contract_info["pricePrecision"])
        return round(price, prec)
    return round(price, 2 if price > 10 else 7)


def manage_existing_position(symbol, pos, pos_state, candles_15m, candles_5m, contract_info):
    side = pos["side"]
    entry = pos["entry_price"]
    qty = pos["amount"]
    current_price = candles_5m[-1]["close"]
    atr_15m = calculate_atr(candles_15m, 14)

    angka_10 = pos_state.get("angka_10", entry)
    angka_15 = pos_state.get("angka_15", entry)
    angka_20 = pos_state.get("angka_20", angka_15)
    stage = pos_state.get("stage", "TO_15")
    current_sl = pos_state.get("stop_loss", 0.0)

    tenaga = cek_tenaga_pasar(candles_15m, candles_5m, side)

    if side == "LONG":
        total_dist = angka_15 - angka_10
        progress = (current_price - angka_10) / total_dist if total_dist > 0 else 0.0

        if stage == "TO_15" and 0.60 <= progress < 1.0:
            if tenaga["reversal_heavy"]:
                close_res = place_market_order(symbol, "SELL", "LONG", qty)
                msg = f"[{symbol}] LONG tutup di 60% jalan ({current_price}) karena tenaga berbalik kuat."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

        if stage == "TO_15" and current_price >= angka_15:
            if tenaga["strong"] and angka_20 > angka_15 * (1 + TOTAL_MIN_DISTANCE_PCT):
                loose_sl = round_price(current_price - (0.7 * atr_15m), contract_info)
                new_sl = max(loose_sl, round_price(entry * (1 + FEE_ROUND_TRIP), contract_info))
                place_stop_loss_order(symbol, "LONG", new_sl, qty)
                pos_state["stage"] = "EXTEND_20"
                pos_state["stop_loss"] = new_sl
                msg = f"[{symbol}] LONG tembus Angka 15 ({angka_15}), lanjut ke Angka 20 ({angka_20}) dengan SL longgar {new_sl}."
                log_weekly_report(msg)
                send_telegram(msg)
                return pos_state
            else:
                place_market_order(symbol, "SELL", "LONG", qty)
                msg = f"[{symbol}] LONG TP 100% di Angka 15 ({current_price}), tenaga mulai melemah."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

        if stage == "EXTEND_20":
            if current_price >= angka_20 or tenaga["reversal_heavy"]:
                place_market_order(symbol, "SELL", "LONG", qty)
                reason = "mencapai Angka 20" if current_price >= angka_20 else "tenaga berbalik kuat"
                msg = f"[{symbol}] LONG ditutup di {current_price} ({reason})."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

            if not tenaga["strong"]:
                tight_sl = round_price(max(angka_15, current_price - (0.3 * atr_15m)), contract_info)
                if tight_sl > current_sl and tight_sl < current_price:
                    place_stop_loss_order(symbol, "LONG", tight_sl, qty)
                    pos_state["stop_loss"] = tight_sl
                    log_weekly_report(f"[{symbol}] Tenaga melandai, SL dikunci rapat ke {tight_sl}.")

    else:
        total_dist = angka_10 - angka_15
        progress = (angka_10 - current_price) / total_dist if total_dist > 0 else 0.0

        if stage == "TO_15" and 0.60 <= progress < 1.0:
            if tenaga["reversal_heavy"]:
                place_market_order(symbol, "BUY", "SHORT", qty)
                msg = f"[{symbol}] SHORT tutup di 60% jalan ({current_price}) karena tenaga berbalik kuat."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

        if stage == "TO_15" and current_price <= angka_15:
            if tenaga["strong"] and angka_20 < angka_15 * (1 - TOTAL_MIN_DISTANCE_PCT):
                loose_sl = round_price(current_price + (0.7 * atr_15m), contract_info)
                new_sl = min(loose_sl, round_price(entry * (1 - FEE_ROUND_TRIP), contract_info))
                place_stop_loss_order(symbol, "SHORT", new_sl, qty)
                pos_state["stage"] = "EXTEND_20"
                pos_state["stop_loss"] = new_sl
                msg = f"[{symbol}] SHORT tembus Angka 15 ({angka_15}), lanjut ke Angka 20 ({angka_20}) dengan SL longgar {new_sl}."
                log_weekly_report(msg)
                send_telegram(msg)
                return pos_state
            else:
                place_market_order(symbol, "BUY", "SHORT", qty)
                msg = f"[{symbol}] SHORT TP 100% di Angka 15 ({current_price}), tenaga mulai melemah."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

        if stage == "EXTEND_20":
            if current_price <= angka_20 or tenaga["reversal_heavy"]:
                place_market_order(symbol, "BUY", "SHORT", qty)
                reason = "mencapai Angka 20" if current_price <= angka_20 else "tenaga berbalik kuat"
                msg = f"[{symbol}] SHORT ditutup di {current_price} ({reason})."
                log_weekly_report(msg)
                send_telegram(msg)
                return None

            if not tenaga["strong"]:
                tight_sl = round_price(min(angka_15, current_price + (0.3 * atr_15m)), contract_info)
                if (current_sl == 0.0 or tight_sl < current_sl) and tight_sl > current_price:
                    place_stop_loss_order(symbol, "SHORT", tight_sl, qty)
                    pos_state["stop_loss"] = tight_sl
                    log_weekly_report(f"[{symbol}] Tenaga melandai, SL dikunci rapat ke {tight_sl}.")

    return pos_state


def evaluate_new_entry(symbol, available_balance, candles_15m, candles_5m, candles_1h, contract_info):
    ladder = get_ladder_levels(candles_15m, candles_1h)
    if not ladder:
        return None

    last_closed_15m = candles_15m[-2]
    current_price = candles_5m[-1]["close"]
    atr_15m = calculate_atr(candles_15m, 14)
    leverage = LEVERAGE_MAP[symbol]

    long_10 = ladder["long"]["angka_10"]
    long_15 = ladder["long"]["angka_15"]
    long_20 = ladder["long"]["angka_20"]
    long_sup = ladder["long"]["support_10"]

    if last_closed_15m["close"] > long_10 and current_price > long_10:
        dist_pct = (long_15 - current_price) / current_price
        if dist_pct >= TOTAL_MIN_DISTANCE_PCT:
            tenaga = cek_tenaga_pasar(candles_15m, candles_5m, "LONG")
            if tenaga["strong"]:
                margin_usdt = available_balance * RISK_PER_TRADE
                notional = margin_usdt * leverage
                raw_qty = notional / current_price
                qty = round_qty(symbol, raw_qty, contract_info)
                if qty > 0:
                    setup_margin_and_leverage(symbol, leverage)
                    sl_price = round_price(min(long_sup, long_10 - 0.5 * atr_15m), contract_info)
                    order_res = place_market_order(symbol, "BUY", "LONG", qty)
                    if order_res and order_res.get("code") == 0:
                        place_stop_loss_order(symbol, "LONG", sl_price, qty)
                        msg = (
                            f"[{symbol}] OPEN LONG {leverage}x (Isolated) @ {current_price} | "
                            f"Angka 10: {long_10} -> Target 15: {long_15} (Potensi 20: {long_20}) | SL: {sl_price}"
                        )
                        log_weekly_report(msg)
                        send_telegram(msg)
                        return {
                            "side": "LONG",
                            "angka_10": long_10,
                            "angka_15": long_15,
                            "angka_20": long_20,
                            "stop_loss": sl_price,
                            "stage": "TO_15",
                        }

    short_10 = ladder["short"]["angka_10"]
    short_15 = ladder["short"]["angka_15"]
    short_20 = ladder["short"]["angka_20"]
    short_res = ladder["short"]["resistance_10"]

    if last_closed_15m["close"] < short_10 and current_price < short_10:
        dist_pct = (current_price - short_15) / current_price
        if dist_pct >= TOTAL_MIN_DISTANCE_PCT:
            tenaga = cek_tenaga_pasar(candles_15m, candles_5m, "SHORT")
            if tenaga["strong"]:
                margin_usdt = available_balance * RISK_PER_TRADE
                notional = margin_usdt * leverage
                raw_qty = notional / current_price
                qty = round_qty(symbol, raw_qty, contract_info)
                if qty > 0:
                    setup_margin_and_leverage(symbol, leverage)
                    sl_price = round_price(max(short_res, short_10 + 0.5 * atr_15m), contract_info)
                    order_res = place_market_order(symbol, "SELL", "SHORT", qty)
                    if order_res and order_res.get("code") == 0:
                        place_stop_loss_order(symbol, "SHORT", sl_price, qty)
                        msg = (
                            f"[{symbol}] OPEN SHORT {leverage}x (Isolated) @ {current_price} | "
                            f"Angka 10: {short_10} -> Target 15: {short_15} (Potensi 20: {short_20}) | SL: {sl_price}"
                        )
                        log_weekly_report(msg)
                        send_telegram(msg)
                        return {
                            "side": "SHORT",
                            "angka_10": short_10,
                            "angka_15": short_15,
                            "angka_20": short_20,
                            "stop_loss": sl_price,
                            "stage": "TO_15",
                        }

    return None


def run():
    if not API_KEY or not SECRET_KEY:
        print("Missing BingX API credentials.")
        return

    state = load_state()
    open_positions = get_open_positions()

    for sym in list(state["positions"].keys()):
        if sym not in open_positions:
            del state["positions"][sym]

    news_status = check_news_circuit_breaker()
    halt_new_entries = news_status.get("halt", False)

    for symbol in SYMBOLS:
        candles_15m = get_klines(symbol, "15m", limit=120)
        candles_5m = get_klines(symbol, "5m", limit=60)
        candles_1h = get_klines(symbol, "1h", limit=100)
        if not candles_15m or not candles_5m or not candles_1h:
            continue

        contract_info = get_contract_info(symbol)

        if symbol in open_positions:
            pos = open_positions[symbol]
            pos_state = state["positions"].get(symbol, {
                "side": pos["side"],
                "angka_10": pos["entry_price"],
                "angka_15": pos["entry_price"] * (1.01 if pos["side"] == "LONG" else 0.99),
                "angka_20": pos["entry_price"] * (1.02 if pos["side"] == "LONG" else 0.98),
                "stop_loss": 0.0,
                "stage": "TO_15",
            })
            updated = manage_existing_position(symbol, pos, pos_state, candles_15m, candles_5m, contract_info)
            if updated is None:
                state["positions"].pop(symbol, None)
            else:
                state["positions"][symbol] = updated
        else:
            if not halt_new_entries and len(open_positions) < MAX_OPEN_POSITIONS:
                avail = get_usdt_balance()
                if avail > 5.0:
                    new_state = evaluate_new_entry(
                        symbol, avail, candles_15m, candles_5m, candles_1h, contract_info
                    )
                    if new_state:
                        state["positions"][symbol] = new_state
                        open_positions[symbol] = {"side": new_state["side"]}

    save_state(state)


if __name__ == "__main__":
    run()
