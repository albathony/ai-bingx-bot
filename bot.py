import os
import time
import hmac
import hashlib
import json
import math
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
    "1000PEPE-USDT": 4
}
MARGIN_MODE = "ISOLATED"
RISK_PER_TRADE = 0.25
MAX_OPEN_POSITIONS = 2

TAKER_FEE_RATE = 0.0005
ROUND_TRIP_FEE_PCT = TAKER_FEE_RATE * 2 * 100.0
MIN_NET_PROFIT_PCT = 0.25

STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"
WIB = timezone(timedelta(hours=7))


def now_wib():
    return datetime.now(WIB)


def log_msg(text):
    ts = now_wib().strftime("%Y-%m-%d %H:%M:%S WIB")
    print(f"[{ts}] {text}", flush=True)


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML"
        }
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        log_msg(f"Gagal kirim Telegram: {e}")


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"positions": {}, "stats": {"total_trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "total_fees": 0.0, "net_pnl": 0.0}}


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log_msg(f"Gagal simpan state: {e}")


def append_weekly_report(line):
    try:
        ts = now_wib().strftime("%Y-%m-%d %H:%M:%S WIB")
        with open(REPORT_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {line}\n")
    except Exception as e:
        log_msg(f"Gagal tulis laporan mingguan: {e}")


def sign_query(params):
    query = "&".join([f"{k}={params[k]}" for k in sorted(params.keys())])
    signature = hmac.new(SECRET_KEY.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={signature}"


def bingx_request(method, path, params=None, signed=True, retries=3):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    for attempt in range(retries):
        try:
            req_params = dict(params)
            if signed:
                req_params["timestamp"] = int(time.time() * 1000)
                req_params["recvWindow"] = 5000
                query_str = sign_query(req_params)
            else:
                query_str = "&".join([f"{k}={req_params[k]}" for k in sorted(req_params.keys())])
            url = f"{BASE_URL}{path}?{query_str}" if query_str else f"{BASE_URL}{path}"
            if method == "GET":
                resp = requests.get(url, headers=headers, timeout=12)
            elif method == "POST":
                resp = requests.post(url, headers=headers, timeout=12)
            elif method == "DELETE":
                resp = requests.delete(url, headers=headers, timeout=12)
            else:
                return None
            if resp.status_code == 200:
                data = resp.json()
                if data.get("code", 0) == 0:
                    return data
                if attempt < retries - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                return data
            if attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def get_account_balance():
    data = bingx_request("GET", "/openApi/swap/v2/user/balance", {})
    if not data or data.get("code") != 0:
        return 0.0, 0.0
    bal_obj = data.get("data", {}).get("balance", {})
    if isinstance(bal_obj, list):
        for item in bal_obj:
            if item.get("asset") == "USDT":
                return float(item.get("availableMargin", 0)), float(item.get("equity", 0))
    elif isinstance(bal_obj, dict):
        return float(bal_obj.get("availableMargin", 0)), float(bal_obj.get("equity", 0))
    return 0.0, 0.0


def get_contract_specs():
    data = bingx_request("GET", "/openApi/swap/v2/quote/contracts", {}, signed=False, retries=3)
    specs = {}
    if data and data.get("code") == 0:
        for c in data.get("data", []):
            sym = c.get("symbol")
            if sym in SYMBOLS:
                specs[sym] = {
                    "quantityPrecision": int(c.get("quantityPrecision", 3)),
                    "pricePrecision": int(c.get("pricePrecision", 4)),
                    "minQty": float(c.get("tradeMinQuantity", 0.001)),
                    "minUSDT": float(c.get("tradeMinUSDT", 5.0))
                }
    return specs


def ensure_margin_and_leverage(symbol, leverage):
    bingx_request("POST", "/openApi/swap/v2/trade/marginType", {
        "symbol": symbol,
        "marginType": MARGIN_MODE
    })
    for side in ["LONG", "SHORT"]:
        bingx_request("POST", "/openApi/swap/v2/trade/leverage", {
            "symbol": symbol,
            "side": side,
            "leverage": leverage
        })


def get_klines(symbol, interval, limit=100, retries=4):
    last_err = "unknown"
    for attempt in range(retries):
        try:
            params = {
                "symbol": symbol,
                "interval": interval,
                "limit": limit
            }
            data = bingx_request("GET", "/openApi/swap/v3/quote/klines", params, signed=False, retries=1)
            if not data:
                data = bingx_request("GET", "/openApi/swap/v2/quote/klines", params, signed=False, retries=1)
            if data and data.get("code") == 0:
                raw = data.get("data", [])
                if isinstance(raw, list) and len(raw) >= 30:
                    candles = []
                    for item in raw:
                        if isinstance(item, dict):
                            candles.append({
                                "time": int(item.get("time", 0)),
                                "open": float(item.get("open", 0)),
                                "high": float(item.get("high", 0)),
                                "low": float(item.get("low", 0)),
                                "close": float(item.get("close", 0)),
                                "volume": float(item.get("volume", 0))
                            })
                        elif isinstance(item, list) and len(item) >= 6:
                            candles.append({
                                "time": int(item[0]),
                                "open": float(item[1]),
                                "high": float(item[2]),
                                "low": float(item[3]),
                                "close": float(item[4]),
                                "volume": float(item[5])
                            })
                    candles.sort(key=lambda x: x["time"])
                    if len(candles) >= 30:
                        return candles, None
                    last_err = f"jumlah_candle_kurang({len(candles)})"
                else:
                    last_err = f"list_kosong_atau_pendek({len(raw) if isinstance(raw, list) else 0})"
            else:
                last_err = f"api_code={data.get('code') if data else 'None'}"
        except Exception as e:
            last_err = str(e)
        if attempt < retries - 1:
            time.sleep(0.5 * (2 ** attempt))
    return [], last_err


def get_open_positions():
    data = bingx_request("GET", "/openApi/swap/v2/user/positions", {})
    active = {}
    if data and data.get("code") == 0:
        for p in data.get("data", []):
            sym = p.get("symbol")
            amt = float(p.get("positionAmt", 0))
            if sym in SYMBOLS and abs(amt) > 0:
                side = p.get("positionSide", "LONG" if amt > 0 else "SHORT")
                active[sym] = {
                    "symbol": sym,
                    "side": side,
                    "amt": abs(amt),
                    "entryPrice": float(p.get("avgPrice", 0)),
                    "unrealizedProfit": float(p.get("unrealizedProfit", 0)),
                    "leverage": int(float(p.get("leverage", LEVERAGE_MAP.get(sym, 4))))
                }
    return active


def place_market_order(symbol, side, position_side, quantity, stop_loss=None, take_profit=None, price_prec=4):
    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": quantity
    }
    if stop_loss is not None:
        params["stopLoss"] = json.dumps({
            "type": "STOP_MARKET",
            "stopPrice": round(stop_loss, price_prec),
            "price": round(stop_loss, price_prec),
            "workingType": "MARK_PRICE"
        })
    if take_profit is not None:
        params["takeProfit"] = json.dumps({
            "type": "TAKE_PROFIT_MARKET",
            "stopPrice": round(take_profit, price_prec),
            "price": round(take_profit, price_prec),
            "workingType": "MARK_PRICE"
        })
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params)


def close_market_position(symbol, position_side, quantity):
    close_side = "SELL" if position_side == "LONG" else "BUY"
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": quantity
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params)


