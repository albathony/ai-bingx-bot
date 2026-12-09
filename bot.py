import os
import time
import json
import hmac
import hashlib
import urllib.parse
from datetime import datetime, timezone, timedelta
import requests

API_KEY = os.environ.get("BINGX_API_KEY", "").strip()
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

BASE_URL = "https://open-api.bingx.com"
SYMBOLS = ["BTC-USDT", "1000PEPE-USDT"]
LEVERAGE_MAP = {
    "BTC-USDT": 5,
    "1000PEPE-USDT": 4,
}
MARGIN_MODE = "ISOLATED"
RISK_PER_TRADE = 0.25
MAX_OPEN_POSITIONS = 2

ROUND_TRIP_FEE_PCT = 0.10
MIN_NET_PROFIT_PCT = 0.25
TP_RATIO_NON_STRONG = 0.90

STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"
WIB = timezone(timedelta(hours=7))


def now_wib_str():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def send_telegram(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    data.setdefault("positions", {})
                    data.setdefault("stats", {
                        "initial_balance": 0.0,
                        "closed_trades": 0,
                        "wins": 0,
                        "losses": 0,
                        "gross_profit": 0.0,
                        "gross_loss": 0.0,
                        "total_fees": 0.0,
                        "peak_equity": 0.0,
                        "max_drawdown_pct": 0.0,
                        "history": []
                    })
                    return data
        except Exception:
            pass
    return {
        "positions": {},
        "stats": {
            "initial_balance": 0.0,
            "closed_trades": 0,
            "wins": 0,
            "losses": 0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "total_fees": 0.0,
            "peak_equity": 0.0,
            "max_drawdown_pct": 0.0,
            "history": []
        }
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def sign_params(params):
    sorted_keys = sorted(params.keys())
    query = "&".join([f"{k}={params[k]}" for k in sorted_keys])
    signature = hmac.new(
        SECRET_KEY.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"{query}&signature={signature}"


def bingx_request(method, path, params=None, signed=True, retries=3):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    for attempt in range(retries):
        req_params = dict(params)
        if signed:
            req_params["timestamp"] = int(time.time() * 1000)
            req_params["recvWindow"] = 10000
            qs = sign_params(req_params)
        else:
            qs = urllib.parse.urlencode(req_params)
        url = f"{BASE_URL}{path}?{qs}" if qs else f"{BASE_URL}{path}"
        try:
            if method == "GET":
                r = requests.get(url, headers=headers, timeout=12)
            elif method == "POST":
                r = requests.post(url, headers=headers, timeout=12)
            elif method == "DELETE":
                r = requests.delete(url, headers=headers, timeout=12)
            else:
                return None
            data = r.json()
            if data.get("code") == 0:
                return data
            if data.get("code") in (100410, 100419, -1003, 429):
                time.sleep(0.6 * (attempt + 1))
                continue
            return data
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return None


def get_klines(symbol, interval, limit=120):
    endpoints = [
        "/openApi/swap/v3/quote/klines",
        "/openApi/swap/v2/quote/klines",
    ]
    for ep in endpoints:
        for attempt in range(4):
            params = {
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
            }
            res = bingx_request("GET", ep, params=params, signed=False, retries=1)
            if res and res.get("code") == 0 and isinstance(res.get("data"), list):
                raw = res["data"]
                candles = []
                for item in raw:
                    try:
                        if isinstance(item, dict):
                            candles.append({
                                "time": int(item.get("time", 0)),
                                "open": float(item["open"]),
                                "high": float(item["high"]),
                                "low": float(item["low"]),
                                "close": float(item["close"]),
                                "volume": float(item.get("volume", 0.0)),
                            })
                        elif isinstance(item, list) and len(item) >= 6:
                            candles.append({
                                "time": int(item[0]),
                                "open": float(item[1]),
                                "high": float(item[2]),
                                "low": float(item[3]),
                                "close": float(item[4]),
                                "volume": float(item[5]),
                            })
                    except Exception:
                        continue
                candles.sort(key=lambda x: x["time"])
                if len(candles) >= 35:
                    time.sleep(0.25)
                    return candles
            time.sleep(0.5 * (attempt + 1))
    return []


def get_contract_info(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts", signed=False, retries=3)
    if res and res.get("code") == 0:
        for c in res.get("data", []):
            if c.get("symbol") == symbol:
                return {
                    "pricePrecision": int(c.get("pricePrecision", 4)),
                    "quantityPrecision": int(c.get("quantityPrecision", 3)),
                    "minQty": float(c.get("tradeMinQuantity", c.get("minQty", 0.001))),
                    "size": float(c.get("size", 1.0)),
                }
    return {"pricePrecision": 4, "quantityPrecision": 3, "minQty": 0.001, "size": 1.0}


def get_account_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance", signed=True, retries=3)
    if res and res.get("code") == 0:
        bal = res.get("data", {}).get("balance", {})
        if isinstance(bal, list):
            for b in bal:
                if b.get("asset") == "USDT":
                    return float(b.get("availableMargin", 0.0)), float(b.get("equity", 0.0))
        elif isinstance(bal, dict):
            return float(bal.get("availableMargin", 0.0)), float(bal.get("equity", 0.0))
    return 0.0, 0.0


def ensure_margin_and_leverage(symbol, leverage):
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/marginType",
        params={"symbol": symbol, "marginType": MARGIN_MODE},
        signed=True,
        retries=2
    )
    for side in ("LONG", "SHORT"):
        bingx_request(
            "POST",
            "/openApi/swap/v2/trade/leverage",
            params={"symbol": symbol, "side": side, "leverage": leverage},
            signed=True,
            retries=2
        )


def get_open_positions():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions", signed=True, retries=3)
    active = {}
    if res and res.get("code") == 0:
        for p in res.get("data", []):
            amt = abs(float(p.get("positionAmt", 0.0)))
            if amt > 0:
                sym = p.get("symbol")
                side = p.get("positionSide", "LONG").upper()
                if side not in ("LONG", "SHORT"):
                    side = "LONG" if float(p.get("positionAmt", 0.0)) > 0 else "SHORT"
                active[sym] = {
                    "symbol": sym,
                    "side": side,
                    "qty": amt,
                    "entryPrice": float(p.get("avgPrice", 0.0)),
                    "unrealizedProfit": float(p.get("unrealizedProfit", 0.0)),
                    "leverage": int(float(p.get("leverage", LEVERAGE_MAP.get(sym, 4)))),
                }
    return active


def get_open_orders(symbol):
    res = bingx_request(
        "GET",
        "/openApi/swap/v2/trade/openOrders",
        params={"symbol": symbol},
        signed=True,
        retries=3
    )
    if res and res.get("code") == 0:
        data = res.get("data", {})
        if isinstance(data, dict):
            return data.get("orders", [])
        if isinstance(data, list):
            return data
    return []


def cancel_symbol_orders(symbol, order_types=None):
    orders = get_open_orders(symbol)
    for o in orders:
        otype = str(o.get("type", "")).upper()
        if order_types is None or any(t in otype for t in order_types):
            oid = o.get("orderId")
            if oid:
                bingx_request(
                    "DELETE",
                    "/openApi/swap/v2/trade/order",
                    params={"symbol": symbol, "orderId": oid},
                    signed=True,
                    retries=2
                )
                time.sleep(0.15)


def place_protection_order(symbol, position_side, qty, stop_price, order_type, price_prec, qty_prec):
    close_side = "SELL" if position_side == "LONG" else "BUY"
    sp = round(stop_price, price_prec)
    q = round(qty, qty_prec)
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": order_type,
        "quantity": q,
        "stopPrice": sp,
        "workingType": "MARK_PRICE",
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params=params, signed=True, retries=3)


def place_market_order(symbol, position_side, qty, sl_price, tp_price, price_prec, qty_prec):
    side = "BUY" if position_side == "LONG" else "SELL"
    q = round(qty, qty_prec)
    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": q,
    }
    if sl_price is not None:
        sl_obj = {
            "type": "STOP_MARKET",
            "stopPrice": round(sl_price, price_prec),
            "price": round(sl_price, price_prec),
            "workingType": "MARK_PRICE",
        }
        params["stopLoss"] = json.dumps(sl_obj)
    if tp_price is not None:
        tp_obj = {
            "type": "TAKE_PROFIT_MARKET",
            "stopPrice": round(tp_price, price_prec),
            "price": round(tp_price, price_prec),
            "workingType": "MARK_PRICE",
        }
        params["takeProfit"] = json.dumps(tp_obj)
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params=params, signed=True, retries=3)


