import os
import time
import json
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

BASE_URL = "https://open-api.bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

MAX_SLOTS = 1
RISK_PER_TRADE = 0.35
MIN_24H_VOLUME_USDT = 25_000_000.0
MAX_SCAN_CANDIDATES = 30
MIN_NET_MOVE_PCT = 0.0038
WIB = timezone(timedelta(hours=7))


def now_wib():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def send_telegram(msg):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass


def sign_params(params):
    sorted_keys = sorted(params.keys())
    query = "&".join(f"{k}={params[k]}" for k in sorted_keys)
    sig = hmac.new(SECRET_KEY.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query}&signature={sig}"


def bingx_request(method, path, params=None, signed=True, retries=4):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    for attempt in range(retries):
        try:
            req_params = dict(params)
            if signed:
                req_params["timestamp"] = int(time.time() * 1000)
                req_params["recvWindow"] = 10000
                qs = sign_params(req_params)
            else:
                qs = urllib.parse.urlencode(req_params)
            url = f"{BASE_URL}{path}?{qs}" if qs else f"{BASE_URL}{path}"
            if method == "GET":
                resp = requests.get(url, headers=headers, timeout=15)
            elif method == "POST":
                resp = requests.post(url, headers=headers, timeout=15)
            elif method == "DELETE":
                resp = requests.delete(url, headers=headers, timeout=15)
            else:
                raise ValueError("Unsupported HTTP method")
            data = resp.json()
            code = data.get("code", -1)
            if code == 0:
                return data
            if code in (100410, 100419, 100421) or "retry" in str(data.get("msg", "")).lower():
                time.sleep(1.5 * (attempt + 1))
                continue
            return data
        except Exception as e:
            if attempt == retries - 1:
                return {"code": -1, "msg": str(e)}
            time.sleep(1.5 * (attempt + 1))
    return {"code": -1, "msg": "Max retries exceeded"}


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("active", {})
                data.setdefault("manual_locks", {})
                data.setdefault("fail_counts", {})
                data.setdefault("history", [])
                data.setdefault("initial_equity", None)
                return data
        except Exception:
            pass
    return {
        "active": {},
        "manual_locks": {},
        "fail_counts": {},
        "history": [],
        "initial_equity": None,
    }


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def get_account_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res.get("code") == 0:
        bal = res.get("data", {}).get("balance", {})
        equity = float(bal.get("equity", 0))
        available = float(bal.get("availableMargin", 0))
        return equity, available
    return 0.0, 0.0


def get_open_positions():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    positions = []
    if res.get("code") == 0:
        for p in res.get("data", []):
            amt = float(p.get("positionAmt", 0))
            if abs(amt) > 0:
                positions.append(p)
    return positions


def get_open_orders(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": symbol}, signed=True)
    if res.get("code") == 0:
        return res.get("data", {}).get("orders", [])
    return []


def cancel_order(symbol, order_id):
    return bingx_request(
        "DELETE",
        "/openApi/swap/v2/trade/order",
        {"symbol": symbol, "orderId": order_id},
        signed=True,
    )


def get_recent_income(symbol):
    res = bingx_request(
        "GET",
        "/openApi/swap/v2/user/income",
        {"symbol": symbol, "limit": 20},
        signed=True,
    )
    pnl = 0.0
    fee = 0.0
    if res.get("code") == 0:
        now_ms = int(time.time() * 1000)
        for item in res.get("data", []):
            t = int(item.get("time", 0))
            if now_ms - t <= 3600 * 1000:
                inc_type = item.get("incomeType", "")
                val = float(item.get("income", 0))
                if inc_type == "REALIZED_PNL":
                    pnl += val
                elif inc_type == "TRADING_FEE":
                    fee += val
    return pnl, fee


def get_klines(symbol, interval, limit=100):
    res = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
        signed=False,
    )
    if res.get("code") != 0:
        return None
    raw = res.get("data", [])
    if not raw or len(raw) < 55:
        return None
    df = pd.DataFrame(raw)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["open", "high", "low", "close", "volume"]).reset_index(drop=True)
    if "time" in df.columns:
        df = df.sort_values("time").reset_index(drop=True)
    return df