def cancel_all_open_orders(symbol):
    bingx_request("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": symbol})


def update_sl_tp_orders(symbol, position_side, quantity, new_sl=None, new_tp=None, price_prec=4):
    cancel_all_open_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    if new_sl is not None:
        bingx_request("POST", "/openApi/swap/v2/trade/order", {
            "symbol": symbol,
            "side": close_side,
            "positionSide": position_side,
            "type": "STOP_MARKET",
            "quantity": quantity,
            "stopPrice": round(new_sl, price_prec),
            "workingType": "MARK_PRICE"
        })
    if new_tp is not None:
        bingx_request("POST", "/openApi/swap/v2/trade/order", {
            "symbol": symbol,
            "side": close_side,
            "positionSide": position_side,
            "type": "TAKE_PROFIT_MARKET",
            "quantity": quantity,
            "stopPrice": round(new_tp, price_prec),
            "workingType": "MARK_PRICE"
        })


def calc_ema(values, period):
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def calc_atr(candles, period=14):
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


def calc_adx(candles, period=14):
    if len(candles) < period * 2 + 2:
        return 20.0
    plus_dm = []
    minus_dm = []
    tr_list = []
    for i in range(1, len(candles)):
        up_move = candles[i]["high"] - candles[i - 1]["high"]
        down_move = candles[i - 1]["low"] - candles[i]["low"]
        pdm = up_move if (up_move > down_move and up_move > 0) else 0.0
        mdm = down_move if (down_move > up_move and down_move > 0) else 0.0
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        plus_dm.append(pdm)
        minus_dm.append(mdm)
        tr_list.append(tr)

    atr_s = sum(tr_list[:period])
    pdm_s = sum(plus_dm[:period])
    mdm_s = sum(minus_dm[:period])
    dx_values = []

    for i in range(period, len(tr_list)):
        atr_s = atr_s - (atr_s / period) + tr_list[i]
        pdm_s = pdm_s - (pdm_s / period) + plus_dm[i]
        mdm_s = mdm_s - (mdm_s / period) + minus_dm[i]
        if atr_s == 0:
            continue
        pdi = 100.0 * (pdm_s / atr_s)
        mdi = 100.0 * (mdm_s / atr_s)
        denom = pdi + mdi
        if denom == 0:
            dx_values.append(0.0)
        else:
            dx_values.append(100.0 * abs(pdi - mdi) / denom)

    if not dx_values:
        return 20.0
    if len(dx_values) < period:
        return sum(dx_values) / len(dx_values)
    adx = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    return adx


