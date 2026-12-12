import os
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

BASE_URL = "https://open-api.bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

MAX_SLOTS = 1
RISK_PER_TRADE = 0.35
MIN_24H_VOLUME_USDT = 1_000_000.0
MAX_SCAN_CANDIDATES = 100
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
    query_str = "&".join(f"{k}={urllib.parse.quote(str(params[k]), safe='')}" for k in sorted_keys)
    signature = hmac.new(SECRET_KEY.encode("utf-8"), query_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query_str}&signature={signature}"


def api_request(method, path, params=None, signed=True):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        query_with_sig = sign_params(params)
        url = f"{BASE_URL}{path}?{query_with_sig}"
    else:
        query_str = urllib.parse.urlencode(params)
        url = f"{BASE_URL}{path}?{query_str}" if query_str else f"{BASE_URL}{path}"
    try:
        if method == "GET":
            resp = requests.get(url, headers=headers, timeout=15)
        elif method == "POST":
            resp = requests.post(url, headers=headers, timeout=15)
        elif method == "DELETE":
            resp = requests.delete(url, headers=headers, timeout=15)
        else:
            return {"code": -1, "msg": "Unsupported HTTP method"}
        return resp.json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}


def load_state():
    default_state = {
        "initial_equity": None,
        "managed_positions": {},
        "closed_trades": [],
        "fail_tracker": {},
        "manual_closed_guard": {}
    }
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        import json
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in default_state.items():
            if k not in data:
                data[k] = v
        return data
    except Exception:
        return default_state


def save_state(state):
    import json
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass


def get_account_balance():
    res = api_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res.get("code") == 0 and "data" in res:
        bal = res["data"].get("balance", {})
        equity = float(bal.get("equity", 0.0))
        available = float(bal.get("availableMargin", 0.0))
        return available, equity
    return 0.0, 0.0


def get_open_positions():
    res = api_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    positions = []
    if res.get("code") == 0 and isinstance(res.get("data"), list):
        for p in res["data"]:
            amt = float(p.get("positionAmt", 0.0))
            if abs(amt) > 0:
                pos_side = p.get("positionSide", "BOTH")
                if pos_side == "BOTH":
                    direction = "LONG" if amt > 0 else "SHORT"
                else:
                    direction = pos_side.upper()
                positions.append({
                    "symbol": p.get("symbol"),
                    "direction": direction,
                    "positionSide": pos_side,
                    "qty": abs(amt),
                    "entryPrice": float(p.get("avgPrice", 0.0)),
                    "markPrice": float(p.get("markPrice", 0.0)),
                    "unrealizedProfit": float(p.get("unrealizedProfit", 0.0)),
                    "leverage": int(float(p.get("leverage", 4)))
                })
    return positions


def get_open_orders(symbol):
    res = api_request("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": symbol}, signed=True)
    if res.get("code") == 0 and "data" in res:
        orders = res["data"].get("orders", [])
        return orders if isinstance(orders, list) else []
    return []


def cancel_order(symbol, order_id):
    return api_request("DELETE", "/openApi/swap/v2/trade/order", {"symbol": symbol, "orderId": order_id}, signed=True)


def get_contract_info():
    res = api_request("GET", "/openApi/swap/v2/quote/contracts", signed=False)
    contracts = {}
    if res.get("code") == 0 and isinstance(res.get("data"), list):
        for c in res["data"]:
            sym = c.get("symbol")
            if sym and sym.endswith("-USDT"):
                contracts[sym] = {
                    "pricePrecision": int(c.get("pricePrecision", 4)),
                    "quantityPrecision": int(c.get("quantityPrecision", 2)),
                    "tradeMinQuantity": float(c.get("tradeMinQuantity", 0.0)),
                    "tradeMinUSDT": float(c.get("tradeMinUSDT", 5.0)),
                    "maxLeverage": int(float(c.get("maxLeverage", 20)))
                }
    return contracts


def get_top_liquid_symbols(contracts):
    res = api_request("GET", "/openApi/swap/v2/quote/ticker", signed=False)
    candidates = []
    if res.get("code") == 0 and isinstance(res.get("data"), list):
        for t in res["data"]:
            sym = t.get("symbol")
            if sym not in contracts:
                continue
            try:
                quote_vol = float(t.get("quoteVolume", 0.0))
                last_price = float(t.get("lastPrice", 0.0))
            except Exception:
                continue
            if quote_vol >= MIN_24H_VOLUME_USDT and last_price > 0:
                candidates.append((sym, quote_vol, last_price))
    candidates.sort(key=lambda x: x[1], reverse=True)
    return candidates[:MAX_SCAN_CANDIDATES]


