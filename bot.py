import os
import json
import time
import hmac
import hashlib
import urllib.parse
from datetime import datetime, timezone, timedelta
import requests
import numpy as np
import pandas as pd

API_KEY = os.environ.get("BINGX_API_KEY", "").strip()
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

BASE_URL = "https://" + "open-api." + "bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

MAX_SLOTS = 1
RISK_PER_TRADE = 0.15
MAX_SL_DISTANCE_PCT = 0.22
DAILY_DRAWDOWN_LIMIT = 0.15
MAX_STAGNANT_HOURS = 3.0
MIN_24H_VOLUME_USDT = 300_000.0
MAX_SCAN_CANDIDATES = 10
MIN_NET_MOVE_PCT = 0.0080
MIN_ATR_PCT = 0.0045
DEFAULT_LEVERAGE = 4
LEVERAGE_MAP = {"BTC-USDT": 5, "ETH-USDT": 5}
WIB = timezone(timedelta(hours=7))

NON_CRYPTO_PREFIXES = {
    "MU", "NVDA", "TSLA", "AAPL", "AMZN", "MSFT", "GOOGL", "GOOG", "META",
    "AMD", "COIN", "MSTR", "NFLX", "INTC", "PLTR", "SPY", "QQQ", "DIA",
    "IWM", "XAU", "XAG", "PAXG", "EUR", "GBP", "JPY", "NAS100", "SP500",
    "US30", "US100", "US500", "WTI", "BRENT", "NATGAS", "BABA", "NIO",
}

def now_wib():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")

def today_wib():
    return datetime.now(WIB).strftime("%Y-%m-%d")

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass

def send_telegram(msg):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = "https://" + "api." + f"telegram.org/bot{TG_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass

def sign_params(params):
    sorted_keys = sorted(params.keys())
    query = "&".join(f"{k}={urllib.parse.quote(str(params[k]), safe='')}" for k in sorted_keys)
    sig = hmac.new(SECRET_KEY.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={sig}"

def bingx_request(method, path, params=None, signed=False):
    params = params or {}
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        query_str = sign_params(params)
        url = f"{BASE_URL}{path}?{query_str}"
    else:
        query_str = urllib.parse.urlencode(params)
        url = f"{BASE_URL}{path}?{query_str}" if query_str else f"{BASE_URL}{path}"
    try:
        resp = requests.request(method, url, headers=headers, timeout=15)
        return resp.json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}

def get_account_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res.get("code") == 0:
        bal = res.get("data", {}).get("balance", {})
        avail = float(bal.get("availableMargin", 0))
        equity = float(bal.get("equity", avail))
        return avail, equity
    return 0.0, 0.0

def get_open_positions():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    if res.get("code") == 0:
        active = []
        for p in res.get("data", []):
            amt = float(p.get("positionAmt", 0))
            if abs(amt) > 0:
                active.append(p)
        return active
    return []

def get_open_orders(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": symbol}, signed=True)
    if res.get("code") == 0:
        return res.get("data", {}).get("orders", [])
    return []

def cancel_all_orders(symbol):
    bingx_request("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": symbol}, signed=True)

def is_pure_crypto_contract(contract):
    sym = str(contract.get("symbol", "")).upper()
    if not sym.endswith("-USDT"):
        return False
    base_asset = sym.split("-")[0]
    api_asset = str(contract.get("asset", base_asset)).upper()
    if base_asset in NON_CRYPTO_PREFIXES or api_asset in NON_CRYPTO_PREFIXES:
        return False
    if str(contract.get("apiStateOpen", "true")).lower() != "true":
        return False
    return True

def get_contracts_info():
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts")
    info = {}
    if res.get("code") == 0:
        for c in res.get("data", []):
            sym = c.get("symbol", "")
            status = int(c.get("status", 1))
            if sym and status == 1 and is_pure_crypto_contract(c):
                info[sym] = {
                    "qtyPrecision": int(c.get("quantityPrecision", 0)),
                    "pricePrecision": int(c.get("pricePrecision", 4)),
                    "minQty": float(c.get("tradeMinQuantity", 0.0001)),
                    "minUSDT": float(c.get("tradeMinUSDT", 5.0)),
                }
    return info