def analyze_candle_anatomy(c):
    full_range = c["high"] - c["low"]
    if full_range <= 0:
        return {"body_ratio": 0.0, "is_bull": False, "is_bear": False, "upper_wick_ratio": 0.0, "lower_wick_ratio": 0.0}
    body = abs(c["close"] - c["open"])
    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]
    return {
        "body_ratio": body / full_range,
        "is_bull": c["close"] > c["open"],
        "is_bear": c["close"] < c["open"],
        "upper_wick_ratio": upper_wick / full_range,
        "lower_wick_ratio": lower_wick / full_range
    }


def evaluate_momentum(c15, c5):
    last15 = c15[-1]
    prev15 = c15[-2]
    vols15 = [x["volume"] for x in c15[-12:-1]]
    avg_vol15 = sum(vols15) / len(vols15) if vols15 else 1.0
    vol_ratio = last15["volume"] / avg_vol15 if avg_vol15 > 0 else 1.0

    last5 = c5[-1]
    prev5 = c5[-2]
    c5_bull = last5["close"] > last5["open"] and last5["close"] >= prev5["close"]
    c5_bear = last5["close"] < last5["open"] and last5["close"] <= prev5["close"]

    anat = analyze_candle_anatomy(last15)
    strong_bull = anat["is_bull"] and anat["body_ratio"] >= 0.45 and vol_ratio >= 1.15 and c5_bull
    strong_bear = anat["is_bear"] and anat["body_ratio"] >= 0.45 and vol_ratio >= 1.15 and c5_bear
    fading_bull = anat["is_bear"] or anat["upper_wick_ratio"] >= 0.45 or not c5_bull
    fading_bear = anat["is_bull"] or anat["lower_wick_ratio"] >= 0.45 or not c5_bear

    return {
        "vol_ratio": vol_ratio,
        "body_ratio": anat["body_ratio"],
        "strong_bull": strong_bull,
        "strong_bear": strong_bear,
        "fading_bull": fading_bull,
        "fading_bear": fading_bear,
        "last15_bull": anat["is_bull"],
        "last15_bear": anat["is_bear"],
        "c5_bull": c5_bull,
        "c5_bear": c5_bear
    }