def compute_indicators(df):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / 14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))
    df["rsi"] = df["rsi"].fillna(50.0)

    tr1 = high - low
    tr2 = (high - close.shift(1)).abs()
    tr3 = (low - close.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    atr_smooth = tr.ewm(alpha=1 / 14, adjust=False).mean().replace(0, np.nan)
    plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_smooth
    minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_smooth
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0.0)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df["plus_di"] = plus_di.fillna(0.0)
    df["minus_di"] = minus_di.fillna(0.0)
    df["vol_ma20"] = df["volume"].rolling(20).mean().fillna(df["volume"])
    return df


def get_contract_info(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts", {}, signed=False)
    if res.get("code") == 0:
        for c in res.get("data", []):
            if c.get("symbol") == symbol:
                return c
    return None


def set_margin_and_leverage(symbol, side, leverage):
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/marginType",
        {"symbol": symbol, "marginType": "ISOLATED"},
        signed=True,
    )
    pos_side = "LONG" if side == "BUY" else "SHORT"
    bingx_request(
        "POST",
        "/openApi/swap/v2/trade/leverage",
        {"symbol": symbol, "side": pos_side, "leverage": leverage},
        signed=True,
    )


def place_protection_order(symbol, close_side, pos_side, qty, stop_price, order_type, price_precision):
    price_str = f"{stop_price:.{price_precision}f}"
    for w_type in ("MARK_PRICE", "CONTRACT_PRICE"):
        params = {
            "symbol": symbol,
            "side": close_side,
            "positionSide": pos_side,
            "type": order_type,
            "quantity": qty,
            "stopPrice": price_str,
            "workingType": w_type,
        }
        res = bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)
        if res.get("code") == 0:
            return True, res.get("data", {}).get("order", {}).get("orderId")
    return False, None


def atomic_sync_sl_tp(symbol, pos_side, qty, new_sl, new_tp, price_precision):
    close_side = "SELL" if pos_side == "LONG" else "BUY"
    existing = get_open_orders(symbol)
    old_sl_ids = [o["orderId"] for o in existing if "STOP" in o.get("type", "") and "TAKE_PROFIT" not in o.get("type", "")]
    old_tp_ids = [o["orderId"] for o in existing if "TAKE_PROFIT" in o.get("type", "")]

    if new_sl is not None:
        ok_sl, _ = place_protection_order(symbol, close_side, pos_side, qty, new_sl, "STOP_MARKET", price_precision)
        if ok_sl:
            for oid in old_sl_ids:
                cancel_order(symbol, oid)
        else:
            fallback_sl = new_sl * 0.992 if pos_side == "LONG" else new_sl * 1.008
            ok_fb, _ = place_protection_order(symbol, close_side, pos_side, qty, fallback_sl, "STOP_MARKET", price_precision)
            if ok_fb:
                for oid in old_sl_ids:
                    cancel_order(symbol, oid)

    if new_tp is not None:
        ok_tp, _ = place_protection_order(symbol, close_side, pos_side, qty, new_tp, "TAKE_PROFIT_MARKET", price_precision)
        if ok_tp:
            for oid in old_tp_ids:
                cancel_order(symbol, oid)
    else:
        for oid in old_tp_ids:
            cancel_order(symbol, oid)


def close_position_market(symbol, pos_side, qty):
    close_side = "SELL" if pos_side == "LONG" else "BUY"
    orders = get_open_orders(symbol)
    for o in orders:
        cancel_order(symbol, o["orderId"])
    return bingx_request(
        "POST",
        "/openApi/swap/v2/trade/order",
        {
            "symbol": symbol,
            "side": close_side,
            "positionSide": pos_side,
            "type": "MARKET",
            "quantity": qty,
        },
        signed=True,
    )