def get_klines(symbol, interval, limit=120):
    res = api_request("GET", "/openApi/swap/v3/quote/klines", {"symbol": symbol, "interval": interval, "limit": limit}, signed=False)
    if res.get("code") == 0 and isinstance(res.get("data"), list) and len(res["data"]) >= 60:
        rows = []
        for k in res["data"]:
            rows.append({
                "time": int(k.get("time", 0)),
                "open": float(k.get("open", 0.0)),
                "high": float(k.get("high", 0.0)),
                "low": float(k.get("low", 0.0)),
                "close": float(k.get("close", 0.0)),
                "volume": float(k.get("volume", 0.0))
            })
        df = pd.DataFrame(rows).sort_values("time").reset_index(drop=True)
        return df
    return None


def compute_indicators(df):
    close = df["close"]
    high = df["high"]
    low = df["low"]

    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = (100 - (100 / (1 + rs))).fillna(50.0)

    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)

    plus_di = 100 * (plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr.replace(0, np.nan))
    minus_di = 100 * (minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr.replace(0, np.nan))
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0.0)
    adx = dx.ewm(alpha=1 / 14, adjust=False).mean().fillna(0.0)

    return {
        "ema20": ema20,
        "ema50": ema50,
        "rsi": rsi,
        "atr": atr,
        "adx": adx,
        "plus_di": plus_di.fillna(0.0),
        "minus_di": minus_di.fillna(0.0)
    }


def check_btc_critical_down():
    df15 = get_klines("BTC-USDT", "15m", limit=80)
    if df15 is None or len(df15) < 55:
        return False
    ind = compute_indicators(df15)
    c_now = df15["close"].iloc[-2]
    ema50_now = ind["ema50"].iloc[-2]
    adx_now = ind["adx"].iloc[-2]
    minus_di = ind["minus_di"].iloc[-2]
    plus_di = ind["plus_di"].iloc[-2]
    low_24 = df15["low"].iloc[-26:-2].min()
    dist_to_low = (c_now - low_24) / c_now if c_now > 0 else 1.0
    if c_now < ema50_now and minus_di > plus_di and adx_now >= 22 and dist_to_low <= 0.015:
        return True
    return False


