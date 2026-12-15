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
RISK_PER_TRADE = 0.40
MAX_SL_DISTANCE_PCT = 0.04
DAILY_DRAWDOWN_LIMIT = 0.15
LOSS_COOLDOWN_SECONDS = 0
MAX_STAGNANT_HOURS = 3.0
MIN_24H_VOLUME_USDT = 15_000_000.0
MAX_SCAN_CANDIDATES = 30
MIN_NET_MOVE_PCT = 0.0045
MIN_ATR_PCT = 0.0040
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

def calc_technical_tp(direction, price, atr, sl_dist, df_15m, df_1h):
    hist_15m = df_15m.iloc[-40:-2]
    hist_1h = df_1h.iloc[-30:-1]

    if direction == "LONG":
        wave_low = float(hist_15m["low"].min())
        wave_high = float(hist_15m["high"].max())
        recent_low = float(df_15m.iloc[-10:-2]["low"].min())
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
        tp_dist = max(tp_dist, 1.40 * sl_dist)
        tp_dist = min(tp_dist, max(3.2 * atr, 2.1 * sl_dist))
        return price + tp_dist, tp_dist

    else:
        wave_high = float(hist_15m["high"].max())
        wave_low = float(hist_15m["low"].min())
        recent_high = float(df_15m.iloc[-10:-2]["high"].max())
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
        tp_dist = max(tp_dist, 1.40 * sl_dist)
        tp_dist = min(tp_dist, max(3.2 * atr, 2.1 * sl_dist))
        return price - tp_dist, tp_dist