def build_ladder_levels(c15, c1h):
    short_window = c15[-16:]
    day_window = c15[-96:] if len(c15) >= 96 else c15
    macro_window = c1h[-48:] if len(c1h) >= 48 else c1h

    l10_low = min(x["low"] for x in short_window)
    l10_high = max(x["high"] for x in short_window)

    l15_low = min(x["low"] for x in day_window)
    l15_high = max(x["high"] for x in day_window)

    l20_low = min(x["low"] for x in macro_window)
    l20_high = max(x["high"] for x in macro_window)

    return {
        "short_low": l10_low,
        "short_high": l10_high,
        "day_low": l15_low,
        "day_high": l15_high,
        "macro_low": l20_low,
        "macro_high": l20_high
    }


def detect_market_regime(c15, atr15, adx15, ladder):
    price = c15[-1]["close"]
    last_range = c15[-1]["high"] - c15[-1]["low"]
    prev_range = c15[-2]["high"] - c15[-2]["low"]

    if atr15 > 0 and (last_range > 2.5 * atr15 or prev_range > 2.5 * atr15):
        return "GEJOLAK_LIAR"

    box_width_pct = ((ladder["short_high"] - ladder["short_low"]) / price) * 100.0 if price > 0 else 0.0
    if box_width_pct < 0.55 and adx15 < 22:
        return "DATAR_SEMPIT"

    if adx15 < 20 and box_width_pct >= 0.55:
        return "DATAR_LEBAR"

    closes = [x["close"] for x in c15[-30:]]
    ema20 = calc_ema(closes, 20)
    if adx15 >= 25:
        return "TREN_KUAT"

    if abs(price - ema20) / price > 0.001:
        return "TREN_MERAYAP"

    return "DATAR_LEBAR" if box_width_pct >= 0.55 else "DATAR_SEMPIT"


def check_anti_pucuk(symbol, c15, side):
    last = c15[-1]
    candle_move_pct = abs(last["close"] - last["open"]) / last["open"] * 100.0 if last["open"] > 0 else 0.0
    max_spike = 0.65 if "BTC" in symbol else 1.25
    if candle_move_pct > max_spike:
        return False, f"Candle terakhir terlalu panjang ({candle_move_pct:.2f}% > {max_spike}%)"
    anat = analyze_candle_anatomy(last)
    if side == "LONG" and anat["upper_wick_ratio"] > 0.50:
        return False, "Ekor atas terlalu panjang (penolakan di puncak)"
    if side == "SHORT" and anat["lower_wick_ratio"] > 0.50:
        return False, "Ekor bawah terlalu panjang (penolakan di dasar)"
    return True, "OK"


