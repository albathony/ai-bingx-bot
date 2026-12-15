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
RISK_PER_TRADE = 0.35
MAX_SL_DISTANCE_PCT = 0.05
DAILY_DRAWDOWN_LIMIT = 0.15
MAX_STAGNANT_HOURS = 3.0
MIN_24H_VOLUME_USDT = 1_000_000.0
MAX_SCAN_CANDIDATES = 300
MIN_NET_MOVE_PCT = 0.0045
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

def get_top_liquid_symbols(contracts_info):
    res = bingx_request("GET", "/openApi/swap/v2/quote/ticker")
    candidates = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = t.get("symbol", "")
            if sym in contracts_info:
                vol_usdt = float(t.get("quoteVolume", 0))
                if vol_usdt >= MIN_24H_VOLUME_USDT:
                    candidates.append((sym, vol_usdt))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return [c[0] for c in candidates[:MAX_SCAN_CANDIDATES]]

def fetch_klines(symbol, interval, limit=120):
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

def calc_technical_tp(direction, price, atr, sl_dist, df_15m, df_1h):
    hist_15m = df_15m.iloc[-48:-2]
    hist_1h = df_1h.iloc[-36:-1]

    if direction == "LONG":
        wave_low = float(hist_15m["low"].min())
        wave_high = float(hist_15m["high"].max())
        recent_low = float(df_15m.iloc[-12:-2]["low"].min())
        measured_target = recent_low + (wave_high - wave_low)

        ceilings = []
        for lvl in [wave_high, float(hist_1h["high"].max())]:
            if lvl > price + (1.2 * atr):
                ceilings.append(lvl - (0.25 * atr))

        if ceilings:
            struct_tp = min(ceilings)
        elif measured_target > price + (1.4 * atr):
            struct_tp = measured_target - (0.2 * atr)
        else:
            struct_tp = price + (2.4 * atr)

        tp_dist = struct_tp - price
        tp_dist = max(tp_dist, 1.35 * sl_dist)
        tp_dist = min(tp_dist, max(3.2 * atr, 2.0 * sl_dist))
        return price + tp_dist, tp_dist

    else:
        wave_high = float(hist_15m["high"].max())
        wave_low = float(hist_15m["low"].min())
        recent_high = float(df_15m.iloc[-12:-2]["high"].max())
        measured_target = recent_high - (wave_high - wave_low)

        floors = []
        for lvl in [wave_low, float(hist_1h["low"].min())]:
            if lvl < price - (1.2 * atr):
                floors.append(lvl + (0.25 * atr))

        if floors:
            struct_tp = max(floors)
        elif measured_target < price - (1.4 * atr):
            struct_tp = measured_target + (0.2 * atr)
        else:
            struct_tp = price - (2.4 * atr)

        tp_dist = price - struct_tp
        tp_dist = max(tp_dist, 1.35 * sl_dist)
        tp_dist = min(tp_dist, max(3.2 * atr, 2.0 * sl_dist))
        return price - tp_dist, tp_dist