def evaluate_technical_trend(symbol, btc_critical_down, fail_tracker):
    df1h = get_klines(symbol, "1h", limit=90)
    df15 = get_klines(symbol, "15m", limit=100)
    if df1h is None or df15 is None or len(df1h) < 60 or len(df15) < 60:
        return None

    ind1h = compute_indicators(df1h)
    ind15 = compute_indicators(df15)

    c1h = df1h["close"].iloc[-2]
    e20_1h = ind1h["ema20"].iloc[-2]
    e50_1h = ind1h["ema50"].iloc[-2]
    e50_1h_prev = ind1h["ema50"].iloc[-5]
    adx1h = ind1h["adx"].iloc[-2]

    c15 = df15["close"].iloc[-2]
    c15_prev = df15["close"].iloc[-3]
    o15 = df15["open"].iloc[-2]
    h15 = df15["high"].iloc[-2]
    l15 = df15["low"].iloc[-2]
    e20_15 = ind15["ema20"].iloc[-2]
    e50_15 = ind15["ema50"].iloc[-2]
    e50_15_prev = ind15["ema50"].iloc[-5]
    adx15 = ind15["adx"].iloc[-2]
    rsi15 = ind15["rsi"].iloc[-2]
    atr15 = ind15["atr"].iloc[-2]
    pdi15 = ind15["plus_di"].iloc[-2]
    mdi15 = ind15["minus_di"].iloc[-2]

    if atr15 <= 0 or c15 <= 0:
        return None

    candle_range = h15 - l15
    if candle_range > 2.5 * atr15:
        return None

    swing_high = df15["high"].iloc[-18:-3].max()
    swing_low = df15["low"].iloc[-18:-3].min()

    direction = None
    if (
        c1h > e20_1h > e50_1h
        and e50_1h > e50_1h_prev
        and adx1h >= 20
        and c15 > e20_15 > e50_15
        and e50_15 > e50_15_prev
        and adx15 >= 25
        and pdi15 > mdi15
        and 42.0 <= rsi15 <= 68.0
        and c15 > o15
        and c15 > swing_high * 0.999
        and c15_prev > e20_15
    ):
        if btc_critical_down and symbol != "BTC-USDT":
            return None
        direction = "LONG"

    elif (
        c1h < e20_1h < e50_1h
        and e50_1h < e50_1h_prev
        and adx1h >= 20
        and c15 < e20_15 < e50_15
        and e50_15 < e50_15_prev
        and adx15 >= 25
        and mdi15 > pdi15
        and 32.0 <= rsi15 <= 58.0
        and c15 < o15
        and c15 < swing_low * 1.001
        and c15_prev < e20_15
    ):
        direction = "SHORT"

    if direction is None:
        return None

    fail_info = fail_tracker.get(symbol, {})
    if fail_info.get("count", 0) >= 2 and fail_info.get("direction") == direction:
        last_sl = fail_info.get("last_sl_price", 0.0)
        if last_sl > 0 and abs(c15 - last_sl) / c15 < 0.015:
            return None

    if direction == "LONG":
        sl_struct = min(swing_low, e20_15 - 0.8 * atr15)
        sl_dist = max(c15 - sl_struct, 1.2 * atr15)
        sl_dist = min(sl_dist, 2.2 * atr15)
        sl_price = c15 - sl_dist
        tp_dist = sl_dist * 1.85
        tp_price = c15 + tp_dist
    else:
        sl_struct = max(swing_high, e20_15 + 0.8 * atr15)
        sl_dist = max(sl_struct - c15, 1.2 * atr15)
        sl_dist = min(sl_dist, 2.2 * atr15)
        sl_price = c15 + sl_dist
        tp_dist = sl_dist * 1.85
        tp_price = c15 - tp_dist

    tp_pct = abs(tp_price - c15) / c15
    if tp_pct < MIN_NET_MOVE_PCT:
        return None

    di_spread = abs(pdi15 - mdi15)
    ema_gap_pct = abs(e20_15 - e50_15) / c15 * 100.0
    score = (adx15 * 0.65) + (adx1h * 0.35) + (di_spread * 0.25) + (ema_gap_pct * 2.0)

    return {
        "symbol": symbol,
        "direction": direction,
        "entry": c15,
        "sl": sl_price,
        "tp": tp_price,
        "atr": atr15,
        "adx": round(adx15, 1),
        "rsi": round(rsi15, 1),
        "score": round(score, 2)
    }


def set_isolated_and_leverage(symbol, leverage):
    api_request("POST", "/openApi/swap/v2/trade/marginType", {"symbol": symbol, "marginType": "ISOLATED"}, signed=True)
    api_request("POST", "/openApi/swap/v2/trade/leverage", {"symbol": symbol, "side": "LONG", "leverage": leverage}, signed=True)
    api_request("POST", "/openApi/swap/v2/trade/leverage", {"symbol": symbol, "side": "SHORT", "leverage": leverage}, signed=True)


def get_position_mode():
    res = api_request("GET", "/openApi/swap/v1/positionSide/dual", signed=True)
    if res.get("code") == 0 and "data" in res:
        dual = str(res["data"].get("dualSidePosition", "false")).lower()
        return dual == "true"
    return False