def close_position_market(symbol, position_side, qty, qty_prec):
    cancel_symbol_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    q = round(qty, qty_prec)
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": q,
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params=params, signed=True, retries=3)


def fetch_recent_realized_pnl(symbol, since_ms):
    res = bingx_request(
        "GET",
        "/openApi/swap/v2/user/income",
        params={"symbol": symbol, "startTime": since_ms, "limit": 50},
        signed=True,
        retries=3
    )
    pnl = 0.0
    fee = 0.0
    if res and res.get("code") == 0:
        for item in res.get("data", []):
            inc_type = str(item.get("incomeType", "")).upper()
            val = float(item.get("income", 0.0))
            if "REALIZED_PNL" in inc_type:
                pnl += val
            elif "FEE" in inc_type:
                fee += abs(val)
    return pnl, fee


def calc_ema(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(v * k + ema[-1] * (1.0 - k))
    return ema


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr(candles, period=14):
    if len(candles) <= period:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def calc_adx(candles, period=14):
    if len(candles) < period * 2 + 2:
        return 20.0
    plus_dm = []
    minus_dm = []
    tr_list = []
    for i in range(1, len(candles)):
        up = candles[i]["high"] - candles[i - 1]["high"]
        down = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr_list.append(max(h - l, abs(h - pc), abs(l - pc)))

    atr = sum(tr_list[:period])
    p_dm = sum(plus_dm[:period])
    m_dm = sum(minus_dm[:period])
    dx_list = []
    for i in range(period, len(tr_list)):
        atr = atr - (atr / period) + tr_list[i]
        p_dm = p_dm - (p_dm / period) + plus_dm[i]
        m_dm = m_dm - (m_dm / period) + minus_dm[i]
        if atr == 0:
            continue
        p_di = 100.0 * (p_dm / atr)
        m_di = 100.0 * (m_dm / atr)
        denom = p_di + m_di
        dx = 100.0 * abs(p_di - m_di) / denom if denom > 0 else 0.0
        dx_list.append(dx)
    if not dx_list:
        return 20.0
    adx = sum(dx_list[:period]) / min(period, len(dx_list))
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def analyze_market(c15m, c5m, c1h):
    closes_15 = [c["close"] for c in c15m]
    price = closes_15[-1]
    last_closed = c15m[-2]
    prev_closed = c15m[-3]

    ema20_15 = calc_ema(closes_15, 20)[-1]
    ema50_15 = calc_ema(closes_15, 50)[-1]
    rsi15 = calc_rsi(closes_15, 14)
    atr15 = calc_atr(c15m, 14)
    adx15 = calc_adx(c15m, 14)

    vols = [c["volume"] for c in c15m[-22:-2]]
    avg_vol = sum(vols) / len(vols) if vols else 1.0
    vol_ratio = last_closed["volume"] / avg_vol if avg_vol > 0 else 1.0

    last_range = last_closed["high"] - last_closed["low"]
    last_body = abs(last_closed["close"] - last_closed["open"])
    body_ratio = (last_body / last_range) if last_range > 0 else 0.0
    last_move_pct = (last_body / last_closed["open"] * 100.0) if last_closed["open"] > 0 else 0.0

    recent_12 = c15m[-13:-1]
    low_10 = min(c["low"] for c in recent_12)
    high_10 = max(c["high"] for c in recent_12)

    recent_96 = c15m[-96:] if len(c15m) >= 96 else c15m
    low_15 = min(c["low"] for c in recent_96)
    high_15 = max(c["high"] for c in recent_96)

    recent_1h = c1h[-60:] if len(c1h) >= 60 else c1h
    low_20 = min(c["low"] for c in recent_1h)
    high_20 = max(c["high"] for c in recent_1h)

    box_width_pct = ((high_15 - low_15) / low_15 * 100.0) if low_15 > 0 else 0.0
    spike_wild = (atr15 > 0 and last_range > 2.5 * atr15 and body_ratio < 0.45)

    closes_5 = [c["close"] for c in c5m]
    ema9_5 = calc_ema(closes_5, 9)[-1]
    ema21_5 = calc_ema(closes_5, 21)[-1]
    momentum_5m_up = closes_5[-1] > ema9_5 > ema21_5
    momentum_5m_dn = closes_5[-1] < ema9_5 < ema21_5

    is_shoot = (
        (adx15 >= 25.0 and vol_ratio >= 1.25 and body_ratio >= 0.45)
        or (adx15 >= 22.0 and vol_ratio >= 1.75 and body_ratio >= 0.55)
        or (atr15 > 0 and last_body >= 1.5 * atr15 and vol_ratio >= 1.4)
    )

    if spike_wild:
        regime = "GEJOLAK_LIAR"
    elif box_width_pct < 0.55:
        regime = "DATAR_SEMPIT"
    elif adx15 < 20.0:
        regime = "DATAR_LEBAR"
    elif is_shoot:
        regime = "TREN_KUAT"
    else:
        regime = "TREN_MERAYAP"

    return {
        "price": price,
        "last_closed": last_closed,
        "prev_closed": prev_closed,
        "ema20": ema20_15,
        "ema50": ema50_15,
        "rsi": rsi15,
        "atr": atr15,
        "adx": adx15,
        "vol_ratio": vol_ratio,
        "body_ratio": body_ratio,
        "last_move_pct": last_move_pct,
        "low_10": low_10,
        "high_10": high_10,
        "low_15": low_15,
        "high_15": high_15,
        "low_20": low_20,
        "high_20": high_20,
        "box_width_pct": box_width_pct,
        "momentum_5m_up": momentum_5m_up,
        "momentum_5m_dn": momentum_5m_dn,
        "regime": regime,
    }


def evaluate_entry(symbol, m):
    price = m["price"]
    regime = m["regime"]
    rsi = m["rsi"]
    atr = m["atr"]
    last_c = m["last_closed"]
    prev_c = m["prev_closed"]

    if regime in ("GEJOLAK_LIAR", "DATAR_SEMPIT"):
        return None, f"Regime={regime} (ADX={m['adx']:.1f}, Kotak={m['box_width_pct']:.2f}%)"

    max_single_candle_pct = 0.70 if symbol == "BTC-USDT" else 1.40
    if m["last_move_pct"] > max_single_candle_pct and m["vol_ratio"] > 2.2:
        return None, f"Anti-Pucuk aktif (lonjakan 1 candle={m['last_move_pct']:.2f}%)"

    side = None
    sl = None
    tp = None
    tp_full = None

    if regime in ("TREN_KUAT", "TREN_MERAYAP"):
        bull_push = (
            price > m["ema20"]
            and last_c["close"] > last_c["open"]
            and m["body_ratio"] >= 0.30
            and price > prev_c["high"]
            and m["momentum_5m_up"]
            and rsi <= 72.0
        )
        bear_push = (
            price < m["ema20"]
            and last_c["close"] < last_c["open"]
            and m["body_ratio"] >= 0.30
            and price < prev_c["low"]
            and m["momentum_5m_dn"]
            and rsi >= 28.0
        )

        if bull_push:
            side = "LONG"
            sl = min(m["low_10"], price - 1.2 * atr)
            raw_target = m["high_20"] if regime == "TREN_KUAT" else m["high_15"]
            if raw_target <= price * 1.0035:
                raw_target = price + (2.5 * atr if regime == "TREN_KUAT" else 1.8 * atr)
            tp_full = raw_target
            tp = raw_target if regime == "TREN_KUAT" else price + (raw_target - price) * TP_RATIO_NON_STRONG

        elif bear_push:
            side = "SHORT"
            sl = max(m["high_10"], price + 1.2 * atr)
            raw_target = m["low_20"] if regime == "TREN_KUAT" else m["low_15"]
            if raw_target >= price * 0.9965:
                raw_target = price - (2.5 * atr if regime == "TREN_KUAT" else 1.8 * atr)
            tp_full = raw_target
            tp = raw_target if regime == "TREN_KUAT" else price - (price - raw_target) * TP_RATIO_NON_STRONG

    elif regime == "DATAR_LEBAR":
        box_span = m["high_15"] - m["low_15"]
        pos_in_box = (price - m["low_15"]) / box_span if box_span > 0 else 0.5
        if pos_in_box <= 0.30 and rsi <= 38.0 and last_c["close"] >= last_c["open"]:
            side = "LONG"
            sl = m["low_15"] - 0.6 * atr
            tp_full = m["high_15"]
            tp = price + (m["high_15"] - price) * TP_RATIO_NON_STRONG
        elif pos_in_box >= 0.70 and rsi >= 62.0 and last_c["close"] <= last_c["open"]:
            side = "SHORT"
            sl = m["high_15"] + 0.6 * atr
            tp_full = m["low_15"]
            tp = price - (price - m["low_15"]) * TP_RATIO_NON_STRONG

    if not side:
        return None, f"Regime={regime} (ADX={m['adx']:.1f}, RSI={rsi:.1f}) -> Belum ada pemicu valid"

    reward_pct = abs(tp - price) / price * 100.0
    risk_pct = abs(price - sl) / price * 100.0
    min_required_pct = ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT

    if reward_pct < min_required_pct:
        return None, f"Profit ({reward_pct:.2f}%) < Fee+Margin ({min_required_pct:.2f}%)"
    if reward_pct < risk_pct * 1.15:
        return None, f"Rasio TP/SL kurang ({reward_pct:.2f}% vs {risk_pct:.2f}%)"

    return {
        "side": side,
        "entry": price,
        "sl": sl,
        "tp": tp,
        "tp_full": tp_full,
        "regime": regime,
        "reward_pct": reward_pct,
        "risk_pct": risk_pct,
    }, "OK"


def dynamic_manage_position(symbol, live_pos, pos_state, m, contract):
    side = live_pos["side"]
    qty = live_pos["qty"]
    entry = pos_state.get("entry", live_pos["entryPrice"])
    sl = pos_state.get("sl")
    tp = pos_state.get("tp")
    regime_open = pos_state.get("regime", "TREN_MERAYAP")
    regime_now = m["regime"]
    price = m["price"]
    atr = m["atr"]
    last_c = m["last_closed"]
    price_prec = contract["pricePrecision"]
    qty_prec = contract["quantityPrecision"]

    logs = []
    updated = False

    strong_against = False
    if side == "LONG":
        if (
            regime_now == "TREN_KUAT"
            and price < m["ema20"]
            and last_c["close"] < last_c["open"]
            and m["body_ratio"] >= 0.50
            and m["vol_ratio"] >= 1.4
            and m["momentum_5m_dn"]
        ):
            strong_against = True
    else:
        if (
            regime_now == "TREN_KUAT"
            and price > m["ema20"]
            and last_c["close"] > last_c["open"]
            and m["body_ratio"] >= 0.50
            and m["vol_ratio"] >= 1.4
            and m["momentum_5m_up"]
        ):
            strong_against = True

    if strong_against:
        close_position_market(symbol, side, qty, qty_prec)
        send_telegram(
            f"[TUTUP DINAMIS 5M] {symbol} ({side})\n"
            f"Arah pasar resmi berbalik TREN_KUAT berlawanan arah di {price}."
        )
        return "CLOSED_REVERSAL", "Pasar berbalik TREN_KUAT melawan posisi -> Ditutup segera"

    if tp and entry:
        total_dist = abs(tp - entry)
        curr_dist = (price - entry) if side == "LONG" else (entry - price)
        progress = (curr_dist / total_dist) if total_dist > 0 else 0.0

        if progress >= 0.60:
            sharp_back = (
                (side == "LONG" and last_c["close"] < last_c["open"] and m["body_ratio"] >= 0.55 and m["vol_ratio"] >= 1.3 and m["momentum_5m_dn"])
                or (side == "SHORT" and last_c["close"] > last_c["open"] and m["body_ratio"] >= 0.55 and m["vol_ratio"] >= 1.3 and m["momentum_5m_up"])
            )
            if sharp_back and curr_dist > 0:
                close_position_market(symbol, side, qty, qty_prec)
                send_telegram(
                    f"[PENGAMAN 60%] {symbol} ({side})\n"
                    f"Perjalanan {progress*100:.0f}% dan tenaga berbalik deras di {price}. Profit diamankan."
                )
                return "CLOSED_60", f"Pengaman 60% aktif (progress={progress*100:.0f}%), tenaga berbalik -> Tutup"

    new_sl = sl
    new_tp = tp
    new_regime = regime_open

    if regime_open != "TREN_KUAT" and regime_now == "TREN_KUAT":
        aligned = (side == "LONG" and price > m["ema20"] and m["momentum_5m_up"]) or (
            side == "SHORT" and price < m["ema20"] and m["momentum_5m_dn"]
        )
        if aligned:
            new_regime = "TREN_KUAT"
            if side == "LONG":
                new_tp = max(tp or 0.0, m["high_20"], price + 2.5 * atr)
                be_sl = max(entry * 1.0012, price - 0.8 * atr)
                if new_sl is None or be_sl > new_sl:
                    new_sl = be_sl
            else:
                new_tp = min(tp or price, m["low_20"], price - 2.5 * atr)
                be_sl = min(entry * 0.9988, price + 0.8 * atr)
                if new_sl is None or be_sl < new_sl:
                    new_sl = be_sl
            logs.append(f"Upgrade SHOOT TREN_KUAT -> TP diperluas ke {round(new_tp, price_prec)}")
            updated = True

    if new_regime == "TREN_KUAT":
        if side == "LONG":
            trail_sl = price - 0.85 * atr
            if trail_sl > entry * 1.001 and (new_sl is None or trail_sl > new_sl):
                new_sl = trail_sl
                logs.append(f"Trailing SL maju ke {round(new_sl, price_prec)}")
                updated = True
            if price >= (new_tp or price) * 0.998:
                new_tp = max(m["high_20"], price + 2.0 * atr)
                logs.append(f"TP TREN_KUAT digeser lanjut ke {round(new_tp, price_prec)}")
                updated = True
        else:
            trail_sl = price + 0.85 * atr
            if trail_sl < entry * 0.999 and (new_sl is None or trail_sl < new_sl):
                new_sl = trail_sl
                logs.append(f"Trailing SL maju ke {round(new_sl, price_prec)}")
                updated = True
            if price <= (new_tp or price) * 1.002:
                new_tp = min(m["low_20"], price - 2.0 * atr)
                logs.append(f"TP TREN_KUAT digeser lanjut ke {round(new_tp, price_prec)}")
                updated = True
    else:
        if side == "LONG":
            struct_sl = min(m["low_10"], price - 1.1 * atr)
            if new_sl is not None and struct_sl > new_sl and struct_sl < price * 0.9985:
                new_sl = struct_sl
                logs.append(f"SL dinamis maju ke {round(new_sl, price_prec)}")
                updated = True

            struct_tp = entry + (m["high_15"] - entry) * TP_RATIO_NON_STRONG
            min_tp = entry * (1.0 + (ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT) / 100.0)
            if struct_tp >= min_tp and struct_tp > price * 1.0015:
                if new_tp is None or abs(struct_tp - new_tp) / new_tp > 0.0015:
                    new_tp = struct_tp
                    logs.append(f"TP 90% struktur baru di {round(new_tp, price_prec)}")
                    updated = True
        else:
            struct_sl = max(m["high_10"], price + 1.1 * atr)
            if new_sl is not None and struct_sl < new_sl and struct_sl > price * 1.0015:
                new_sl = struct_sl
                logs.append(f"SL dinamis maju ke {round(new_sl, price_prec)}")
                updated = True

            struct_tp = entry - (entry - m["low_15"]) * TP_RATIO_NON_STRONG
            max_tp = entry * (1.0 - (ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT) / 100.0)
            if struct_tp <= max_tp and struct_tp < price * 0.9985:
                if new_tp is None or abs(struct_tp - new_tp) / new_tp > 0.0015:
                    new_tp = struct_tp
                    logs.append(f"TP 90% struktur baru di {round(new_tp, price_prec)}")
                    updated = True

    if updated:
        cancel_symbol_orders(symbol, order_types=["STOP", "TAKE_PROFIT"])
        if new_sl is not None:
            place_protection_order(symbol, side, qty, new_sl, "STOP_MARKET", price_prec, qty_prec)
        if new_tp is not None:
            place_protection_order(symbol, side, qty, new_tp, "TAKE_PROFIT_MARKET", price_prec, qty_prec)

        pos_state["sl"] = round(new_sl, price_prec) if new_sl is not None else None
        pos_state["tp"] = round(new_tp, price_prec) if new_tp is not None else None
        pos_state["regime"] = new_regime
        pos_state["last_update"] = now_wib_str()

        msg_detail = " | ".join(logs)
        send_telegram(
            f"[UPDATE 5M] {symbol} ({side})\n"
            f"Regime: {new_regime} | Harga: {price}\n"
            f"{msg_detail}"
        )
        return "UPDATED", msg_detail

    return "HOLD", f"Posisi {side} aktif (PnL={live_pos['unrealizedProfit']:+.4f} USDT, Regime={regime_now})"


def write_weekly_report(state, avail_bal, equity):
    stats = state["stats"]
    if stats["initial_balance"] <= 0 and equity > 0:
        stats["initial_balance"] = equity
    if equity > stats["peak_equity"]:
        stats["peak_equity"] = equity
    if stats["peak_equity"] > 0 and equity > 0:
        dd = (stats["peak_equity"] - equity) / stats["peak_equity"] * 100.0
        if dd > stats["max_drawdown_pct"]:
            stats["max_drawdown_pct"] = dd

    total_closed = stats["closed_trades"]
    wins = stats["wins"]
    losses = stats["losses"]
    win_rate = (wins / total_closed * 100.0) if total_closed > 0 else 0.0
    pf = (stats["gross_profit"] / stats["gross_loss"]) if stats["gross_loss"] > 0 else (99.0 if stats["gross_profit"] > 0 else 0.0)
    net_pnl = stats["gross_profit"] - stats["gross_loss"] - stats["total_fees"]

    lines = [
        "==========================================================",
        "LAPORAN AUDIT BOT TRADING BINGX (6 WAJAH PASAR + DINAMIS 5M)",
        f"UPDATE TERAKHIR     : {now_wib_str()}",
        "==========================================================",
        f"Modal Awal Uji Coba : {stats['initial_balance']:.4f} USDT",
        f"Ekuitas Saat Ini    : {equity:.4f} USDT",
        f"Saldo Tersedia      : {avail_bal:.4f} USDT",
        "----------------------------------------------------------",
        f"Total Transaksi Tutup : {total_closed} (Menang: {wins} | Kalah: {losses})",
        f"Win Rate              : {win_rate:.2f}%",
        f"Profit Factor         : {pf:.2f}",
        f"Total Profit Kotor    : +{stats['gross_profit']:.4f} USDT",
        f"Total Rugi Kotor      : -{stats['gross_loss']:.4f} USDT",
        f"Total Biaya Fee       : -{stats['total_fees']:.4f} USDT",
        f"Net PnL Tercatat      : {net_pnl:+.4f} USDT",
        f"Max Drawdown          : {stats['max_drawdown_pct']:.2f}%",
        "==========================================================",
        "RIWAYAT TRANSAKSI TERAKHIR:",
    ]
    for h in stats["history"][-25:]:
        lines.append(f"- {h}")
    if not stats["history"]:
        lines.append("- Belum ada riwayat tercatat.")

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run():
    print(f"[{now_wib_str()}] Memulai putaran Bot BingX Dinamis 5M...")
    if not API_KEY or not SECRET_KEY:
        print("API Key BingX belum diatur di Secrets.")
        return

    state = load_state()
    avail_bal, equity = get_account_balance()
    print(f"Saldo Tersedia: {avail_bal:.4f} USDT | Ekuitas: {equity:.4f} USDT")

    if equity > 0 and state["stats"]["initial_balance"] <= 0:
        state["stats"]["initial_balance"] = equity

    active_positions = get_open_positions()

    for sym in list(state["positions"].keys()):
        if sym not in active_positions:
            pinfo = state["positions"].pop(sym)
            opened_ms = pinfo.get("opened_ms", int((time.time() - 86400) * 1000))
            pnl, fee = fetch_recent_realized_pnl(sym, opened_ms - 60000)
            net = pnl - fee
            state["stats"]["closed_trades"] += 1
            state["stats"]["total_fees"] += fee
            if net >= 0:
                state["stats"]["wins"] += 1
                state["stats"]["gross_profit"] += pnl
                tag = "MENANG"
            else:
                state["stats"]["losses"] += 1
                state["stats"]["gross_loss"] += abs(pnl)
                tag = "KALAH"
            rec = f"[{now_wib_str()}] TUTUP {pinfo.get('side')} {sym} -> {tag} (PnL={pnl:+.4f}, Fee={fee:.4f})"
            state["stats"]["history"].append(rec)
            print(rec)
            send_telegram(rec)

    for sym in SYMBOLS:
        lev = LEVERAGE_MAP.get(sym, 4)
        contract = get_contract_info(sym)
        price_prec = contract["pricePrecision"]
        qty_prec = contract["quantityPrecision"]

        c15 = get_klines(sym, "15m", 120)
        c5 = get_klines(sym, "5m", 60)
        c1h = get_klines(sym, "1h", 80)

        if len(c15) < 35 or len(c5) < 35 or len(c1h) < 35:
            print(f"{sym}: Data candle belum lengkap setelah retry, melewati putaran ini.")
            continue

        market = analyze_market(c15, c5, c1h)

        if sym in active_positions:
            live_p = active_positions[sym]
            if sym not in state["positions"]:
                state["positions"][sym] = {
                    "side": live_p["side"],
                    "entry": live_p["entryPrice"],
                    "sl": None,
                    "tp": None,
                    "regime": market["regime"],
                    "opened_ms": int(time.time() * 1000),
                }
            status, detail = dynamic_manage_position(sym, live_p, state["positions"][sym], market, contract)
            print(f"{sym}: [{status}] {detail}")
            continue

        if len(active_positions) >= MAX_OPEN_POSITIONS:
            print(f"{sym}: Batas maksimal posisi terbuka ({MAX_OPEN_POSITIONS}) tercapai.")
            continue

        avail_bal, equity = get_account_balance()
        margin_alloc = equity * RISK_PER_TRADE
        if avail_bal < margin_alloc or margin_alloc < 1.5:
            print(f"{sym}: Saldo tersedia ({avail_bal:.2f} USDT) tidak cukup untuk alokasi {margin_alloc:.2f} USDT.")
            continue

        signal, reason = evaluate_entry(sym, market)
        if not signal:
            print(f"{sym}: {reason}")
            continue

        ensure_margin_and_leverage(sym, lev)
        notional = margin_alloc * lev
        raw_qty = notional / signal["entry"]
        qty = round(raw_qty, qty_prec)

        if qty < contract["minQty"]:
            print(f"{sym}: Ukuran lot ({qty}) di bawah batas minimal ({contract['minQty']}).")
            continue

        res = place_market_order(
            sym,
            signal["side"],
            qty,
            signal["sl"],
            signal["tp"],
            price_prec,
            qty_prec
        )
        if res and res.get("code") == 0:
            sl_r = round(signal["sl"], price_prec)
            tp_r = round(signal["tp"], price_prec)
            state["positions"][sym] = {
                "side": signal["side"],
                "entry": round(signal["entry"], price_prec),
                "sl": sl_r,
                "tp": tp_r,
                "regime": signal["regime"],
                "opened_ms": int(time.time() * 1000),
            }
            active_positions[sym] = {"side": signal["side"], "qty": qty, "entryPrice": signal["entry"]}
            msg = (
                f"[{now_wib_str()}] BUKA {signal['side']} {sym} ({lev}x {MARGIN_MODE}) | "
                f"Regime={signal['regime']} | Entry={round(signal['entry'], price_prec)} | "
                f"SL={sl_r} | TP={tp_r} | EstProfit={signal['reward_pct']:.2f}%"
            )
            print(msg)
            send_telegram(msg)
        else:
            print(f"{sym}: Gagal membuka order -> {res}")

    avail_bal, equity = get_account_balance()
    write_weekly_report(state, avail_bal, equity)
    save_state(state)
    print(f"[{now_wib_str()}] Putaran selesai.")


if __name__ == "__main__":
    run()