def evaluate_coin_ready_to_fly(symbol):
    df_1h = fetch_klines(symbol, "1h", 80)
    df_15m = fetch_klines(symbol, "15m", 100)
    if df_1h is None or df_15m is None or len(df_1h) < 60 or len(df_15m) < 60:
        return None

    df_1h = compute_indicators(df_1h)
    df_15m = compute_indicators(df_15m)

    h_last = df_1h.iloc[-2]
    c_last = df_15m.iloc[-2]
    live_bar = df_15m.iloc[-1]

    price = float(live_bar["close"])
    live_open = float(live_bar["open"])
    prev_close = float(c_last["close"])
    atr = float(c_last["atr"])
    adx = float(c_last["adx"])
    rsi = float(c_last["rsi"])
    vol = float(c_last["volume"])
    vol_ma = float(c_last["vol_ma20"])
    atr_pct = atr / price if price > 0 else 0.0

    if price <= 0 or atr <= 0 or atr_pct < MIN_ATR_PCT or adx < 23.0:
        return None

    vol_ratio = (vol / vol_ma) if vol_ma > 0 else 0.0
    if vol_ratio < 1.25 or vol_ratio > 3.2:
        return None

    candle_range = float(c_last["high"] - c_last["low"])
    if candle_range <= 0 or candle_range > 2.2 * atr:
        return None
    if abs(price - float(c_last["ema20"])) > 2.2 * atr:
        return None

    wave_48 = df_15m.iloc[-50:-2]
    high_48 = float(wave_48["high"].max())
    low_48 = float(wave_48["low"].min())
    span_48 = high_48 - low_48
    if span_48 <= 0:
        return None
    pos_in_wave = (price - low_48) / span_48

    box_10 = df_15m.iloc[-12:-2]
    box_high = float(box_10["high"].max())
    box_low = float(box_10["low"].min())
    recent = df_15m.iloc[-14:-2]
    swing_high = float(recent["high"].max())
    swing_low = float(recent["low"].min())

    bull_1h = (h_last["close"] > h_last["ema50"]) and (h_last["ema20"] > h_last["ema50"])
    upper_wick = float(c_last["high"] - max(c_last["open"], c_last["close"]))
    live_drop_from_prev = prev_close - price
    bull_live_valid = (
        (price > box_high)
        and (price > float(live_bar["ema20"]))
        and (price >= live_open - (0.35 * atr))
        and (live_drop_from_prev <= 0.6 * atr)
        and (pos_in_wave <= 0.80)
    )
    bull_breakout = (
        (prev_close > float(c_last["ema20"]) > float(c_last["ema50"]))
        and (c_last["plus_di"] > c_last["minus_di"])
        and (prev_close > box_high)
        and (prev_close > float(c_last["open"]))
        and ((upper_wick / candle_range) < 0.40)
        and bull_live_valid
    )

    if bull_1h and bull_breakout and (44.0 <= rsi <= 72.0):
        sl_dist = max(price - swing_low, 1.3 * atr)
        sl_dist = min(sl_dist, 2.5 * atr)
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            return None
        tp_price, tp_dist = calc_technical_tp("LONG", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = adx + (vol_ratio * 5.0) + (atr_pct * 500)
            return {
                "symbol": symbol,
                "direction": "LONG",
                "order_side": "BUY",
                "price": price,
                "sl": price - sl_dist,
                "tp": tp_price,
                "atr": atr,
                "adx": adx,
                "rsi": rsi,
                "vol_ratio": vol_ratio,
                "score": score,
            }

    bear_1h = (h_last["close"] < h_last["ema50"]) and (h_last["ema20"] < h_last["ema50"])
    lower_wick = float(min(c_last["open"], c_last["close"]) - c_last["low"])
    live_bounce_from_prev = price - prev_close
    bear_live_valid = (
        (price < box_low)
        and (price < float(live_bar["ema20"]))
        and (price <= live_open + (0.35 * atr))
        and (live_bounce_from_prev <= 0.6 * atr)
        and (pos_in_wave >= 0.20)
    )
    bear_breakout = (
        (prev_close < float(c_last["ema20"]) < float(c_last["ema50"]))
        and (c_last["minus_di"] > c_last["plus_di"])
        and (prev_close < box_low)
        and (prev_close < float(c_last["open"]))
        and ((lower_wick / candle_range) < 0.40)
        and bear_live_valid
    )

    if bear_1h and bear_breakout and (28.0 <= rsi <= 56.0):
        sl_dist = max(swing_high - price, 1.3 * atr)
        sl_dist = min(sl_dist, 2.5 * atr)
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            return None
        tp_price, tp_dist = calc_technical_tp("SHORT", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = adx + (vol_ratio * 5.0) + (atr_pct * 500)
            return {
                "symbol": symbol,
                "direction": "SHORT",
                "order_side": "SELL",
                "price": price,
                "sl": price + sl_dist,
                "tp": tp_price,
                "atr": atr,
                "adx": adx,
                "rsi": rsi,
                "vol_ratio": vol_ratio,
                "score": score,
            }

    return None

def is_btc_critical_drop():
    df = fetch_klines("BTC-USDT", "15m", 60)
    if df is None or len(df) < 40:
        return False
    df = compute_indicators(df)
    last = df.iloc[-2]
    low_24 = float(df["low"].min())
    dist_to_low = (last["close"] - low_24) / last["close"]
    return (last["close"] < last["ema50"]) and (last["minus_di"] > last["plus_di"]) and (dist_to_low < 0.015)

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

    state["active_trade"] = {
        "symbol": sym,
        "direction": signal["direction"],
        "open_ts": int(time.time()),
    }
    save_state(state)

    print(
        f"[SUKSES ENTRY] {sym} ({signal['direction']}) | Vol={signal['vol_ratio']:.1f}x | Qty={qty} | "
        f"Entry~{signal['price']} | SL={signal['sl']:.{spec['pricePrecision']}f} ({ok_sl}) | TP={signal['tp']:.{spec['pricePrecision']}f} ({ok_tp})"
    )
    send_telegram(
        f"BREAKOUT {sym} ({signal['direction']})\nVol: {signal['vol_ratio']:.1f}x | ADX: {signal['adx']:.1f}\n"
        f"Entry: {signal['price']} | SL: {signal['sl']:.{spec['pricePrecision']}f} | TP: {signal['tp']:.{spec['pricePrecision']}f}"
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
    sl_orders = [o for o in orders if "STOP" in o.get("type", "") and "PROFIT" not in o.get("type", "")]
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
            print(f"[TIME-STOP {MAX_STAGNANT_HOURS:.0f}J] {sym} bergerak datar ({move_pct*100:+.2f}%). Posisi ditutup agar slot siap menangkap koin terbang berikutnya.")
            return

    df = fetch_klines(sym, "15m", 60)
    if df is None or len(df) < 30 or sym not in contracts_info:
        return
    df = compute_indicators(df)
    atr = float(df.iloc[-2]["atr"])
    prec = contracts_info[sym]["pricePrecision"]

    # Trailing SL 2 Tahap:
    # Tahap 1 (Profit > 1.2x ATR): Kunci Break-Even + fee (+0.15%)
    # Tahap 2 (Profit > 1.8x ATR): Kawal dinamis 1.4x ATR di belakang harga
    if direction == "LONG":
        gain = mark_price - entry_price
        target_sl = None
        stage_label = ""
        if gain > (1.8 * atr):
            target_sl = max(entry_price * 1.002, mark_price - (1.4 * atr))
            stage_label = "TAHAP 2 (TREND)"
        elif gain > (1.2 * atr):
            target_sl = entry_price * 1.0015
            stage_label = "TAHAP 1 (BREAK-EVEN)"

        if target_sl is not None:
            for o in sl_orders:
                old_sl = float(o.get("stopPrice", 0))
                if target_sl > old_sl * 1.0005:
                    if place_only_sl(sym, direction, qty, target_sl, prec):
                        bingx_request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": sym, "orderId": o["orderId"]}, signed=True)
                        print(f"[TRAILING SL {stage_label}] {sym} SL maju ke {target_sl:.{prec}f}")
                    return
    else:
        gain = entry_price - mark_price
        target_sl = None
        stage_label = ""
        if gain > (1.8 * atr):
            target_sl = min(entry_price * 0.998, mark_price + (1.4 * atr))
            stage_label = "TAHAP 2 (TREND)"
        elif gain > (1.2 * atr):
            target_sl = entry_price * 0.9985
            stage_label = "TAHAP 1 (BREAK-EVEN)"

        if target_sl is not None:
            for o in sl_orders:
                old_sl = float(o.get("stopPrice", 999999999))
                if target_sl < old_sl * 0.9995:
                    if place_only_sl(sym, direction, qty, target_sl, prec):
                        bingx_request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": sym, "orderId": o["orderId"]}, signed=True)
                        print(f"[TRAILING SL {stage_label}] {sym} SL maju ke {target_sl:.{prec}f}")
                    return

    print(f"[KAWAL POSISI] {sym} ({direction}) aktif ({elapsed_hours:.1f}j) | Entry={entry_price} | Harga={mark_price}")

def write_report(avail, equity, active_count, daily_dd_pct):
    lines = [
        "==========================================",
        "   LAPORAN BOT PEMINDAI KOIN SIAP TERBANG ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Saldo Tersedia  : {avail:.4f} USDT",
        f"Ekuitas Saat Ini: {equity:.4f} USDT",
        f"Perubahan Harian: {daily_dd_pct:+.2f}%",
        f"Slot Aktif      : {active_count}/{MAX_SLOTS} (Alokasi {int(RISK_PER_TRADE*100)}%)",
        f"Radar Pemindai  : Top {MAX_SCAN_CANDIDATES} Kripto Murni (Trailing 2 Tahap)",
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def main():
    print(f"=== BOT PEMINDAI KOIN SIAP TERBANG 1 SLOT ({now_wib()}) ===")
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

    print(f"[SLOT KOSONG] Memindai {MAX_SCAN_CANDIDATES} kripto murni untuk mencari 1 breakout siap terbang...")
    symbols = get_top_liquid_symbols(contracts_info)
    btc_danger = is_btc_critical_drop()

    best_signal = None
    for sym in symbols:
        sig = evaluate_coin_ready_to_fly(sym)
        if sig:
            if sym != "BTC-USDT" and sig["direction"] == "LONG" and btc_danger:
                continue
            if best_signal is None or sig["score"] > best_signal["score"]:
                best_signal = sig
        time.sleep(0.08)

    if best_signal:
        print(
            f"[SIAP TERBANG #1] {best_signal['symbol']} ({best_signal['direction']}) | "
            f"Vol={best_signal['vol_ratio']:.1f}x | ADX={best_signal['adx']:.1f} | RSI={best_signal['rsi']:.1f}"
        )
        open_position(best_signal, equity, contracts_info, state)
    else:
        print("[HOLD] Belum ada kripto murni yang lolos validasi breakout live saat ini.")

    write_report(avail, equity, len(get_open_positions()), daily_change_pct)

if __name__ == "__main__":
    main()