def get_top_10_movers(contracts_info):
    """Mengambil Top 10 kripto murni dengan pergerakan persentase 24 jam terbesar."""
    res = bingx_request("GET", "/openApi/swap/v2/quote/ticker")
    candidates = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = t.get("symbol", "")
            if sym in contracts_info:
                vol_usdt = float(t.get("quoteVolume", 0))
                raw_pct = float(t.get("priceChangePercent", 0))
                if vol_usdt >= MIN_24H_VOLUME_USDT and abs(raw_pct) >= 8.0:
                    candidates.append((sym, raw_pct, vol_usdt))
    candidates.sort(key=lambda x: abs(x[1]), reverse=True)
    return [(c[0], c[1]) for c in candidates[:MAX_SCAN_CANDIDATES]]

def fetch_klines(symbol, interval, limit=100):
    res = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
    )
    if res.get("code") != 0 or not res.get("data"):
        return None
    rows = res["data"]
    df = pd.DataFrame(rows)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    df = df.sort_values("time").reset_index(drop=True)
    return df

def compute_indicators(df):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()
    df["vol_ma20"] = df["volume"].rolling(20, min_periods=5).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = (100 - (100 / (1 + rs))).fillna(50.0)

    tr1 = high - low
    tr2 = (high - close.shift()).abs()
    tr3 = (low - close.shift()).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr_safe = df["atr"].replace(0, np.nan)
    plus_di = 100 * (pd.Series(plus_dm).ewm(alpha=1 / 14, adjust=False).mean() / atr_safe)
    minus_di = 100 * (pd.Series(minus_dm).ewm(alpha=1 / 14, adjust=False).mean() / atr_safe)
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0.0)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df["plus_di"] = plus_di.fillna(0.0)
    df["minus_di"] = minus_di.fillna(0.0)
    return df

def calc_adaptive_tp(direction, price, atr, sl_dist, df_15m, df_1h):
    hist_15m = df_15m.iloc[-48:-2]
    hist_1h = df_1h.iloc[-36:-1]

    if direction == "LONG":
        wave_high = float(hist_15m["high"].max())
        h1_high = float(hist_1h["high"].max())
        ceilings = [lvl - (0.20 * atr) for lvl in [wave_high, h1_high] if lvl > price + (2.0 * atr)]
        struct_tp = max(ceilings) if ceilings else (price + (4.5 * atr))
        tp_dist = max(struct_tp - price, 2.2 * sl_dist)
        tp_dist = min(tp_dist, price * 0.45)
        return price + tp_dist, tp_dist
    else:
        wave_low = float(hist_15m["low"].min())
        h1_low = float(hist_1h["low"].min())
        floors = [lvl + (0.20 * atr) for lvl in [wave_low, h1_low] if lvl < price - (2.0 * atr)]
        struct_tp = min(floors) if floors else (price - (4.5 * atr))
        tp_dist = max(price - struct_tp, 2.2 * sl_dist)
        tp_dist = min(tp_dist, price * 0.45)
        return price - tp_dist, tp_dist