def generate_entry_signal(symbol, c15, c5, c1h):
    price = c15[-1]["close"]
    atr15 = calc_atr(c15, 14)
    adx15 = calc_adx(c15, 14)
    ladder = build_ladder_levels(c15, c1h)
    regime = detect_market_regime(c15, atr15, adx15, ladder)
    mom = evaluate_momentum(c15, c5)

    closes = [x["close"] for x in c15[-35:]]
    ema20 = calc_ema(closes, 20)

    if regime == "GEJOLAK_LIAR":
        return None, f"Regime={regime} (Jarum ekstrem > 2.5x ATR, tunda masuk)"

    if regime == "DATAR_SEMPIT":
        return None, f"Regime={regime} (Kotak terlalu sempit untuk menutup fee)"

    signal = None

    if regime == "DATAR_LEBAR":
        box_span = ladder["short_high"] - ladder["short_low"]
        pos_in_box = (price - ladder["short_low"]) / box_span if box_span > 0 else 0.5
        if pos_in_box <= 0.25 and (mom["last15_bull"] or mom["c5_bull"]):
            ok, reason = check_anti_pucuk(symbol, c15, "LONG")
            if not ok:
                return None, f"Regime={regime} | {reason}"
            sl = ladder["short_low"] - (0.35 * atr15)
            tp15 = ladder["short_low"] + (0.88 * box_span)
            tp20 = tp15
            signal = {
                "side": "LONG",
                "regime": regime,
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp20,
                "allow_extend": False,
                "atr": atr15
            }
        elif pos_in_box >= 0.75 and (mom["last15_bear"] or mom["c5_bear"]):
            ok, reason = check_anti_pucuk(symbol, c15, "SHORT")
            if not ok:
                return None, f"Regime={regime} | {reason}"
            sl = ladder["short_high"] + (0.35 * atr15)
            tp15 = ladder["short_high"] - (0.88 * box_span)
            tp20 = tp15
            signal = {
                "side": "SHORT",
                "regime": regime,
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp20,
                "allow_extend": False,
                "atr": atr15
            }

    else:
        prev2_high = max(c15[-2]["high"], c15[-3]["high"])
        prev2_low = min(c15[-2]["low"], c15[-3]["low"])

        if price > ema20 and (price > prev2_high or (mom["last15_bull"] and mom["body_ratio"] >= 0.32 and mom["c5_bull"])):
            ok, reason = check_anti_pucuk(symbol, c15, "LONG")
            if not ok:
                return None, f"Regime={regime} | {reason}"
            sl = min(ladder["short_low"], price - (1.2 * atr15))
            tp15 = ladder["day_high"] if ladder["day_high"] > price * 1.0035 else price + (1.8 * atr15)
            tp20 = ladder["macro_high"] if ladder["macro_high"] > tp15 * 1.002 else tp15 + (1.2 * atr15)
            signal = {
                "side": "LONG",
                "regime": regime,
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp20,
                "allow_extend": (regime == "TREN_KUAT"),
                "atr": atr15
            }

        elif price < ema20 and (price < prev2_low or (mom["last15_bear"] and mom["body_ratio"] >= 0.32 and mom["c5_bear"])):
            ok, reason = check_anti_pucuk(symbol, c15, "SHORT")
            if not ok:
                return None, f"Regime={regime} | {reason}"
            sl = max(ladder["short_high"], price + (1.2 * atr15))
            tp15 = ladder["day_low"] if ladder["day_low"] < price * 0.9965 else price - (1.8 * atr15)
            tp20 = ladder["macro_low"] if ladder["macro_low"] < tp15 * 0.998 else tp15 - (1.2 * atr15)
            signal = {
                "side": "SHORT",
                "regime": regime,
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp20,
                "allow_extend": (regime == "TREN_KUAT"),
                "atr": atr15
            }

    if not signal:
        return None, f"Regime={regime} (ADX={adx15:.1f}) -> Belum ada pemicu pantulan/dorongan"

    if signal["side"] == "LONG":
        reward_pct = ((signal["tp15"] - price) / price) * 100.0
        risk_pct = ((price - signal["sl"]) / price) * 100.0
    else:
        reward_pct = ((price - signal["tp15"]) / price) * 100.0
        risk_pct = ((signal["sl"] - price) / price) * 100.0

    required_pct = ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT
    if reward_pct < required_pct:
        return None, f"Regime={regime} | Batal: Potensi profit ({reward_pct:.2f}%) < batas fee+min ({required_pct:.2f}%)"

    if risk_pct <= 0 or reward_pct < risk_pct * 1.0:
        return None, f"Regime={regime} | Batal: Rasio reward ({reward_pct:.2f}%) < risiko SL ({risk_pct:.2f}%)"

    signal["reward_pct"] = reward_pct
    signal["risk_pct"] = risk_pct
    return signal, "OK"