def get_btc_critical_status():
    df15 = get_klines("BTC-USDT", "15m", 80)
    if df15 is None:
        return False
    df15 = compute_indicators(df15)
    last = df15.iloc[-2]
    recent_low = df15["low"].iloc[-20:-1].min()
    dist_to_low = (last["close"] - recent_low) / last["close"]
    bearish_pressure = (last["close"] < last["ema20"] < last["ema50"]) and (last["minus_di"] > last["plus_di"])
    return bearish_pressure and (dist_to_low < 0.015)


def scan_liquid_technical_trends():
    res = bingx_request("GET", "/openApi/swap/v2/quote/ticker", {}, signed=False)
    if res.get("code") != 0:
        return []
    tickers = res.get("data", [])
    liquid = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("-USDT"):
            continue
        if any(st in sym for st in ("USDC", "FDUSD", "TUSD", "USDP", "DAI")):
            continue
        qvol = float(t.get("quoteVolume", 0))
        if qvol >= MIN_24H_VOLUME_USDT:
            liquid.append((sym, qvol))

    liquid.sort(key=lambda x: x[1], reverse=True)
    top_symbols = [x[0] for x in liquid[:MAX_SCAN_CANDIDATES]]

    btc_critical = get_btc_critical_status()
    candidates = []

    for sym in top_symbols:
        df1h = get_klines(sym, "1h", 80)
        df15 = get_klines(sym, "15m", 100)
        if df1h is None or df15 is None:
            continue

        df1h = compute_indicators(df1h)
        df15 = compute_indicators(df15)

        c1h = df1h.iloc[-2]
        p1h = df1h.iloc[-3]
        c15 = df15.iloc[-2]
        p15 = df15.iloc[-3]

        adx15 = float(c15["adx"])
        rsi15 = float(c15["rsi"])
        atr15 = float(c15["atr"])
        close15 = float(c15["close"])

        if adx15 < 25.0 or atr15 <= 0 or close15 <= 0:
            continue

        body15 = abs(float(c15["close"]) - float(c15["open"]))
        if body15 > 2.5 * atr15:
            continue

        long_1h = (c1h["close"] > c1h["ema20"] > c1h["ema50"]) and (c1h["ema20"] > p1h["ema20"])
        long_15m = (
            (c15["close"] > c15["ema20"] > c15["ema50"])
            and (c15["ema20"] > p15["ema20"])
            and (c15["plus_di"] > c15["minus_di"])
            and (42.0 <= rsi15 <= 68.0)
        )

        short_1h = (c1h["close"] < c1h["ema20"] < c1h["ema50"]) and (c1h["ema20"] < p1h["ema20"])
        short_15m = (
            (c15["close"] < c15["ema20"] < c15["ema50"])
            and (c15["ema20"] < p15["ema20"])
            and (c15["minus_di"] > c15["plus_di"])
            and (32.0 <= rsi15 <= 58.0)
        )

        swing_high = float(df15["high"].iloc[-18:-2].max())
        swing_low = float(df15["low"].iloc[-18:-2].min())

        side = None
        sl_price = None
        tp_price = None

        if long_1h and long_15m:
            if sym != "BTC-USDT" and btc_critical:
                continue
            if c15["close"] >= swing_high * 0.9985 and c15["close"] > p15["close"]:
                side = "BUY"
                sl_price = min(float(df15["low"].iloc[-5:-1].min()), close15 - 1.3 * atr15)
                risk_dist = close15 - sl_price
                if risk_dist <= 0:
                    continue
                tp_price = close15 + max(2.2 * atr15, 1.8 * risk_dist)
        elif short_1h and short_15m:
            if c15["close"] <= swing_low * 1.0015 and c15["close"] < p15["close"]:
                side = "SHORT"
                sl_price = max(float(df15["high"].iloc[-5:-1].max()), close15 + 1.3 * atr15)
                risk_dist = sl_price - close15
                if risk_dist <= 0:
                    continue
                tp_price = close15 - max(2.2 * atr15, 1.8 * risk_dist)

        if not side:
            continue

        reward_pct = abs(tp_price - close15) / close15
        risk_pct = abs(close15 - sl_price) / close15
        if reward_pct < MIN_NET_MOVE_PCT or risk_pct <= 0 or (reward_pct / risk_pct) < 1.5:
            continue

        vol_ratio = float(c15["volume"]) / max(float(c15["vol_ma20"]), 1.0)
        ema_gap_pct = abs(float(c15["ema20"]) - float(c15["ema50"])) / close15 * 100.0
        score = adx15 + (ema_gap_pct * 8.0) + min(vol_ratio, 3.0) * 3.0

        candidates.append(
            {
                "symbol": sym,
                "side": side,
                "score": round(score, 2),
                "adx": round(adx15, 1),
                "rsi": round(rsi15, 1),
                "entry": close15,
                "sl": sl_price,
                "tp": tp_price,
                "atr": atr15,
            }
        )

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates


