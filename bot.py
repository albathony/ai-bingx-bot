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
MAX_SL_DISTANCE_PCT = 0.08
MAX_LISTING_DAYS = 7
DAILY_DRAWDOWN_LIMIT = 0.15
MAX_STAGNANT_HOURS = 3.0
MIN_24H_VOLUME_USDT = 300_000.0
MAX_SCAN_CANDIDATES = 12
MIN_ATR_PCT = 0.0045
TRAILING_ACTIVATION_PCT = 0.040
TRAILING_CALLBACK_RATE = 0.035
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

def is_fresh_listing_max_1_week(symbol):
    """Filter ketat: hanya lolos jika usia listing di BingX <= MAX_LISTING_DAYS (7 hari)."""
    df_1d = fetch_klines(symbol, "1d", 15)
    if df_1d is None or df_1d.empty:
        return False, 999
    day_count = len(df_1d)
    if day_count > MAX_LISTING_DAYS:
        return False, day_count
    first_ts = float(df_1d.iloc[0]["time"])
    if first_ts > 1e12:
        first_ts /= 1000.0
    age_days = (time.time() - first_ts) / 86400.0
    return age_days <= (MAX_LISTING_DAYS + 0.25), round(age_days, 1)

def get_fresh_movers(contracts_info):
    """Mengambil kandidat kripto murni aktif bergerak, lalu menyaring usia listing <= 7 hari."""
    res = bingx_request("GET", "/openApi/swap/v2/quote/ticker")
    candidates = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = t.get("symbol", "")
            if sym in contracts_info:
                vol_usdt = float(t.get("quoteVolume", 0))
                raw_pct = float(t.get("priceChangePercent", 0))
                if vol_usdt >= MIN_24H_VOLUME_USDT and abs(raw_pct) >= 5.0:
                    candidates.append((sym, raw_pct, vol_usdt))
    candidates.sort(key=lambda x: (abs(x[1]), x[2]), reverse=True)

    fresh_movers = []
    for sym, raw_pct, _ in candidates[:60]:
        is_fresh, age_days = is_fresh_listing_max_1_week(sym)
        if is_fresh:
            fresh_movers.append((sym, raw_pct, age_days))
            if len(fresh_movers) >= MAX_SCAN_CANDIDATES:
                break
        time.sleep(0.05)
    return fresh_movers

def compute_indicators(df):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["vol_ma20"] = df["volume"].rolling(20, min_periods=3).mean()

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
    return df