def manage_active_position(symbol, pos, pos_state, c15, c5, price_prec):
    price = c15[-1]["close"]
    atr15 = calc_atr(c15, 14)
    mom = evaluate_momentum(c15, c5)

    side = pos["side"]
    entry = pos_state.get("entry", pos["entryPrice"])
    sl = pos_state.get("sl")
    tp15 = pos_state.get("tp15")
    tp20 = pos_state.get("tp20")
    allow_extend = pos_state.get("allow_extend", False)
    extended = pos_state.get("extended", False)
    mid_secured = pos_state.get("mid_secured", False)

    if not sl or not tp15:
        return pos_state

    if side == "LONG":
        total_dist = tp15 - entry
        cur_dist = price - entry
        progress = cur_dist / total_dist if total_dist > 0 else 0.0

        if not extended and progress >= 0.95:
            if allow_extend and mom["strong_bull"] and tp20 > tp15:
                loose_sl = max(entry * 1.0015, price - (0.7 * atr15))
                update_sl_tp_orders(symbol, side, pos["amt"], new_sl=loose_sl, new_tp=tp20, price_prec=price_prec)
                pos_state["sl"] = loose_sl
                pos_state["extended"] = True
                log_msg(f"{symbol} [15->20] Tenaga masih kuat! Lanjut ke Angka 20 ({tp20:.{price_prec}f}), SL awal longgar {loose_sl:.{price_prec}f}")
                send_telegram(f"🚀 <b>{symbol} LANJUT KE ANGKA 20</b>\nTenaga dorongan masih kuat di Angka 15.\nTarget baru: {tp20:.{price_prec}f}\nPengaman awal: {loose_sl:.{price_prec}f}")
            else:
                close_market_position(symbol, side, pos["amt"])
                log_msg(f"{symbol} [TUTUP 100% DI 15] Tenaga melandai, profit diamankan penuh di {price:.{price_prec}f}")
                send_telegram(f"✅ <b>{symbol} TAKE PROFIT 100% (ANGKA 15)</b>\nHarga: {price:.{price_prec}f}\nPnL Berjalan: {pos['unrealizedProfit']:.4f} USDT")
                return None

        elif extended:
            if mom["fading_bull"]:
                tight_sl = max(pos_state["sl"], tp15 * 0.999)
                if tight_sl > pos_state["sl"]:
                    update_sl_tp_orders(symbol, side, pos["amt"], new_sl=tight_sl, new_tp=tp20, price_prec=price_prec)
                    pos_state["sl"] = tight_sl
                    log_msg(f"{symbol} [KUNCI RAPAT AREA 15] Tenaga mulai melemah, SL dikunci rapat ke {tight_sl:.{price_prec}f}")

        elif not mid_secured and progress >= 0.60:
            if mom["strong_bear"]:
                close_market_position(symbol, side, pos["amt"])
                log_msg(f"{symbol} [PENGAMAN 60%] Tenaga berbalik deras di tengah jalan! Tutup awal di {price:.{price_prec}f}")
                send_telegram(f"🛡️ <b>{symbol} PENGAMAN TENGAH JALAN (60%)</b>\nTenaga berbalik deras menuju Angka 10.\nPosisi ditutup aman di {price:.{price_prec}f}")
                return None
            else:
                be_sl = entry * 1.0012
                if be_sl > sl:
                    update_sl_tp_orders(symbol, side, pos["amt"], new_sl=be_sl, new_tp=tp15, price_prec=price_prec)
                    pos_state["sl"] = be_sl
                    pos_state["mid_secured"] = True
                    log_msg(f"{symbol} [60% JALAN] Konsolidasi sehat, SL digeser aman ke Break-Even+ ({be_sl:.{price_prec}f})")

    else:
        total_dist = entry - tp15
        cur_dist = entry - price
        progress = cur_dist / total_dist if total_dist > 0 else 0.0

        if not extended and progress >= 0.95:
            if allow_extend and mom["strong_bear"] and tp20 < tp15:
                loose_sl = min(entry * 0.9985, price + (0.7 * atr15))
                update_sl_tp_orders(symbol, side, pos["amt"], new_sl=loose_sl, new_tp=tp20, price_prec=price_prec)
                pos_state["sl"] = loose_sl
                pos_state["extended"] = True
                log_msg(f"{symbol} [15->20] Tenaga turun masih kuat! Lanjut ke Angka 20 ({tp20:.{price_prec}f}), SL awal longgar {loose_sl:.{price_prec}f}")
                send_telegram(f"🚀 <b>{symbol} LANJUT KE ANGKA 20</b>\nTenaga dorongan turun masih kuat di Angka 15.\nTarget baru: {tp20:.{price_prec}f}\nPengaman awal: {loose_sl:.{price_prec}f}")
            else:
                close_market_position(symbol, side, pos["amt"])
                log_msg(f"{symbol} [TUTUP 100% DI 15] Tenaga melandai, profit diamankan penuh di {price:.{price_prec}f}")
                send_telegram(f"✅ <b>{symbol} TAKE PROFIT 100% (ANGKA 15)</b>\nHarga: {price:.{price_prec}f}\nPnL Berjalan: {pos['unrealizedProfit']:.4f} USDT")
                return None

        elif extended:
            if mom["fading_bear"]:
                tight_sl = min(pos_state["sl"], tp15 * 1.001)
                if tight_sl < pos_state["sl"]:
                    update_sl_tp_orders(symbol, side, pos["amt"], new_sl=tight_sl, new_tp=tp20, price_prec=price_prec)
                    pos_state["sl"] = tight_sl
                    log_msg(f"{symbol} [KUNCI RAPAT AREA 15] Tenaga turun mulai melemah, SL dikunci rapat ke {tight_sl:.{price_prec}f}")

        elif not mid_secured and progress >= 0.60:
            if mom["strong_bull"]:
                close_market_position(symbol, side, pos["amt"])
                log_msg(f"{symbol} [PENGAMAN 60%] Tenaga berbalik naik deras di tengah jalan! Tutup awal di {price:.{price_prec}f}")
                send_telegram(f"🛡️ <b>{symbol} PENGAMAN TENGAH JALAN (60%)</b>\nTenaga berbalik deras menuju Angka 10.\nPosisi ditutup aman di {price:.{price_prec}f}")
                return None
            else:
                be_sl = entry * 0.9988
                if be_sl < sl:
                    update_sl_tp_orders(symbol, side, pos["amt"], new_sl=be_sl, new_tp=tp15, price_prec=price_prec)
                    pos_state["sl"] = be_sl
                    pos_state["mid_secured"] = True
                    log_msg(f"{symbol} [60% JALAN] Konsolidasi sehat, SL digeser aman ke Break-Even+ ({be_sl:.{price_prec}f})")

    return pos_state