def sync_closed_positions(state, open_positions):
    open_syms = {p["symbol"] for p in open_positions}
    closed_syms = [s for s in list(state["active"].keys()) if s not in open_syms]
    for sym in closed_syms:
        info = state["active"].pop(sym)
        pnl, fee = get_recent_income(sym)
        net = pnl + fee
        status = "MENANG" if net > 0 else "KALAH"
        key = f"{sym}_{info.get('side', '')}"
        if status == "KALAH":
            state["fail_counts"][key] = state["fail_counts"].get(key, 0) + 1
        else:
            state["fail_counts"][key] = 0

        record = {
            "time": now_wib(),
            "symbol": sym,
            "side": info.get("side"),
            "entry": info.get("entry"),
            "pnl": round(pnl, 4),
            "fee": round(fee, 4),
            "net": round(net, 4),
            "status": status,
        }
        state["history"].append(record)
        print(f"[TUTUP] {sym} ({info.get('side')}) -> {status} | Net: {net:+.4f} USDT")
        send_telegram(f"TUTUP {info.get('side')} {sym}\nStatus: {status}\nNet PnL: {net:+.4f} USDT")


def manage_single_active_position(state, pos):
    sym = pos["symbol"]
    amt = float(pos["positionAmt"])
    pos_side = "LONG" if amt > 0 else "SHORT"
    qty = abs(amt)
    entry = float(pos.get("avgPrice", 0))
    unrealized = float(pos.get("unrealizedProfit", 0))

    if sym not in state["active"]:
        print(f"[MANUAL LOCK] {sym} ({pos_side}) terdeteksi sebagai order manual pemilik. Bot tidak ikut campur.")
        return

    meta = state["active"][sym]
    c_info = get_contract_info(sym)
    price_prec = int(c_info.get("pricePrecision", 4)) if c_info else 4

    df15 = get_klines(sym, "15m", 80)
    if df15 is None:
        print(f"[HOLD] {sym}: Data candle belum lengkap, mempertahankan pengaman.")
        return

    df15 = compute_indicators(df15)
    c15 = df15.iloc[-2]
    close15 = float(c15["close"])
    atr15 = float(c15["atr"])
    adx15 = float(c15["adx"])

    old_sl = float(meta.get("sl", 0))
    old_tp = meta.get("tp")
    target_dist = abs(float(meta.get("initial_tp", close15)) - entry) if meta.get("initial_tp") else (2.2 * atr15)
    cur_gain = (close15 - entry) if pos_side == "LONG" else (entry - close15)
    progress = (cur_gain / target_dist) if target_dist > 0 else 0.0

    opposing_strong = (
        (pos_side == "LONG" and adx15 >= 28.0 and c15["close"] < c15["ema20"] < c15["ema50"] and c15["minus_di"] > c15["plus_di"])
        or (pos_side == "SHORT" and adx15 >= 28.0 and c15["close"] > c15["ema20"] > c15["ema50"] and c15["plus_di"] > c15["minus_di"])
    )
    if opposing_strong:
        print(f"[EXIT PEMBALIKAN] {sym}: Tren kuat berbalik arah (ADX={adx15:.1f}), menutup posisi.")
        close_position_market(sym, pos_side, qty)
        return

    if progress >= 0.60:
        reversal_candle = (
            (pos_side == "LONG" and c15["close"] < c15["open"] and abs(c15["close"] - c15["open"]) > 1.2 * atr15)
            or (pos_side == "SHORT" and c15["close"] > c15["open"] and abs(c15["close"] - c15["open"]) > 1.2 * atr15)
        )
        if reversal_candle:
            print(f"[EXIT 60%] {sym}: Tercapai {progress*100:.0f}% dan muncul pembalikan deras, mengunci profit.")
            close_position_market(sym, pos_side, qty)
            return

    new_sl = old_sl
    new_tp = old_tp

    if adx15 >= 26.0 and cur_gain > 0.8 * atr15:
        new_tp = None
        if pos_side == "LONG":
            trail_sl = max(entry * 1.0012, close15 - 0.85 * atr15)
            if trail_sl > new_sl:
                new_sl = trail_sl
        else:
            trail_sl = min(entry * 0.9988, close15 + 0.85 * atr15)
            if new_sl == 0 or trail_sl < new_sl:
                new_sl = trail_sl
        mode_label = "TREN_KUAT_TRAILING"
    else:
        if pos_side == "LONG":
            struct_sl = float(df15["low"].iloc[-6:-1].min())
            if struct_sl > new_sl and struct_sl < close15 * 0.996:
                new_sl = struct_sl
        else:
            struct_sl = float(df15["high"].iloc[-6:-1].max())
            if (new_sl == 0 or struct_sl < new_sl) and struct_sl > close15 * 1.004:
                new_sl = struct_sl
        mode_label = "KAWAL_STRUKTUR"

    atomic_sync_sl_tp(sym, pos_side, qty, new_sl, new_tp, price_prec)
    meta["sl"] = new_sl
    meta["tp"] = new_tp
    state["active"][sym] = meta
    tp_text = "TRAILING" if new_tp is None else f"{new_tp:.{price_prec}f}"
    print(
        f"[UPDATE 5M] {sym} ({pos_side}) | Mode={mode_label} | PnL={unrealized:+.4f} USDT | "
        f"SL={new_sl:.{price_prec}f} | TP={tp_text}"
    )