def place_atomic_sl_and_tp(symbol, direction, qty, sl_price, tp_price, price_prec, qty_prec, is_dual_mode):
    existing_orders = get_open_orders(symbol)
    old_sl_ids = [o["orderId"] for o in existing_orders if "STOP" in str(o.get("type", "")) and "TAKE_PROFIT" not in str(o.get("type", ""))]
    old_tp_ids = [o["orderId"] for o in existing_orders if "TAKE_PROFIT" in str(o.get("type", ""))]

    close_side = "SELL" if direction == "LONG" else "BUY"
    qty_str = f"{qty:.{qty_prec}f}"
    sl_str = f"{sl_price:.{price_prec}f}"
    tp_str = f"{tp_price:.{price_prec}f}" if tp_price else ""

    sl_ok = False
    for work_type in ["MARK_PRICE", "CONTRACT_PRICE"]:
        sl_params = {
            "symbol": symbol,
            "side": close_side,
            "type": "STOP_MARKET",
            "quantity": qty_str,
            "stopPrice": sl_str,
            "workingType": work_type
        }
        if is_dual_mode:
            sl_params["positionSide"] = direction
        else:
            sl_params["reduceOnly"] = "true"
        res_sl = api_request("POST", "/openApi/swap/v2/trade/order", sl_params, signed=True)
        if res_sl.get("code") == 0:
            sl_ok = True
            break

    if sl_ok:
        for oid in old_sl_ids:
            cancel_order(symbol, oid)

    for oid in old_tp_ids:
        cancel_order(symbol, oid)

    if tp_price is not None and tp_price > 0:
        tp_params = {
            "symbol": symbol,
            "side": close_side,
            "type": "TAKE_PROFIT_MARKET",
            "quantity": qty_str,
            "stopPrice": tp_str,
            "workingType": "CONTRACT_PRICE"
        }
        if is_dual_mode:
            tp_params["positionSide"] = direction
        else:
            tp_params["reduceOnly"] = "true"
        api_request("POST", "/openApi/swap/v2/trade/order", tp_params, signed=True)

    return sl_ok


def open_position(cand, available_usdt, contract, is_dual_mode):
    symbol = cand["symbol"]
    direction = cand["direction"]
    entry = cand["entry"]
    sl_price = cand["sl"]
    tp_price = cand["tp"]

    leverage = 5 if symbol in ("BTC-USDT", "ETH-USDT") else 4
    leverage = min(leverage, contract["maxLeverage"])
    set_isolated_and_leverage(symbol, leverage)

    margin_usdt = available_usdt * RISK_PER_TRADE
    notional = margin_usdt * leverage
    if notional < contract["tradeMinUSDT"]:
        return False, f"Modal tidak cukup untuk minimal order {contract['tradeMinUSDT']} USDT"

    qty_prec = contract["quantityPrecision"]
    price_prec = contract["pricePrecision"]
    raw_qty = notional / entry
    qty = round(raw_qty, qty_prec)
    if qty <= 0 or qty < contract["tradeMinQuantity"]:
        return False, "Lot di bawah batas minimal kontrak"

    order_side = "BUY" if direction == "LONG" else "SELL"
    params = {
        "symbol": symbol,
        "side": order_side,
        "type": "MARKET",
        "quantity": f"{qty:.{qty_prec}f}"
    }
    if is_dual_mode:
        params["positionSide"] = direction

    res = api_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)
    if res.get("code") != 0:
        return False, res.get("msg", "Gagal mengirim order pasar")

    time.sleep(1.0)
    place_atomic_sl_and_tp(symbol, direction, qty, sl_price, tp_price, price_prec, qty_prec, is_dual_mode)
    return True, f"Entry {direction} {qty} {symbol} @ ~{entry:.{price_prec}f}"


def close_position_market(pos, qty_prec, is_dual_mode):
    symbol = pos["symbol"]
    direction = pos["direction"]
    qty = pos["qty"]
    close_side = "SELL" if direction == "LONG" else "BUY"

    for o in get_open_orders(symbol):
        cancel_order(symbol, o["orderId"])

    params = {
        "symbol": symbol,
        "side": close_side,
        "type": "MARKET",
        "quantity": f"{qty:.{qty_prec}f}"
    }
    if is_dual_mode:
        params["positionSide"] = direction
    else:
        params["reduceOnly"] = "true"
    return api_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)