def evaluate_fresh_listing_setup(symbol, raw_pct_24h, age_days):
    """Wajib Benar-Benar Patah (Tembus Bawah EMA20 + Lower High Huruf M + RSI < 48) pada Koin Baru <= 7 Hari."""
    df_15m = fetch_klines(symbol, "15m", 80)
    if df_15m is None or len(df_15m) < 24:
        return None

    df_15m = compute_indicators(df_15m)
    c_last = df_15m.iloc[-2]
    live_bar = df_15m.iloc[-1]

    price = float(live_bar["close"])
    prev_open = float(c_last["open"])
    prev_close = float(c_last["close"])
    prev_high = float(c_last["high"])
    prev_low = float(c_last["low"])
    ema20_prev = float(c_last["ema20"])
    ema20_live = float(live_bar["ema20"])
    ema20_earlier = float(df_15m.iloc[-5]["ema20"])
    atr = float(c_last["atr"])
    rsi = float(c_last["rsi"])
    vol = float(c_last["volume"])
    vol_ma = float(c_last["vol_ma20"])
    atr_pct = atr / price if price > 0 else 0.0

    if price <= 0 or atr <= 0 or atr_pct < MIN_ATR_PCT or vol_ma <= 0:
        return None

    vol_ratio = vol / vol_ma
    candle_range = prev_high - prev_low
    body_size = abs(prev_close - prev_open)
    if candle_range <= 0 or (body_size / candle_range) < 0.42 or vol_ratio < 0.90:
        return None

    # Struktur 24 candle (6 jam terakhir) dibagi menjadi gelombang puncak utama (12 candle awal) & pantulan gagal (12 candle akhir)
    win_24 = df_15m.iloc[-26:-2]
    first_half = win_24.iloc[:12]
    second_half = win_24.iloc[12:]

    major_peak = float(first_half["high"].max())
    lower_high_peak = float(second_half["high"].max())
    neckline_low = float(win_24["low"].min())
    major_valley = float(first_half["low"].min())
    higher_low_base = float(second_half["low"].min())
    breakout_high = float(win_24["high"].max())

    # =========================================================================
    # 1. SHORT BENAR-BENAR PATAH (Pola Huruf M / Lower High + Jebol EMA20 + RSI < 48)
    # =========================================================================
    truly_broken_down = (
        (lower_high_peak < major_peak)
        and (prev_close < ema20_prev)
        and (price < ema20_live)
        and (ema20_prev < ema20_earlier)
        and (prev_close < neckline_low)
        and (prev_close < prev_open)
        and (price <= prev_close)
        and (30.0 <= rsi < 48.0)
    )

    if truly_broken_down:
        sl_price = max(max(prev_high, ema20_prev) + (0.45 * atr), price * 1.02)
        sl_dist = sl_price - price
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            sl_dist = price * MAX_SL_DISTANCE_PCT
            sl_price = price + sl_dist
        tp_dist = max(sl_dist * 2.3, price * 0.045)
        tp_price = max(price - tp_dist, price * 0.55)
        return {
            "symbol": symbol,
            "setup": "TRUE-BREAKDOWN-SHORT",
            "direction": "SHORT",
            "order_side": "SELL",
            "price": price,
            "sl": sl_price,
            "tp": tp_price,
            "age_days": age_days,
            "rsi": rsi,
            "pct_24h": raw_pct_24h,
            "score": abs(raw_pct_24h) + (vol_ratio * 10.0),
        }

    # =========================================================================
    # 2. LONG GELOMBANG AWAL TERKONFIRMASI (Higher Low + Tembus Atas EMA20 + RSI 52-72)
    # =========================================================================
    truly_broken_up = (
        (raw_pct_24h <= 65.0)
        and (higher_low_base > major_valley)
        and (prev_close > ema20_prev)
        and (price > ema20_live)
        and (ema20_prev > ema20_earlier)
        and (prev_close > breakout_high)
        and (prev_close > prev_open)
        and (price >= prev_close)
        and (52.0 <= rsi <= 72.0)
    )

    if truly_broken_up:
        sl_price = min(min(prev_low, ema20_prev) - (0.45 * atr), price * 0.98)
        sl_dist = price - sl_price
        if (sl_dist / price) > MAX_SL_DISTANCE_PCT:
            sl_dist = price * MAX_SL_DISTANCE_PCT
            sl_price = price - sl_dist
        tp_dist = max(sl_dist * 2.3, price * 0.045)
        tp_price = price + tp_dist
        return {
            "symbol": symbol,
            "setup": "TRUE-BREAKOUT-LONG",
            "direction": "LONG",
            "order_side": "BUY",
            "price": price,
            "sl": sl_price,
            "tp": tp_price,
            "age_days": age_days,
            "rsi": rsi,
            "pct_24h": raw_pct_24h,
            "score": abs(raw_pct_24h) + (vol_ratio * 10.0),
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

def place_realtime_trailing_stop(symbol, direction, qty, entry_price, price_prec):
    close_side = "SELL" if direction == "LONG" else "BUY"
    pos_side = "LONG" if direction == "LONG" else "SHORT"
    act_price = entry_price * (1.0 + TRAILING_ACTIVATION_PCT) if direction == "LONG" else entry_price * (1.0 - TRAILING_ACTIVATION_PCT)
    act_str = f"{act_price:.{price_prec}f}"

    tr_params = {
        "symbol": symbol,
        "side": close_side,
        "type": "TRAILING_STOP_MARKET",
        "activationPrice": act_str,
        "priceRate": TRAILING_CALLBACK_RATE,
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
    ok_tr, act_str = place_realtime_trailing_stop(sym, signal["direction"], qty, signal["price"], spec["pricePrecision"])

    state["active_trade"] = {
        "symbol": sym,
        "direction": signal["direction"],
        "open_ts": int(time.time()),
    }
    save_state(state)

    print(
        f"[{signal['setup']}] {sym} ({signal['direction']}) | Usia={signal['age_days']}h | RSI={signal['rsi']:.1f} | "
        f"Qty={qty} | Entry~{signal['price']} | SL={signal['sl']:.{spec['pricePrecision']}f} ({ok_sl}) | "
        f"TP={signal['tp']:.{spec['pricePrecision']}f} ({ok_tp}) | TrailingRT@{act_str} ({ok_tr})"
    )
    send_telegram(
        f"{signal['setup']}: {sym} ({signal['direction']})\nUsia: {signal['age_days']} hari | RSI: {signal['rsi']:.1f}\n"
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
            print(f"[TIME-STOP {MAX_STAGNANT_HOURS:.1f}J] {sym} bergerak datar ({move_pct*100:+.2f}%). Posisi ditutup agar slot siap menangkap koin baru.")
            return

    tr_orders = [o for o in orders if "TRAILING" in o.get("type", "")]
    print(
        f"[KAWAL KOIN BARU] {sym} ({direction}) aktif ({elapsed_hours:.1f}j) | Entry={entry_price} | "
        f"Harga={mark_price} ({move_pct*100:+.2f}%) | TrailingRT={'AKTIF' if tr_orders else 'STANDBY'}"
    )

def write_report(avail, equity, active_count, daily_dd_pct):
    lines = [
        "==========================================",
        "   LAPORAN BOT KOIN BARU <= 7 HARI (PATAH)",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Saldo Tersedia  : {avail:.4f} USDT",
        f"Ekuitas Saat Ini: {equity:.4f} USDT",
        f"Perubahan Harian: {daily_dd_pct:+.2f}%",
        f"Slot Aktif      : {active_count}/{MAX_SLOTS} (Alokasi {int(RISK_PER_TRADE*100)}% | Max SL {int(MAX_SL_DISTANCE_PCT*100)}%)",
        f"Filter Wajib    : Usia <= {MAX_LISTING_DAYS} Hari + Benar-Benar Patah EMA20 & RSI < 48",
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def main():
    print(f"=== BOT SNIPER KOIN BARU <= {MAX_LISTING_DAYS} HARI (BENAR-BENAR PATAH) ({now_wib()}) ===")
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

    print(f"[SLOT KOSONG] Memindai koin listing baru <= {MAX_LISTING_DAYS} hari yang benar-benar patah struktur...")
    fresh_movers = get_fresh_movers(contracts_info)

    best_signal = None
    for sym, raw_pct, age_days in fresh_movers:
        sig = evaluate_fresh_listing_setup(sym, raw_pct, age_days)
        if sig:
            if best_signal is None or sig["score"] > best_signal["score"]:
                best_signal = sig
        time.sleep(0.08)

    if best_signal:
        print(
            f"[JUARA #1 {best_signal['setup']}] {best_signal['symbol']} ({best_signal['direction']}) | "
            f"Usia={best_signal['age_days']}h | RSI={best_signal['rsi']:.1f}"
        )
        open_position(best_signal, equity, contracts_info, state)
    else:
        print(f"[HOLD] Belum ada koin listing baru (<= {MAX_LISTING_DAYS} hari) yang benar-benar patah struktur saat ini.")

    write_report(avail, equity, len(get_open_positions()), daily_change_pct)

if __name__ == "__main__":
    main()