def execute_new_trade(state, cand, available_margin):
    sym = cand["symbol"]
    side = cand["side"]
    pos_side = "LONG" if side == "BUY" else "SHORT"
    key = f"{sym}_{side}"

    if state["fail_counts"].get(key, 0) >= 2:
        print(f"[SKIP LOCK] {sym} ({side}) terkunci sementara setelah 2x gagal beruntun.")
        return

    c_info = get_contract_info(sym)
    if not c_info:
        return

    price_prec = int(c_info.get("pricePrecision", 4))
    qty_prec = int(c_info.get("quantityPrecision", 2))
    min_qty = float(c_info.get("tradeMinQuantity", 0))
    leverage = 5 if sym == "BTC-USDT" else 4

    set_margin_and_leverage(sym, side, leverage)

    margin_use = available_margin * RISK_PER_TRADE
    notional = margin_use * leverage
    raw_qty = notional / cand["entry"]
    qty = round(raw_qty, qty_prec)

    if qty < min_qty or qty <= 0:
        print(f"[SKIP LOT] {sym}: Qty {qty} di bawah minimal {min_qty}.")
        return

    res = bingx_request(
        "POST",
        "/openApi/swap/v2/trade/order",
        {
            "symbol": sym,
            "side": side,
            "positionSide": pos_side,
            "type": "MARKET",
            "quantity": qty,
        },
        signed=True,
    )

    if res.get("code") == 0:
        atomic_sync_sl_tp(sym, pos_side, qty, cand["sl"], cand["tp"], price_prec)
        state["active"][sym] = {
            "side": side,
            "pos_side": pos_side,
            "entry": cand["entry"],
            "sl": cand["sl"],
            "tp": cand["tp"],
            "initial_tp": cand["tp"],
            "opened_at": now_wib(),
            "score": cand["score"],
        }
        msg = (
            f"BUKA {pos_side} {sym} (Skor Tren: {cand['score']} | ADX: {cand['adx']})\n"
            f"Entry: {cand['entry']:.{price_prec}f}\n"
            f"SL: {cand['sl']:.{price_prec}f} | TP: {cand['tp']:.{price_prec}f}"
        )
        print(f"[ENTRY JUARA #1] {msg.replace(chr(10), ' | ')}")
        send_telegram(msg)
    else:
        print(f"[GAGAL ENTRY] {sym}: {res.get('msg')}")