def manage_active_position(pos, state, contract, is_dual_mode):
    symbol = pos["symbol"]
    direction = pos["direction"]
    entry = pos["entryPrice"]
    mark = pos["markPrice"]
    qty = pos["qty"]
    price_prec = contract["pricePrecision"]
    qty_prec = contract["quantityPrecision"]

    managed = state["managed_positions"].get(symbol)
    if not managed:
        print(f"[MANUAL LOCK] {symbol} ({direction}) terdeteksi sebagai order manual pemilik. Bot tidak ikut campur.")
        return

    df15 = get_klines(symbol, "15m", limit=80)
    if df15 is None or len(df15) < 55:
        return

    ind = compute_indicators(df15)
    c15 = df15["close"].iloc[-2]
    o15 = df15["open"].iloc[-2]
    atr15 = ind["atr"].iloc[-2]
    adx15 = ind["adx"].iloc[-2]
    pdi15 = ind["plus_di"].iloc[-2]
    mdi15 = ind["minus_di"].iloc[-2]

    old_sl = float(managed.get("sl", 0.0))
    old_tp = managed.get("tp")
    mode = managed.get("mode", "TREND")

    if direction == "LONG" and adx15 >= 28 and mdi15 > pdi15 * 1.25 and c15 < o15 and (o15 - c15) > 1.3 * atr15:
        close_position_market(pos, qty_prec, is_dual_mode)
        print(f"[TUTUP PEMBALIKAN] {symbol} LONG ditutup karena tren berbalik turun kuat.")
        return
    if direction == "SHORT" and adx15 >= 28 and pdi15 > mdi15 * 1.25 and c15 > o15 and (c15 - o15) > 1.3 * atr15:
        close_position_market(pos, qty_prec, is_dual_mode)
        print(f"[TUTUP PEMBALIKAN] {symbol} SHORT ditutup karena tren berbalik naik kuat.")
        return

    new_sl = old_sl
    new_tp = old_tp

    if direction == "LONG":
        profit_dist = mark - entry
        if profit_dist > 1.2 * atr15:
            trail_sl = max(entry * 1.0015, mark - 1.1 * atr15)
            if trail_sl > new_sl:
                new_sl = trail_sl
        if adx15 >= 30 and pdi15 > mdi15 and profit_dist > 0.8 * atr15:
            mode = "SHOOT_TRAILING"
            new_tp = None
    else:
        profit_dist = entry - mark
        if profit_dist > 1.2 * atr15:
            trail_sl = min(entry * 0.9985, mark + 1.1 * atr15)
            if new_sl == 0.0 or trail_sl < new_sl:
                new_sl = trail_sl
        if adx15 >= 30 and mdi15 > pdi15 and profit_dist > 0.8 * atr15:
            mode = "SHOOT_TRAILING"
            new_tp = None

    sl_changed = abs(new_sl - old_sl) > (10 ** -price_prec)
    tp_changed = (old_tp is not None and new_tp is None)

    if sl_changed or tp_changed:
        place_atomic_sl_and_tp(symbol, direction, qty, new_sl, new_tp, price_prec, qty_prec, is_dual_mode)
        managed["sl"] = new_sl
        managed["tp"] = new_tp
        managed["mode"] = mode
        state["managed_positions"][symbol] = managed
        tp_label = f"{new_tp:.{price_prec}f}" if new_tp else "TRAILING_BEBAS"
        print(f"[UPDATE 5M] {symbol} ({direction}) | Mode={mode} | SL={new_sl:.{price_prec}f} | TP={tp_label}")
    else:
        print(f"[KAWAL POSISI] {symbol} ({direction}) | Entry={entry:.{price_prec}f} | Mark={mark:.{price_prec}f} | SL={new_sl:.{price_prec}f}")


def sync_closed_positions(open_positions, state, current_equity):
    open_syms = {p["symbol"] for p in open_positions}
    to_remove = []
    for sym, info in state["managed_positions"].items():
        if sym not in open_syms:
            est_pnl = current_equity - float(info.get("equity_before", current_equity))
            is_win = est_pnl >= 0
            state["closed_trades"].append({
                "time": now_wib(),
                "symbol": sym,
                "direction": info.get("direction", "-"),
                "pnl": round(est_pnl, 4),
                "result": "WIN" if is_win else "LOSS"
            })
            if not is_win:
                ft = state["fail_tracker"].get(sym, {"count": 0, "direction": info.get("direction"), "last_sl_price": 0.0})
                if ft.get("direction") == info.get("direction"):
                    ft["count"] = ft.get("count", 0) + 1
                else:
                    ft = {"count": 1, "direction": info.get("direction"), "last_sl_price": 0.0}
                ft["last_sl_price"] = float(info.get("sl", 0.0))
                state["fail_tracker"][sym] = ft
            else:
                state["fail_tracker"].pop(sym, None)
            to_remove.append(sym)
    for sym in to_remove:
        state["managed_positions"].pop(sym, None)