def evaluate_4dna_market(symbol, raw_pct_24h):
    """Deteksi Mandiri 4 DNA Pasar:
    1. DNA Gergaji/Jarum Liar -> Blokir Otomatis
    2. DNA Istirahat Pasca-Bantingan (Volume menyusut) -> Sabar / Tunggu ledakan baru
    3. DNA Ledakan Vertikal (Parabolic Pump >= 75%, seperti AGENC/BROK) -> Fokus SHORT patah puncak
    4. DNA Tangga Tren Mulus (Steady Uptrend/Downtrend, seperti ARK) -> Fokus searah tangga
    """
    df_1h = fetch_klines(symbol, "1h", 72)
    df_15m = fetch_klines(symbol, "15m", 90)
    if df_1h is None or df_15m is None or len(df_1h) < 25 or len(df_15m) < 40:
        return None

    df_1h = compute_indicators(df_1h)
    df_15m = compute_indicators(df_15m)

    h_last = df_1h.iloc[-2]
    c_last = df_15m.iloc[-2]
    live_bar = df_15m.iloc[-1]

    price = float(live_bar["close"])
    prev_open = float(c_last["open"])
    prev_close = float(c_last["close"])
    prev_high = float(c_last["high"])
    prev_low = float(c_last["low"])
    ema20_15m = float(c_last["ema20"])
    atr = float(c_last["atr"])
    adx = float(c_last["adx"])
    rsi = float(c_last["rsi"])
    vol = float(c_last["volume"])
    vol_ma = float(c_last["vol_ma20"])
    atr_pct = atr / price if price > 0 else 0.0

    if price <= 0 or atr <= 0 or atr_pct < MIN_ATR_PCT or vol_ma <= 0:
        return None

    vol_ratio = vol / vol_ma
    candle_range = prev_high - prev_low
    body_size = abs(prev_close - prev_open)
    if candle_range <= 0:
        return None

    # =========================================================================
    # DNA 1: BLOKIR GERGAJI / JARUM LIAR (Choppy Whipsaw)
    # =========================================================================
    recent_5 = df_15m.iloc[-6:-1]
    ranges_5 = (recent_5["high"] - recent_5["low"]).replace(0, np.nan)
    bodies_5 = (recent_5["close"] - recent_5["open"]).abs()
    cleanliness = float((bodies_5 / ranges_5).fillna(0.0).mean())
    if cleanliness < 0.40 or (body_size / candle_range) < 0.42:
        return None

    # =========================================================================
    # DNA 2: ISTIRAHAT PASCA-BANTINGAN (Coiling Base - seperti POWERUSDT saat sepi)
    # Jika volume menyusut < 0.85x rata-rata, tahan diri menunggu ledakan baru
    # =========================================================================
    if vol_ratio < 0.85:
        return None

    struct_36 = df_15m.iloc[-38:-2]
    peak_36 = float(struct_36["high"].max())
    valley_36 = float(struct_36["low"].min())
    span_36 = peak_36 - valley_36
    if span_36 <= 0:
        return None
    pos_in_36 = (price - valley_36) / span_36

    box_8 = df_15m.iloc[-10:-2]
    box_high = float(box_8["high"].max())
    box_low = float(box_8["low"].min())

    # =========================================================================
    # DNA 3: LEDAKAN VERTIKAL / PARABOLIC PUMP (seperti AGENCUSDT +170% / BROKUSDT)
    # Lonjakan >= +75% atau harga melejit jauh > 2.4x ATR di atas EMA20 lalu patah puncak
    # =========================================================================
    is_parabolic = (raw_pct_24h >= 75.0) or ((peak_36 - ema20_15m) > 2.4 * atr and raw_pct_24h >= 35.0)
    if is_parabolic:
        # Hanya incar SHORT patah puncak vertikal (dilarang kejar LONG di pucuk parabolik)
        parabolic_reject = (
            (prev_close < prev_open)
            and (prev_high < peak_36)
            and (prev_close < float(df_15m.iloc[-3]["low"]))
            and (price <= prev_close)
            and (pos_in_36 >= 0.45)
            and (40.0 <= rsi <= 78.0)
        )
        if parabolic_reject:
            sl_dist = max((peak_36 - price) + (0.35 * atr), 1.80 * atr)
            sl_dist = min(sl_dist, price * MAX_SL_DISTANCE_PCT)
            tp_price, tp_dist = calc_adaptive_tp("SHORT", price, atr, sl_dist, df_15m, df_1h)
            if (tp_dist / price) >= MIN_NET_MOVE_PCT:
                score = abs(raw_pct_24h) + (cleanliness * 30.0) + (vol_ratio * 5.0)
                return {
                    "symbol": symbol,
                    "dna": "DNA-PARABOLIC-SHORT",
                    "direction": "SHORT",
                    "order_side": "SELL",
                    "price": price,
                    "sl": price + sl_dist,
                    "tp": tp_price,
                    "atr": atr,
                    "adx": adx,
                    "rsi": rsi,
                    "pct_24h": raw_pct_24h,
                    "act_pct": 0.045,
                    "cb_rate": 0.040,
                    "score": score,
                }
        return None

    # =========================================================================
    # DNA 4: TANGGA TREN MULUS (Steady Trend - seperti ARKUSDT +28%)
    # Bergerak bertangga searah EMA20/50 dengan ADX >= 23, ikut searah tangga (bukan dilawan)
    # =========================================================================
    if adx < 23.0 or vol_ratio > 3.20:
        return None

    # Tangga Naik Mulus -> LONG
    steady_up = (
        (h_last["close"] > h_last["ema20"] > h_last["ema50"])
        and (prev_close > box_high)
        and (price >= prev_close)
        and (price > float(live_bar["ema20"]))
        and (c_last["plus_di"] > c_last["minus_di"])
        and (46.0 <= rsi <= 68.0)
        and (pos_in_36 <= 0.85)
    )
    if steady_up:
        sl_dist = max((price - box_low) + (0.40 * atr), 1.45 * atr)
        sl_dist = min(sl_dist, price * 0.14)
        tp_price, tp_dist = calc_adaptive_tp("LONG", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = abs(raw_pct_24h) + adx + (cleanliness * 30.0)
            return {
                "symbol": symbol,
                "dna": "DNA-TANGGA-LONG",
                "direction": "LONG",
                "order_side": "BUY",
                "price": price,
                "sl": price - sl_dist,
                "tp": tp_price,
                "atr": atr,
                "adx": adx,
                "rsi": rsi,
                "pct_24h": raw_pct_24h,
                "act_pct": 0.035,
                "cb_rate": 0.030,
                "score": score,
            }

    # Tangga Turun Mulus -> SHORT
    steady_down = (
        (h_last["close"] < h_last["ema20"] < h_last["ema50"])
        and (prev_close < box_low)
        and (price <= prev_close)
        and (price < float(live_bar["ema20"]))
        and (c_last["minus_di"] > c_last["plus_di"])
        and (32.0 <= rsi <= 54.0)
        and (pos_in_36 >= 0.15)
    )
    if steady_down:
        sl_dist = max((box_high - price) + (0.40 * atr), 1.45 * atr)
        sl_dist = min(sl_dist, price * 0.14)
        tp_price, tp_dist = calc_adaptive_tp("SHORT", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = abs(raw_pct_24h) + adx + (cleanliness * 30.0)
            return {
                "symbol": symbol,
                "dna": "DNA-TANGGA-SHORT",
                "direction": "SHORT",
                "order_side": "SELL",
                "price": price,
                "sl": price + sl_dist,
                "tp": tp_price,
                "atr": atr,
                "adx": adx,
                "rsi": rsi,
                "pct_24h": raw_pct_24h,
                "act_pct": 0.035,
                "cb_rate": 0.030,
                "score": score,
            }

    return None

def set_margin_and_leverage(symbol, leverage):
    bingx_request("POST", "/openApi/swap/v2/trade/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
    bingx_request("POST", "/openApi/swap/v2/trade/leverage", {"symbol": symbol, "side": "BOTH", "leverage": leverage}, signed=True)
    bingx_request("POST", "/openApi/swap/v2/trade/leverage", {"symbol": symbol, "side": "LONG", "leverage": leverage}, signed=True)
    bingx_request("POST", "/openApi/swap/v2/trade/leverage", {"symbol": symbol, "side": "SHORT", "leverage": leverage}, signed=True)

def place_only_sl(symbol, direction, qty, sl_price, price_prec):
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = "LONG" if direction == "LONG" else "SHORT"
    sl_str = f"{sl_price:.{price_prec}f}"

    sl_params = {
        "symbol": symbol,
        "side": close_side,
        "type": "STOP_MARKET",
        "stopPrice": sl_str,
        "quantity": qty,
        "workingType": "MARK_PRICE",
    }
    res_sl = bingx_request("POST", "/openApi/swap/v2/trade/order", sl_params, signed=True)
    if res_sl.get("code") != 0:
        sl_params["positionSide"] = pos_side
        sl_params["workingType"] = "CONTRACT_PRICE"
        res_sl = bingx_request("POST", "/openApi/swap/v2/trade/order", sl_params, signed=True)
    return res_sl.get("code") == 0

def place_only_tp(symbol, direction, qty, tp_price, price_prec):
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = "LONG" if direction == "LONG" else "SHORT"
    tp_str = f"{tp_price:.{price_prec}f}"

    tp_params = {
        "symbol": symbol,
        "side": close_side,
        "type": "TAKE_PROFIT_MARKET",
        "stopPrice": tp_str,
        "quantity": qty,
        "workingType": "MARK_PRICE",
    }
    res_tp = bingx_request("POST", "/openApi/swap/v2/trade/order", tp_params, signed=True)
    if res_tp.get("code") != 0:
        tp_params["positionSide"] = pos_side
        tp_params["workingType"] = "CONTRACT_PRICE"
        res_tp = bingx_request("POST", "/openApi/swap/v2/trade/order", tp_params, signed=True)
    return res_tp.get("code") == 0

def place_adaptive_trailing_stop(symbol, direction, qty, entry_price, act_pct, cb_rate, price_prec):
    """TRAILING_STOP_MARKET Real-Time Server BingX yang menyesuaikan jarak napas sesuai DNA koin."""
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = "LONG" if direction == "LONG" else "SHORT"
    act_price = entry_price * (1.0 + act_pct) if direction == "LONG" else entry_price * (1.0 - act_pct)
    act_str = f"{act_price:.{price_prec}f}"

    tr_params = {
        "symbol": symbol,
        "side": close_side,
        "type": "TRAILING_STOP_MARKET",
        "activationPrice": act_str,
        "priceRate": cb_rate,
        "quantity": qty,
        "workingType": "MARK_PRICE",
    }
    res_tr = bingx_request("POST", "/openApi/swap/v2/trade/order", tr_params, signed=True)
    if res_tr.get("code") != 0:
        tr_params["positionSide"] = pos_side
        tr_params["workingType"] = "CONTRACT_PRICE"
        res_tr = bingx_request("POST", "/openApi/swap/v2/trade/order", tr_params, signed=True)
    return res_tr.get("code") == 0, act_str

def close_position_market(symbol, direction, qty):
    close_side = "SELL" if direction == "LONG" else "BUY"
    params = {
        "symbol": symbol,
        "side": close_side,
        "type": "MARKET",
        "quantity": qty,
    }
    res = bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)
    if res.get("code") != 0:
        params["positionSide"] = direction
        res = bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)
    if res.get("code") == 0:
        cancel_all_orders(symbol)
        return True
    return False

def open_position(signal, equity, contracts_info, state):
    sym = signal["symbol"]
    spec = contracts_info[sym]
    lev = LEVERAGE_MAP.get(sym, DEFAULT_LEVERAGE)
    set_margin_and_leverage(sym, lev)

    margin_usdt = equity * RISK_PER_TRADE
    notional = margin_usdt * lev
    raw_qty = notional / signal["price"]
    prec = spec["qtyPrecision"]
    qty = round(raw_qty, prec) if prec > 0 else int(raw_qty)

    if qty < spec["minQty"] or (qty * signal["price"]) < spec["minUSDT"]:
        print(f"[SKIP LOT] {sym} ukuran lot ({qty}) di bawah minimal bursa.")
        return False

    order_params = {
        "symbol": sym,
        "side": signal["order_side"],
        "type": "MARKET",
        "quantity": qty,
    }
    res = bingx_request("POST", "/openApi/swap/v2/trade/order", order_params, signed=True)
    if res.get("code") != 0:
        order_params["positionSide"] = signal["direction"]
        res = bingx_request("POST", "/openApi/swap/v2/trade/order", order_params, signed=True)

    if res.get("code") != 0:
        print(f"[GAGAL ENTRY] {sym}: {res.get('msg', res)}")
        return False

    ok_sl = place_only_sl(sym, signal["direction"], qty, signal["sl"], spec["pricePrecision"])
    ok_tp = place_only_tp(sym, signal["direction"], qty, signal["tp"], spec["pricePrecision"])
    ok_tr, act_str = place_adaptive_trailing_stop(
        sym, signal["direction"], qty, signal["price"], signal["act_pct"], signal["cb_rate"], spec["pricePrecision"]
    )

    state["active_trade"] = {
        "symbol": sym,
        "direction": signal["direction"],
        "open_ts": int(time.time()),
    }
    save_state(state)

    print(
        f"[{signal['dna']}] {sym} ({signal['direction']}) | 24j={signal['pct_24h']:+.1f}% | Qty={qty} | "
        f"Entry~{signal['price']} | SL={signal['sl']:.{spec['pricePrecision']}f} ({ok_sl}) | "
        f"TP={signal['tp']:.{spec['pricePrecision']}f} ({ok_tp}) | TrailingRT@{act_str} ({ok_tr})"
    )
    send_telegram(
        f"{signal['dna']}: {sym} ({signal['direction']})\n24j: {signal['pct_24h']:+.1f}% | RSI: {signal['rsi']:.1f}\n"
        f"Entry: {signal['price']} | SL: {signal['sl']:.{spec['pricePrecision']}f}\n"
        f"TP: {signal['tp']:.{spec['pricePrecision']}f} | Trailing RT@{act_str}"
    )
    return True

def manage_active_position(pos, contracts_info, state):
    sym = pos.get("symbol")
    amt = float(pos.get("positionAmt", 0))
    entry_price = float(pos.get("avgPrice", 0))
    mark_price = float(pos.get("markPrice", entry_price))
    pos_side = pos.get("positionSide", "BOTH")

    if pos_side in ("LONG", "SHORT"):
        direction = pos_side
    else:
        direction = "LONG" if amt > 0 else "SHORT"

    orders = get_open_orders(sym)
    sl_orders = [o for o in orders if "STOP" in o.get("type", "") and "PROFIT" not in o.get("type", "") and "TRAILING" not in o.get("type", "")]
    if not sl_orders:
        print(f"[MANUAL LOCK] {sym} ({direction}) terdeteksi tanpa order SL bot / order manual pemilik. Bot tidak ikut campur.")
        return

    qty = abs(amt)
    active_meta = state.get("active_trade", {})
    if active_meta.get("symbol") != sym:
        active_meta = {"symbol": sym, "direction": direction, "open_ts": int(time.time())}
        state["active_trade"] = active_meta
        save_state(state)

    elapsed_hours = (time.time() - float(active_meta.get("open_ts", time.time()))) / 3600.0
    move_pct = ((mark_price - entry_price) / entry_price) if direction == "LONG" else ((entry_price - mark_price) / entry_price)

    if elapsed_hours >= MAX_STAGNANT_HOURS and (-0.01 <= move_pct <= 0.01):
        if close_position_market(sym, direction, qty):
            state.pop("active_trade", None)
            save_state(state)
            print(f"[TIME-STOP {MAX_STAGNANT_HOURS:.1f}J] {sym} bergerak datar ({move_pct*100:+.2f}%). Posisi ditutup agar slot siap menangkap peluang berikutnya.")
            return

    tr_orders = [o for o in orders if "TRAILING" in o.get("type", "")]
    print(
        f"[KAWAL ADAPTIF] {sym} ({direction}) aktif ({elapsed_hours:.1f}j) | Entry={entry_price} | "
        f"Harga={mark_price} ({move_pct*100:+.2f}%) | TrailingRT={'AKTIF' if tr_orders else 'STANDBY'}"
    )

def write_report(avail, equity, active_count, daily_dd_pct):
    lines = [
        "==========================================",
        "   LAPORAN BOT ADAPTIF 4 DNA TOP 10       ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Saldo Tersedia  : {avail:.4f} USDT",
        f"Ekuitas Saat Ini: {equity:.4f} USDT",
        f"Perubahan Harian: {daily_dd_pct:+.2f}%",
        f"Slot Aktif      : {active_count}/{MAX_SLOTS} (Alokasi {int(RISK_PER_TRADE*100)}% | Max SL {int(MAX_SL_DISTANCE_PCT*100)}%)",
        f"Radar Pemindai  : Top {MAX_SCAN_CANDIDATES} Koin Lonjakan (4 DNA + Trailing RT)",
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def main():
    print(f"=== BOT ADAPTIF 4 DNA PASAR TOP 10 KRIPTO ({now_wib()}) ===")
    avail, equity = get_account_balance()
    positions = get_open_positions()
    contracts_info = get_contracts_info()

    state = load_state()
    today = today_wib()
    if state.get("date") != today and equity > 0:
        state["date"] = today
        state["daily_start_equity"] = equity
        save_state(state)

    daily_start = float(state.get("daily_start_equity", equity))
    daily_change_pct = ((equity - daily_start) / daily_start * 100) if daily_start > 0 else 0.0

    print(f"Saldo Tersedia: {avail:.4f} USDT | Ekuitas: {equity:.4f} USDT | Harian: {daily_change_pct:+.2f}% | Slot: {len(positions)}/{MAX_SLOTS}")

    if len(positions) >= MAX_SLOTS:
        print("[SLOT TERISI] Pemindaian pasar dilewati. Fokus mengawal 1 posisi aktif hingga selesai.")
        for p in positions:
            manage_active_position(p, contracts_info, state)
        write_report(avail, equity, len(positions), daily_change_pct)
        return

    if state.get("active_trade"):
        state.pop("active_trade", None)
        save_state(state)

    if daily_change_pct <= -(DAILY_DRAWDOWN_LIMIT * 100):
        print(f"[REM HARIAN AKTIF] Penurunan harian mencapai {daily_change_pct:.2f}% (batas -{DAILY_DRAWDOWN_LIMIT*100:.0f}%). Istirahat hingga esok hari.")
        write_report(avail, equity, 0, daily_change_pct)
        return

    print(f"[SLOT KOSONG] Memindai Top {MAX_SCAN_CANDIDATES} koin lonjakan berdasarkan 4 DNA perilaku...")
    movers = get_top_10_movers(contracts_info)

    best_signal = None
    for sym, raw_pct in movers:
        sig = evaluate_4dna_market(sym, raw_pct)
        if sig:
            if best_signal is None or sig["score"] > best_signal["score"]:
                best_signal = sig
        time.sleep(0.08)

    if best_signal:
        print(
            f"[JUARA #1 {best_signal['dna']}] {best_signal['symbol']} ({best_signal['direction']}) | "
            f"24j={best_signal['pct_24h']:+.1f}% | RSI={best_signal['rsi']:.1f}"
        )
        open_position(best_signal, equity, contracts_info, state)
    else:
        print("[HOLD] Belum ada koin di Top 10 yang cocok dengan DNA masuk bersih saat ini.")

    write_report(avail, equity, len(get_open_positions()), daily_change_pct)

if __name__ == "__main__":
    main()