def run():
    log_msg("=== MEMULAI PUTARAN BOT TRADING (6-WAJAH PASAR | AUTO-RETRY) ===")
    if not API_KEY or not SECRET_KEY:
        log_msg("ERROR: BINGX_API_KEY atau BINGX_SECRET_KEY belum diatur.")
        return

    state = load_state()
    avail_usdt, equity_usdt = get_account_balance()
    log_msg(f"Saldo Tersedia: {avail_usdt:.4f} USDT | Ekuitas: {equity_usdt:.4f} USDT")

    specs = get_contract_specs()
    active_positions = get_open_positions()

    for sym in list(state.get("positions", {}).keys()):
        if sym not in active_positions:
            closed_info = state["positions"].pop(sym)
            pnl_est = equity_usdt - closed_info.get("equity_before", equity_usdt)
            stats = state.setdefault("stats", {"total_trades": 0, "wins": 0, "losses": 0, "gross_pnl": 0.0, "total_fees": 0.0, "net_pnl": 0.0})
            stats["total_trades"] += 1
            if pnl_est >= 0:
                stats["wins"] += 1
            else:
                stats["losses"] += 1
            stats["net_pnl"] += pnl_est
            win_rate = (stats["wins"] / stats["total_trades"] * 100.0) if stats["total_trades"] > 0 else 0.0
            summary_line = (
                f"TUTUP {sym} ({closed_info.get('side')}) | Regime={closed_info.get('regime')} | "
                f"Perubahan Ekuitas={pnl_est:+.4f} USDT | Total Trade={stats['total_trades']} | "
                f"WinRate={win_rate:.1f}% | NetPnL Kumulatif={stats['net_pnl']:+.4f} USDT"
            )
            log_msg(summary_line)
            append_weekly_report(summary_line)
            send_telegram(f"📊 <b>AUDIT TRANSAKSI SELESAI ({sym})</b>\n{summary_line}")

    for idx, sym in enumerate(SYMBOLS):
        if idx > 0:
            time.sleep(0.35)

        c15, err15 = get_klines(sym, "15m", 120)
        time.sleep(0.25)
        c5, err5 = get_klines(sym, "5m", 80)
        time.sleep(0.25)
        c1h, err1h = get_klines(sym, "1h", 60)

        if not c15 or not c5 or not c1h:
            log_msg(f"{sym}: Gagal ambil candle setelah 4x retry (15m={err15}, 5m={err5}, 1h={err1h}), melewati putaran ini.")
            continue

        spec = specs.get(sym, {"quantityPrecision": 3, "pricePrecision": 4, "minQty": 0.001, "minUSDT": 5.0})
        price_prec = spec["pricePrecision"]
        qty_prec = spec["quantityPrecision"]

        if sym in active_positions:
            pos = active_positions[sym]
            pos_state = state["positions"].get(sym, {
                "entry": pos["entryPrice"],
                "side": pos["side"],
                "sl": None,
                "tp15": None,
                "tp20": None,
                "allow_extend": False,
                "extended": False,
                "mid_secured": False
            })
            updated = manage_active_position(sym, pos, pos_state, c15, c5, price_prec)
            if updated is None:
                state["positions"].pop(sym, None)
            else:
                state["positions"][sym] = updated
            continue

        if len(active_positions) >= MAX_OPEN_POSITIONS:
            log_msg(f"{sym}: Slot posisi penuh ({len(active_positions)}/{MAX_OPEN_POSITIONS}).")
            continue

        signal, reason = generate_entry_signal(sym, c15, c5, c1h)
        if not signal:
            log_msg(f"{sym}: {reason}")
            continue

        leverage = LEVERAGE_MAP.get(sym, 4)
        ensure_margin_and_leverage(sym, leverage)

        avail_usdt, equity_usdt = get_account_balance()
        margin_to_use = equity_usdt * RISK_PER_TRADE
        if avail_usdt < margin_to_use:
            margin_to_use = avail_usdt * 0.95

        notional = margin_to_use * leverage
        if notional < spec["minUSDT"]:
            log_msg(f"{sym}: Notional ({notional:.2f} USDT) di bawah minimal kontrak ({spec['minUSDT']} USDT).")
            continue

        entry_price = signal["entry"]
        raw_qty = notional / entry_price
        factor = 10 ** qty_prec
        qty = math.floor(raw_qty * factor) / factor

        if qty < spec["minQty"]:
            log_msg(f"{sym}: Quantity ({qty}) di bawah minQty ({spec['minQty']}).")
            continue

        order_side = "BUY" if signal["side"] == "LONG" else "SELL"
        res = place_market_order(
            symbol=sym,
            side=order_side,
            position_side=signal["side"],
            quantity=qty,
            stop_loss=signal["sl"],
            take_profit=signal["tp15"],
            price_prec=price_prec
        )

        if res and res.get("code") == 0:
            state["positions"][sym] = {
                "entry": entry_price,
                "side": signal["side"],
                "regime": signal["regime"],
                "sl": round(signal["sl"], price_prec),
                "tp15": round(signal["tp15"], price_prec),
                "tp20": round(signal["tp20"], price_prec),
                "allow_extend": signal["allow_extend"],
                "extended": False,
                "mid_secured": False,
                "equity_before": equity_usdt,
                "opened_at": now_wib().strftime("%Y-%m-%d %H:%M:%S WIB")
            }
            active_positions[sym] = {"side": signal["side"], "amt": qty}
            msg = (
                f"BUKA {signal['side']} {sym} | Regime={signal['regime']} | Qty={qty} | "
                f"Entry={entry_price:.{price_prec}f} | SL={signal['sl']:.{price_prec}f} | "
                f"TP15={signal['tp15']:.{price_prec}f} | TP20={signal['tp20']:.{price_prec}f} | "
                f"EstProfit={signal['reward_pct']:.2f}% (Fee={ROUND_TRIP_FEE_PCT:.2f}%)"
            )
            log_msg(msg)
            append_weekly_report(msg)
            send_telegram(
                f"🟢 <b>ORDER BARU: {signal['side']} {sym} ({leverage}x {MARGIN_MODE})</b>\n"
                f"Wajah Pasar: <b>{signal['regime']}</b>\n"
                f"Entry: {entry_price:.{price_prec}f}\n"
                f"Stop Loss: {signal['sl']:.{price_prec}f} (-{signal['risk_pct']:.2f}%)\n"
                f"Target 15: {signal['tp15']:.{price_prec}f} (+{signal['reward_pct']:.2f}%)\n"
                f"Target 20: {signal['tp20']:.{price_prec}f}"
            )
        else:
            log_msg(f"{sym}: Gagal eksekusi order -> {res}")

    save_state(state)
    log_msg("=== SELESAI PUTARAN BOT TRADING ===")


if __name__ == "__main__":
    run()