def write_report(state, available, equity, open_positions):
    if state["initial_equity"] is None and equity > 0:
        state["initial_equity"] = equity
    init_eq = float(state["initial_equity"] or equity)
    net_pnl = equity - init_eq
    net_pct = (net_pnl / init_eq * 100.0) if init_eq > 0 else 0.0

    trades = state["closed_trades"]
    wins = sum(1 for t in trades if t.get("result") == "WIN")
    losses = sum(1 for t in trades if t.get("result") == "LOSS")
    total = len(trades)
    win_rate = (wins / total * 100.0) if total > 0 else 0.0

    lines = [
        "==================================================",
        "   LAPORAN BOT PEMINDAI TREN TEKNIKAL (1 SLOT)    ",
        "==================================================",
        f"UPDATE TERAKHIR       : {now_wib()}",
        f"Modal Awal Tercatat   : {init_eq:.4f} USDT",
        f"Ekuitas Saat Ini      : {equity:.4f} USDT",
        f"Saldo Tersedia        : {available:.4f} USDT",
        f"Pertumbuhan Bersih    : {net_pnl:+.4f} USDT ({net_pct:+.2f}%)",
        f"Slot Posisi Aktif     : {len(open_positions)}/{MAX_SLOTS}",
        f"Total Transaksi Tutup : {total} (Menang: {wins} | Kalah: {losses})",
        f"Win Rate              : {win_rate:.1f}%",
        "--------------------------------------------------",
        "RIWAYAT 10 TRANSAKSI TERAKHIR:"
    ]
    if not trades:
        lines.append("- Belum ada transaksi tertutup sejak pencatatan dimulai.")
    else:
        for t in trades[-10:]:
            lines.append(f"- [{t['time']}] {t['symbol']} ({t['direction']}) | {t['result']} | Est PnL: {t['pnl']:+.4f} USDT")
    lines.append("==================================================")

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    if not API_KEY or not SECRET_KEY:
        print("[ERROR] API Key / Secret Key BingX belum diatur di GitHub Secrets.")
        return

    state = load_state()
    available, equity = get_account_balance()
    open_positions = get_open_positions()
    is_dual_mode = get_position_mode()

    print(f"=== BOT PEMINDAI TREN TEKNIKAL 1 SLOT ({now_wib()}) ===")
    print(f"Saldo Tersedia: {available:.4f} USDT | Ekuitas: {equity:.4f} USDT | Slot Terisi: {len(open_positions)}/{MAX_SLOTS}")

    sync_closed_positions(open_positions, state, equity)
    contracts = get_contract_info()

    if len(open_positions) >= MAX_SLOTS:
        print("[SLOT TERISI] Pemindaian pasar dilewati. Fokus mengawal 1 posisi aktif hingga selesai.")
        for pos in open_positions:
            sym = pos["symbol"]
            if sym in contracts:
                manage_active_position(pos, state, contracts[sym], is_dual_mode)
    else:
        candidates_raw = get_top_liquid_symbols(contracts)
        print(f"[SLOT KOSONG] Memindai {len(candidates_raw)} koin likuid (Vol >= {MIN_24H_VOLUME_USDT:,.0f} USDT) untuk mencari 1 tren teknikal terkuat...")
        btc_critical = check_btc_critical_down()
        scored = []
        for sym, vol24, _ in candidates_raw:
            res = evaluate_technical_trend(sym, btc_critical, state["fail_tracker"])
            if res is not None:
                scored.append(res)

        if not scored:
            print("[HOLD] Belum ada koin dengan tren teknikal kuat yang lolos seluruh filter keamanan.")
        else:
            scored.sort(key=lambda x: x["score"], reverse=True)
            best = scored[0]
            print(f"[JUARA #1] {best['symbol']} ({best['direction']}) | Skor={best['score']} | ADX={best['adx']} | RSI={best['rsi']}")
            ok, msg = open_position(best, available, contracts[best["symbol"]], is_dual_mode)
            if ok:
                state["managed_positions"][best["symbol"]] = {
                    "direction": best["direction"],
                    "entry": best["entry"],
                    "sl": best["sl"],
                    "tp": best["tp"],
                    "mode": "TREND",
                    "equity_before": equity,
                    "opened_at": now_wib()
                }
                print(f"[SUKSES ENTRY] {msg}")
                send_telegram(f"BOT PEMINDAI ENTRY\n{msg}\nSkor Tren: {best['score']} | ADX: {best['adx']}")
            else:
                print(f"[GAGAL ENTRY] {best['symbol']}: {msg}")

    write_report(state, available, equity, open_positions)
    save_state(state)


if __name__ == "__main__":
    main()