def write_report(state, equity, available, open_positions):
    if state["initial_equity"] is None and equity > 0:
        state["initial_equity"] = equity

    init_eq = state["initial_equity"] or equity
    growth_pct = ((equity - init_eq) / init_eq * 100.0) if init_eq > 0 else 0.0
    hist = state["history"]
    wins = sum(1 for h in hist if h.get("status") == "MENANG")
    losses = sum(1 for h in hist if h.get("status") == "KALAH")
    total_closed = len(hist)
    win_rate = (wins / total_closed * 100.0) if total_closed > 0 else 0.0
    total_fee = sum(float(h.get("fee", 0)) for h in hist)
    total_net = sum(float(h.get("net", 0)) for h in hist)

    lines = [
        "====================================================",
        "   LAPORAN PEMINDAI TREN TEKNIKAL BINGX (1 SLOT)    ",
        "====================================================",
        f"UPDATE TERAKHIR     : {now_wib()}",
        f"Modal Awal Basis    : {init_eq:.4f} USDT",
        f"Ekuitas Saat Ini    : {equity:.4f} USDT ({growth_pct:+.2f}%)",
        f"Saldo Tersedia      : {available:.4f} USDT",
        f"Slot Posisi Aktif   : {len(open_positions)} / {MAX_SLOTS}",
        "----------------------------------------------------",
        f"Total Transaksi     : {total_closed} (Menang: {wins} | Kalah: {losses})",
        f"Win Rate            : {win_rate:.1f}%",
        f"Total Biaya Fee     : {total_fee:.4f} USDT",
        f"Total PnL Bersih    : {total_net:+.4f} USDT",
        "====================================================",
        "RIWAYAT TRANSAKSI TERAKHIR:",
    ]

    if not hist:
        lines.append("- Belum ada transaksi tertutup sejak pencatatan ini.")
    else:
        for h in hist[-15:]:
            lines.append(
                f"- [{h['time']}] {h['side']} {h['symbol']} | {h['status']} | Net: {h['net']:+.4f} USDT"
            )

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    print(f"=== BOT PEMINDAI TREN TEKNIKAL 1 SLOT ({now_wib()}) ===")
    state = load_state()
    equity, available = get_account_balance()
    open_positions = get_open_positions()
    print(f"Saldo Tersedia: {available:.4f} USDT | Ekuitas: {equity:.4f} USDT | Slot Terisi: {len(open_positions)}/{MAX_SLOTS}")

    sync_closed_positions(state, open_positions)

    # ATURAN UTAMA: Jika 1 slot sudah terisi, HENTIKAN pemindaian koin lain hingga posisi selesai!
    if len(open_positions) >= MAX_SLOTS:
        print("[SLOT TERISI] Pemindaian pasar dilewati. Fokus mengawal 1 posisi aktif hingga selesai.")
        for pos in open_positions:
            manage_single_active_position(state, pos)
        write_report(state, equity, available, open_positions)
        save_state(state)
        return

    # Pemindaian hanya berjalan ketika slot kosong (0/1)
    print("[SLOT KOSONG] Memindai 30 koin likuid untuk mencari 1 tren teknikal terkuat...")
    candidates = scan_liquid_technical_trends()
    if not candidates:
        print("[HOLD] Belum ada koin yang lolos syarat tren teknikal kuat (1h + 15m + ADX>=25 + Profit>Fee).")
    else:
        best = candidates[0]
        print(f"[JUARA #1] {best['symbol']} ({best['side']}) | Skor={best['score']} | ADX={best['adx']} | RSI={best['rsi']}")
        execute_new_trade(state, best, available)

    open_positions = get_open_positions()
    write_report(state, equity, available, open_positions)
    save_state(state)


if __name__ == "__main__":
    main()