def evaluate_coin_dual_mode(symbol):
    """Kombinasi 2 Mode: Mode 1 Pangkal Gelombang (Vol 1.2x-2.8x) & Mode 2 Pembalikan Absorption (Vol >= 3.0x + Badan Kecil)."""
    df_1h = fetch_klines(symbol, "1h", 75)
    df_15m = fetch_klines(symbol, "15m", 80)
    if df_1h is None or df_15m is None or len(df_1h) < 55 or len(df_15m) < 55:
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
    body_size = abs(prev_close - prev_open)
    runway_12 = df_15m.iloc[-14:-2]
    high_12 = float(runway_12["high"].max())
    low_12 = float(runway_12["low"].min())
    ema_gap_1h = abs(float(h_last["ema20"]) - float(h_last["ema50"])) / price

    # =========================================================================
    # MODE 2: PEMBALIKAN ABSORPTION (Volume Raksasa >= 3.0x + Badan Tertahan <= 0.55x ATR)
    # =========================================================================
    if vol_ratio >= 3.0 and body_size <= (0.55 * atr):
        # Supply Absorption -> SHORT (persis lingkaran merah JUPUSDT: volume hijau/beli meledak tapi harga tertahan)
        supply_absorbed = (
            (prev_close >= prev_open)
            and (prev_close <= high_12)
            and (price < prev_close)
            and (price < float(live_bar["ema20"]) or prev_close < ema20_15m)
            and (h_last["close"] < h_last["ema50"])
        )
        if supply_absorbed:
            sl_dist = max((prev_high - price) + (0.4 * atr), 1.45 * atr)
            sl_dist = min(sl_dist, 2.4 * atr)
            if (sl_dist / price) <= MAX_SL_DISTANCE_PCT:
                tp_price, tp_dist = calc_technical_tp("SHORT", price, atr, sl_dist, df_15m, df_1h)
                if (tp_dist / price) >= MIN_NET_MOVE_PCT:
                    score = (vol_ratio * 7.0) + adx + (atr_pct * 400)
                    return {
                        "symbol": symbol,
                        "mode": "ABSORPTION-SHORT",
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

        # Demand Absorption -> LONG (volume merah/jual meledak di dasar tapi badan tertahan + mulai memantul naik)
        demand_absorbed = (
            (prev_close <= prev_open)
            and (prev_close >= low_12)
            and (price > prev_close)
            and (price > float(live_bar["ema20"]) or prev_close > ema20_15m)
            and (h_last["close"] > h_last["ema50"])
        )
        if demand_absorbed:
            sl_dist = max((price - prev_low) + (0.4 * atr), 1.45 * atr)
            sl_dist = min(sl_dist, 2.4 * atr)
            if (sl_dist / price) <= MAX_SL_DISTANCE_PCT:
                tp_price, tp_dist = calc_technical_tp("LONG", price, atr, sl_dist, df_15m, df_1h)
                if (tp_dist / price) >= MIN_NET_MOVE_PCT:
                    score = (vol_ratio * 7.0) + adx + (atr_pct * 400)
                    return {
                        "symbol": symbol,
                        "mode": "ABSORPTION-LONG",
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

    # =========================================================================
    # MODE 1: PANGKAL GELOMBANG (Squeeze 6 Candle + Dekat EMA20 + RSI 42-58 + Vol 1.2x-2.8x)
    # =========================================================================
    if adx < 22.0 or not (42.0 <= rsi <= 58.0):
        return None
    if abs(prev_close - ema20_15m) > 1.05 * atr:
        return None
    if vol_ratio < 1.20 or vol_ratio > 2.80:
        return None

    squeeze_6 = df_15m.iloc[-8:-2]
    squeeze_span = float(squeeze_6["high"].max() - squeeze_6["low"].min())
    if squeeze_span > 2.6 * atr:
        return None

    bull_1h = (h_last["close"] > h_last["ema20"] > h_last["ema50"]) and (ema_gap_1h >= 0.0015)
    bull_entry = (
        (prev_close > high_12)
        and (price >= prev_close)
        and (price > float(live_bar["ema20"]))
        and (c_last["plus_di"] > c_last["minus_di"])
        and (prev_close > prev_open)
    )

    if bull_1h and bull_entry:
        sl_dist = max(price - low_12, 1.50 * atr)
        sl_dist = min(sl_dist, 2.4 * atr)
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            return None
        tp_price, tp_dist = calc_technical_tp("LONG", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = (vol_ratio * 6.0) + adx + (atr_pct * 400)
            return {
                "symbol": symbol,
                "mode": "PANGKAL-LONG",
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

    bear_1h = (h_last["close"] < h_last["ema20"] < h_last["ema50"]) and (ema_gap_1h >= 0.0015)
    bear_entry = (
        (prev_close < low_12)
        and (price <= prev_close)
        and (price < float(live_bar["ema20"]))
        and (c_last["minus_di"] > c_last["plus_di"])
        and (prev_close < prev_open)
    )

    if bear_1h and bear_entry:
        sl_dist = max(high_12 - price, 1.50 * atr)
        sl_dist = min(sl_dist, 2.4 * atr)
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            return None
        tp_price, tp_dist = calc_technical_tp("SHORT", price, atr, sl_dist, df_15m, df_1h)
        if (tp_dist / price) >= MIN_NET_MOVE_PCT:
            score = (vol_ratio * 6.0) + adx + (atr_pct * 400)
            return {
                "symbol": symbol,
                "mode": "PANGKAL-SHORT",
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
        "start_equity": equity,
    }
    save_state(state)

    print(
        f"[SUKSES ENTRY {signal['mode']}] {sym} ({signal['direction']}) | RSI={signal['rsi']:.1f} | Vol={signal['vol_ratio']:.2f}x | "
        f"Qty={qty} | Entry~{signal['price']} | SL={signal['sl']:.{spec['pricePrecision']}f} ({ok_sl}) | TP={signal['tp']:.{spec['pricePrecision']}f} ({ok_tp})"
    )
    send_telegram(
        f"{signal['mode']} {sym} ({signal['direction']})\nRSI: {signal['rsi']:.1f} | Vol: {signal['vol_ratio']:.2f}x\n"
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
            print(f"[TIME-STOP {MAX_STAGNANT_HOURS:.0f}J] {sym} bergerak datar ({move_pct*100:+.2f}%). Posisi ditutup agar slot siap menangkap peluang berikutnya.")
            return

    df = fetch_klines(sym, "15m", 60)
    if df is None or len(df) < 30 or sym not in contracts_info:
        return
    df = compute_indicators(df)
    atr = float(df.iloc[-2]["atr"])
    prec = contracts_info[sym]["pricePrecision"]

    # Instant Lock Profit (+0.35% di 0.75x ATR) + Tight Trailing (0.95x ATR di 1.25x ATR)
    if direction == "LONG":
        gain = mark_price - entry_price
        target_sl = None
        stage_label = ""
        if gain >= (1.25 * atr):
            target_sl = max(entry_price * 1.0045, mark_price - (0.95 * atr))
            stage_label = "TIGHT TRAILING"
        elif gain >= (0.75 * atr):
            target_sl = entry_price * 1.0035
            stage_label = "LOCK PROFIT +0.35%"

        if target_sl is not None:
            for o in sl_orders:
                old_sl = float(o.get("stopPrice", 0))
                if target_sl > old_sl * 1.0005:
                    if place_only_sl(sym, direction, qty, target_sl, prec):
                        bingx_request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": sym, "orderId": o["orderId"]}, signed=True)
                        print(f"[{stage_label}] {sym} SL maju ke {target_sl:.{prec}f}")
                    return
    else:
        gain = entry_price - mark_price
        target_sl = None
        stage_label = ""
        if gain >= (1.25 * atr):
            target_sl = min(entry_price * 0.9955, mark_price + (0.95 * atr))
            stage_label = "TIGHT TRAILING"
        elif gain >= (0.75 * atr):
            target_sl = entry_price * 0.9965
            stage_label = "LOCK PROFIT -0.35%"

        if target_sl is not None:
            for o in sl_orders:
                old_sl = float(o.get("stopPrice", 999999999))
                if target_sl < old_sl * 0.9995:
                    if place_only_sl(sym, direction, qty, target_sl, prec):
                        bingx_request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": sym, "orderId": o["orderId"]}, signed=True)
                        print(f"[{stage_label}] {sym} SL maju ke {target_sl:.{prec}f}")
                    return

    print(f"[KAWAL POSISI] {sym} ({direction}) aktif ({elapsed_hours:.1f}j) | Entry={entry_price} | Harga={mark_price}")

def write_report(avail, equity, active_count, daily_dd_pct):
    lines = [
        "==========================================",
        "   LAPORAN BOT DUAL-MODE TOP 30 KRIPTO    ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Saldo Tersedia  : {avail:.4f} USDT",
        f"Ekuitas Saat Ini: {equity:.4f} USDT",
        f"Perubahan Harian: {daily_dd_pct:+.2f}%",
        f"Slot Aktif      : {active_count}/{MAX_SLOTS} (Alokasi {int(RISK_PER_TRADE*100)}%)",
        f"Radar Pemindai  : Top {MAX_SCAN_CANDIDATES} Kripto (Pangkal Gelombang + Absorption)",
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def main():
    print(f"=== BOT DUAL-MODE TOP 30 KRIPTO ({now_wib()}) ===")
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
        prev_trade = state.pop("active_trade", {})
        prev_eq = float(prev_trade.get("start_equity", 0))
        if LOSS_COOLDOWN_SECONDS > 0 and prev_eq > 0 and equity < prev_eq * 0.992:
            state["cooldown_until"] = int(time.time()) + LOSS_COOLDOWN_SECONDS
            print(f"[JEDA CUT LOSS] Transaksi {prev_trade.get('symbol')} ditutup rugi. Istirahat pendinginan.")
        save_state(state)

    cooldown_until = int(state.get("cooldown_until", 0))
    if LOSS_COOLDOWN_SECONDS > 0 and time.time() < cooldown_until:
        sisa_menit = int((cooldown_until - time.time()) / 60) + 1
        print(f"[COOLDOWN AKTIF] Menunggu pasar tenang ({sisa_menit} menit tersisa).")
        write_report(avail, equity, 0, daily_change_pct)
        return

    if daily_change_pct <= -(DAILY_DRAWDOWN_LIMIT * 100):
        print(f"[REM HARIAN AKTIF] Penurunan harian mencapai {daily_change_pct:.2f}% (batas -{DAILY_DRAWDOWN_LIMIT*100:.0f}%). Istirahat hingga esok hari.")
        write_report(avail, equity, 0, daily_change_pct)
        return

    print(f"[SLOT KOSONG] Memindai Top {MAX_SCAN_CANDIDATES} kripto teramai (Mode Pangkal Gelombang & Absorption)...")
    symbols = get_top_liquid_symbols(contracts_info)
    btc_danger = is_btc_critical_drop()

    best_signal = None
    for sym in symbols:
        sig = evaluate_coin_dual_mode(sym)
        if sig:
            if sym != "BTC-USDT" and sig["direction"] == "LONG" and btc_danger:
                continue
            if best_signal is None or sig["score"] > best_signal["score"]:
                best_signal = sig
        time.sleep(0.08)

    if best_signal:
        print(
            f"[JUARA #1 {best_signal['mode']}] {best_signal['symbol']} ({best_signal['direction']}) | "
            f"RSI={best_signal['rsi']:.1f} | Vol={best_signal['vol_ratio']:.2f}x | ADX={best_signal['adx']:.1f}"
        )
        open_position(best_signal, equity, contracts_info, state)
    else:
        print("[HOLD] Belum ada kripto di Top 30 yang memicu sinyal Pangkal Gelombang maupun Absorption saat ini.")

    write_report(avail, equity, len(get_open_positions()), daily_change_pct)

if __name__ == "__main__":
    main()
