import os
import time
import hmac
import hashlib
import json
import math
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
    "1000PEPE-USDT": 4
}
MARGIN_MODE = "ISOLATED"
RISK_PER_TRADE = 0.25
MAX_OPEN_POSITIONS = 2
ROUND_TRIP_FEE_PCT = 0.0010
MIN_NET_PROFIT_PCT = 0.0025

STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"
WIB = timezone(timedelta(hours=7))


def now_wib():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def send_telegram(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass


def sign_params(params):
    query = urllib.parse.urlencode(sorted(params.items()))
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
                req_params["recvWindow"] = 10000
                query_str = sign_params(req_params)
            else:
                query_str = urllib.parse.urlencode(sorted(req_params.items()))
            url = f"{BASE_URL}{path}?{query_str}" if query_str else f"{BASE_URL}{path}"
            if method == "GET":
                resp = requests.get(url, headers=headers, timeout=12)
            elif method == "POST":
                resp = requests.post(url, headers=headers, timeout=12)
            elif method == "DELETE":
                resp = requests.delete(url, headers=headers, timeout=12)
            else:
                return {"code": -1, "msg": "Unsupported method"}
            data = resp.json()
            if data.get("code") == 0:
                return data
            if data.get("code") in [100410, 100419, 100421, 500, 502, 503]:
                time.sleep(0.6 * (attempt + 1))
                continue
            return data
        except Exception as e:
            if attempt == retries - 1:
                return {"code": -1, "msg": str(e)}
            time.sleep(0.6 * (attempt + 1))
    return {"code": -1, "msg": "Max retries reached"}


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                data.setdefault("active_positions", {})
                data.setdefault("stats", {
                    "initial_equity": 0.0,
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
        "active_positions": {},
        "stats": {
            "initial_equity": 0.0,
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


def get_account_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res.get("code") == 0:
        bal = res.get("data", {}).get("balance", {})
        avail = float(bal.get("availableMargin", 0.0))
        equity = float(bal.get("equity", avail))
        return avail, equity
    return 0.0, 0.0


def get_contract_specs():
    specs = {}
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts", signed=False)
    if res.get("code") == 0:
        for item in res.get("data", []):
            sym = item.get("symbol")
            if sym in SYMBOLS:
                specs[sym] = {
                    "pricePrecision": int(item.get("pricePrecision", 4)),
                    "quantityPrecision": int(item.get("quantityPrecision", 0)),
                    "tradeMinQuantity": float(item.get("tradeMinQuantity", 1)),
                    "size": float(item.get("size", 1))
                }
    return specs


def round_price(price, precision):
    return round(float(price), precision)


def round_qty(qty, precision):
    factor = 10 ** precision
    return math.floor(float(qty) * factor) / factor


def setup_symbol_margin_leverage(symbol):
    lev = LEVERAGE_MAP.get(symbol, 4)
    bingx_request("POST", "/openApi/swap/v2/trade/marginType", {
        "symbol": symbol,
        "marginType": MARGIN_MODE
    }, signed=True, retries=2)
    time.sleep(0.2)
    for side in ["LONG", "SHORT"]:
        bingx_request("POST", "/openApi/swap/v2/trade/leverage", {
            "symbol": symbol,
            "side": side,
            "leverage": lev
        }, signed=True, retries=2)
        time.sleep(0.15)


def get_klines(symbol, interval, limit=120):
    endpoints = [
        "/openApi/swap/v3/quote/klines",
        "/openApi/swap/v2/quote/klines"
    ]
    for attempt in range(4):
        ep = endpoints[attempt % len(endpoints)]
        res = bingx_request("GET", ep, {
            "symbol": symbol,
            "interval": interval,
            "limit": limit
        }, signed=False, retries=2)
        if res.get("code") == 0 and isinstance(res.get("data"), list) and len(res["data"]) >= 30:
            raw = res["data"]
            candles = []
            for c in raw:
                if isinstance(c, dict):
                    candles.append({
                        "time": int(c.get("time", 0)),
                        "open": float(c.get("open", 0)),
                        "high": float(c.get("high", 0)),
                        "low": float(c.get("low", 0)),
                        "close": float(c.get("close", 0)),
                        "volume": float(c.get("volume", 0))
                    })
                elif isinstance(c, list) and len(c) >= 6:
                    candles.append({
                        "time": int(c[0]),
                        "open": float(c[1]),
                        "high": float(c[2]),
                        "low": float(c[3]),
                        "close": float(c[4]),
                        "volume": float(c[5])
                    })
            candles.sort(key=lambda x: x["time"])
            if len(candles) >= 30:
                return candles
        time.sleep(0.5 * (attempt + 1))
    return []


def calc_ema(values, period):
    if len(values) < period:
        return values[-1] if values else 0.0
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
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
    if len(candles) < period * 2:
        return 20.0
    plus_dm = []
    minus_dm = []
    trs = []
    for i in range(1, len(candles)):
        up_move = candles[i]["high"] - candles[i - 1]["high"]
        down_move = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0.0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0.0)
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))

    def smooth(arr, p):
        s = sum(arr[:p])
        res = [s]
        for x in arr[p:]:
            s = s - (s / p) + x
            res.append(s)
        return res

    s_tr = smooth(trs, period)
    s_plus = smooth(plus_dm, period)
    s_minus = smooth(minus_dm, period)
    dx_list = []
    for i in range(len(s_tr)):
        if s_tr[i] == 0:
            continue
        p_di = 100.0 * (s_plus[i] / s_tr[i])
        m_di = 100.0 * (s_minus[i] / s_tr[i])
        denom = p_di + m_di
        dx = 100.0 * abs(p_di - m_di) / denom if denom > 0 else 0.0
        dx_list.append(dx)
    if len(dx_list) < period:
        return sum(dx_list) / len(dx_list) if dx_list else 20.0
    adx = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return adx


def map_ladder_levels(c15m, c1h):
    recent_10 = c15m[-16:]
    low_10 = min(x["low"] for x in recent_10)
    high_10 = max(x["high"] for x in recent_10)

    recent_24h = c15m[-96:]
    low_15 = min(x["low"] for x in recent_24h)
    high_15 = max(x["high"] for x in recent_24h)

    recent_1h = c1h[-72:]
    low_20 = min(x["low"] for x in recent_1h)
    high_20 = max(x["high"] for x in recent_1h)

    return {
        "low_10": low_10,
        "high_10": high_10,
        "low_15": low_15,
        "high_15": high_15,
        "low_20": low_20,
        "high_20": high_20
    }


def classify_market_regime(c15m, c5m, ladder):
    closes_15 = [x["close"] for x in c15m]
    vols_15 = [x["volume"] for x in c15m]
    adx = calc_adx(c15m, 14)
    atr = calc_atr(c15m, 14)
    rsi = calc_rsi(closes_15, 14)
    ema20 = calc_ema(closes_15, 20)
    last_c = c15m[-2]
    curr_c = c15m[-1]
    price = curr_c["close"]

    avg_vol = sum(vols_15[-21:-1]) / 20.0 if len(vols_15) >= 21 else 1.0
    vol_ratio = last_c["volume"] / avg_vol if avg_vol > 0 else 1.0
    last_range = last_c["high"] - last_c["low"]
    box_width_pct = (ladder["high_15"] - ladder["low_15"]) / price if price > 0 else 0.0

    if atr > 0 and last_range > 2.5 * atr:
        regime = "GEJOLAK_LIAR"
    elif box_width_pct < 0.0055:
        regime = "DATAR_SEMPIT"
    elif adx < 20.0:
        regime = "DATAR_LEBAR"
    elif adx >= 25.0 and vol_ratio >= 1.15:
        regime = "TREN_KUAT"
    else:
        regime = "TREN_MERAYAP"

    return {
        "regime": regime,
        "adx": round(adx, 1),
        "atr": atr,
        "rsi": round(rsi, 1),
        "ema20": ema20,
        "vol_ratio": round(vol_ratio, 2),
        "box_width_pct": round(box_width_pct * 100, 2),
        "price": price
    }


def get_open_positions_bingx():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    positions = {}
    if res.get("code") == 0:
        for p in res.get("data", []):
            amt = float(p.get("positionAmt", 0))
            if amt != 0:
                sym = p.get("symbol")
                side = p.get("positionSide", "LONG" if amt > 0 else "SHORT")
                positions[sym] = {
                    "symbol": sym,
                    "side": side,
                    "qty": abs(amt),
                    "entryPrice": float(p.get("avgPrice", 0)),
                    "unrealizedProfit": float(p.get("unrealizedProfit", 0))
                }
    return positions


def get_open_orders_bingx(symbol):
    res = bingx_request("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": symbol}, signed=True)
    if res.get("code") == 0:
        return res.get("data", {}).get("orders", [])
    return []


def cancel_specific_order(symbol, order_id):
    return bingx_request("DELETE", "/openApi/swap/v2/trade/order", {
        "symbol": symbol,
        "orderId": order_id
    }, signed=True, retries=2)


def place_single_trigger_order(symbol, position_side, order_type, qty, trigger_price, price_prec, qty_prec):
    close_side = "SELL" if position_side == "LONG" else "BUY"
    trig = round_price(trigger_price, price_prec)
    q = round_qty(qty, qty_prec)
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": order_type,
        "quantity": q,
        "stopPrice": trig,
        "workingType": "MARK_PRICE"
    }
    res = bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True, retries=3)
    if res.get("code") != 0:
        params["workingType"] = "CONTRACT_PRICE"
        res = bingx_request("POST", "/openApi/swap/v2/trade/order", params, signed=True, retries=2)
    return res


def ensure_safe_sl_and_tp(symbol, side, qty, curr_price, entry_price, desired_sl, desired_tp, spec):
    price_prec = spec["pricePrecision"]
    qty_prec = spec["quantityPrecision"]
    existing_orders = get_open_orders_bingx(symbol)

    old_sl_orders = []
    old_tp_orders = []
    for o in existing_orders:
        otype = o.get("type", "")
        if "STOP" in otype and "TAKE_PROFIT" not in otype:
            old_sl_orders.append(o)
        elif "TAKE_PROFIT" in otype:
            old_tp_orders.append(o)

    if side == "LONG":
        safe_max_sl = curr_price * 0.9965
        if desired_sl is None or desired_sl >= safe_max_sl:
            desired_sl = min(entry_price * 0.985, curr_price * 0.985)
    else:
        safe_min_sl = curr_price * 1.0035
        if desired_sl is None or desired_sl <= safe_min_sl:
            desired_sl = max(entry_price * 1.015, curr_price * 1.015)

    desired_sl = round_price(desired_sl, price_prec)

    need_new_sl = True
    if len(old_sl_orders) == 1:
        cur_sl_price = float(old_sl_orders[0].get("stopPrice", 0))
        if cur_sl_price > 0 and abs(cur_sl_price - desired_sl) / cur_sl_price < 0.0005:
            need_new_sl = False

    final_sl = desired_sl
    if need_new_sl:
        res_sl = place_single_trigger_order(symbol, side, "STOP_MARKET", qty, desired_sl, price_prec, qty_prec)
        if res_sl.get("code") == 0:
            for o in old_sl_orders:
                cancel_specific_order(symbol, o.get("orderId"))
        else:
            fallback_sl = round_price(curr_price * (0.982 if side == "LONG" else 1.018), price_prec)
            res_fb = place_single_trigger_order(symbol, side, "STOP_MARKET", qty, fallback_sl, price_prec, qty_prec)
            if res_fb.get("code") == 0:
                final_sl = fallback_sl
                for o in old_sl_orders:
                    cancel_specific_order(symbol, o.get("orderId"))
            else:
                if old_sl_orders:
                    final_sl = float(old_sl_orders[0].get("stopPrice", desired_sl))
                print(f"  [PERINGATAN SL] {symbol}: Gagal pasang SL baru ({res_sl.get('msg')}), SL lama dipertahankan.")

    final_tp = None
    if desired_tp is not None:
        if side == "LONG":
            desired_tp = max(desired_tp, curr_price * 1.0035)
        else:
            desired_tp = min(desired_tp, curr_price * 0.9965)
        desired_tp = round_price(desired_tp, price_prec)
        final_tp = desired_tp

        need_new_tp = True
        if len(old_tp_orders) == 1:
            cur_tp_price = float(old_tp_orders[0].get("stopPrice", 0))
            if cur_tp_price > 0 and abs(cur_tp_price - desired_tp) / cur_tp_price < 0.0005:
                need_new_tp = False

        if need_new_tp:
            res_tp = place_single_trigger_order(symbol, side, "TAKE_PROFIT_MARKET", qty, desired_tp, price_prec, qty_prec)
            if res_tp.get("code") == 0:
                for o in old_tp_orders:
                    cancel_specific_order(symbol, o.get("orderId"))
            else:
                if old_tp_orders:
                    final_tp = float(old_tp_orders[0].get("stopPrice", desired_tp))
    else:
        for o in old_tp_orders:
            cancel_specific_order(symbol, o.get("orderId"))

    return final_sl, final_tp


def close_position_market(symbol, side, qty, qty_prec):
    for o in get_open_orders_bingx(symbol):
        cancel_specific_order(symbol, o.get("orderId"))
    close_side = "SELL" if side == "LONG" else "BUY"
    res = bingx_request("POST", "/openApi/swap/v2/trade/order", {
        "symbol": symbol,
        "side": close_side,
        "positionSide": side,
        "type": "MARKET",
        "quantity": round_qty(qty, qty_prec)
    }, signed=True, retries=3)
    return res.get("code") == 0


def sync_closed_positions(state, open_positions):
    active = state.get("active_positions", {})
    closed_symbols = [sym for sym in list(active.keys()) if sym not in open_positions]
    if not closed_symbols:
        return

    res = bingx_request("GET", "/openApi/swap/v2/user/income", {"limit": 50}, signed=True)
    incomes = res.get("data", []) if res.get("code") == 0 else []

    for sym in closed_symbols:
        pos_info = active.pop(sym)
        open_ts = int(pos_info.get("open_timestamp", 0))
        realized_pnl = 0.0
        fee_paid = 0.0
        found = False

        for inc in incomes:
            if inc.get("symbol") == sym and int(inc.get("time", 0)) >= (open_ts - 60000):
                itype = inc.get("incomeType", "")
                val = float(inc.get("income", 0.0))
                if itype == "REALIZED_PNL":
                    realized_pnl += val
                    found = True
                elif itype == "TRADING_FEE":
                    fee_paid += abs(val)
                    found = True

        net_pnl = realized_pnl - fee_paid
        stats = state["stats"]
        if found:
            if net_pnl >= 0:
                stats["wins"] += 1
                stats["gross_profit"] += realized_pnl
            else:
                stats["losses"] += 1
                stats["gross_loss"] += abs(realized_pnl)
            stats["total_fees"] += fee_paid
            tag = "MENANG" if net_pnl >= 0 else "KALAH"
            line = f"[{now_wib()}] TUTUP {pos_info.get('side')} {sym} | {tag} | Net PnL: {net_pnl:+.4f} USDT (Fee: {fee_paid:.4f})"
        else:
            line = f"[{now_wib()}] TUTUP {pos_info.get('side')} {sym} | Selesai di Server BingX"

        stats["history"].append(line)
        stats["history"] = stats["history"][-30:]
        print(f"  {line}")
        send_telegram(line)


def update_weekly_report(state, avail, equity):
    stats = state["stats"]
    if stats["initial_equity"] <= 0 and equity > 0:
        stats["initial_equity"] = equity
    if equity > stats["peak_equity"]:
        stats["peak_equity"] = equity
    if stats["peak_equity"] > 0:
        dd = ((stats["peak_equity"] - equity) / stats["peak_equity"]) * 100.0
        if dd > stats["max_drawdown_pct"]:
            stats["max_drawdown_pct"] = dd

    total_trades = stats["wins"] + stats["losses"]
    win_rate = (stats["wins"] / total_trades * 100.0) if total_trades > 0 else 0.0
    if stats["gross_loss"] > 0:
        pf = stats["gross_profit"] / stats["gross_loss"]
    elif stats["gross_profit"] > 0:
        pf = 99.99
    else:
        pf = 0.0
    net_pnl = stats["gross_profit"] - stats["gross_loss"] - stats["total_fees"]

    lines = [
        "==========================================================",
        "LAPORAN AUDIT BOT TRADING BINGX (6 WAJAH PASAR DINAMIS)",
        f"UPDATE TERAKHIR   : {now_wib()}",
        "==========================================================",
        f"Modal Awal Uji Coba : {stats['initial_equity']:.4f} USDT",
        f"Ekuitas Saat Ini    : {equity:.4f} USDT",
        f"Saldo Tersedia      : {avail:.4f} USDT",
        "----------------------------------------------------------",
        f"Total Transaksi Tutup : {total_trades} (Menang: {stats['wins']} | Kalah: {stats['losses']})",
        f"Win Rate              : {win_rate:.2f}%",
        f"Profit Factor         : {pf:.2f}",
        f"Total Profit Kotor    : +{stats['gross_profit']:.4f} USDT",
        f"Total Rugi Kotor      : -{stats['gross_loss']:.4f} USDT",
        f"Total Biaya Fee       : -{stats['total_fees']:.4f} USDT",
        f"Net PnL Tercatat      : {net_pnl:+.4f} USDT",
        f"Max Drawdown          : {stats['max_drawdown_pct']:.2f}%",
        "==========================================================",
        "RIWAYAT TRANSAKSI TERAKHIR:"
    ]
    if stats["history"]:
        for h in reversed(stats["history"][-15:]):
            lines.append(f"- {h}")
    else:
        lines.append("- Belum ada riwayat transaksi tertutup.")

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def evaluate_entry_signal(symbol, c15m, c5m, ladder, info, spec):
    regime = info["regime"]
    price = info["price"]
    atr = info["atr"]
    rsi = info["rsi"]
    ema20 = info["ema20"]
    price_prec = spec["pricePrecision"]

    if regime in ["GEJOLAK_LIAR", "DATAR_SEMPIT"]:
        return None, f"Tahan masuk ({regime}, lebar kotak={info['box_width_pct']}%)"

    prev_c = c15m[-2]
    prev2_c = c15m[-3]
    c_range = prev_c["high"] - prev_c["low"]
    c_body = abs(prev_c["close"] - prev_c["open"])
    body_ratio = (c_body / c_range) if c_range > 0 else 0.0

    if atr > 0 and c_range > 1.8 * atr:
        return None, "Anti-pucuk: 1 candle terakhir sudah melesat terlalu panjang"

    side = None
    sl = None
    tp = None
    target_20 = None

    if regime == "DATAR_LEBAR":
        near_floor = price <= ladder["low_10"] + (0.25 * (ladder["high_10"] - ladder["low_10"]))
        near_ceil = price >= ladder["high_10"] - (0.25 * (ladder["high_10"] - ladder["low_10"]))
        if near_floor and rsi < 38 and prev_c["close"] > prev_c["open"]:
            side = "LONG"
            sl = ladder["low_15"] - (0.35 * atr)
            raw_dist = ladder["high_15"] - price
            tp = price + (0.90 * raw_dist)
        elif near_ceil and rsi > 62 and prev_c["close"] < prev_c["open"]:
            side = "SHORT"
            sl = ladder["high_15"] + (0.35 * atr)
            raw_dist = price - ladder["low_15"]
            tp = price - (0.90 * raw_dist)
    else:
        bull_push = (prev_c["close"] > prev_c["open"] and body_ratio >= 0.30 and
                     prev_c["close"] > prev2_c["high"] and price > ema20)
        bear_push = (prev_c["close"] < prev_c["open"] and body_ratio >= 0.30 and
                     prev_c["close"] < prev2_c["low"] and price < ema20)

        if bull_push and rsi <= 72:
            side = "LONG"
            sl = min(ladder["low_10"], prev_c["low"]) - (0.25 * atr)
            raw_dist = ladder["high_15"] - price
            if regime == "TREN_KUAT":
                tp = None
                target_20 = ladder["high_20"]
            else:
                tp = price + (0.90 * raw_dist)
        elif bear_push and rsi >= 28:
            side = "SHORT"
            sl = max(ladder["high_10"], prev_c["high"]) + (0.25 * atr)
            raw_dist = price - ladder["low_15"]
            if regime == "TREN_KUAT":
                tp = None
                target_20 = ladder["low_20"]
            else:
                tp = price - (0.90 * raw_dist)

    if not side:
        return None, f"Belum ada pemicu dorongan/pantulan (RSI={rsi}, body={body_ratio:.2f})"

    if side == "LONG":
        risk_pct = (price - sl) / price
        target_ref = tp if tp is not None else ladder["high_15"]
        reward_pct = (target_ref - price) / price
    else:
        risk_pct = (sl - price) / price
        target_ref = tp if tp is not None else ladder["low_15"]
        reward_pct = (price - target_ref) / price

    min_required_reward = ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT
    if risk_pct <= 0.0015 or reward_pct < min_required_reward or reward_pct < risk_pct:
        return None, f"Ditolak Kalkulator Fee/RR (Reward={reward_pct*100:.2f}%, Risk={risk_pct*100:.2f}%)"

    return {
        "side": side,
        "sl": round_price(sl, price_prec),
        "tp": round_price(tp, price_prec) if tp is not None else None,
        "target_15": round_price(ladder["high_15"] if side == "LONG" else ladder["low_15"], price_prec),
        "target_20": round_price(target_20, price_prec) if target_20 is not None else None,
        "regime": regime,
        "reward_pct": round(reward_pct * 100, 2),
        "risk_pct": round(risk_pct * 100, 2)
    }, "Sinyal lolos semua filter"


def manage_active_position(symbol, pos, state_pos, c15m, c5m, ladder, info, spec):
    side = pos["side"]
    qty = pos["qty"]
    entry = pos["entryPrice"] if pos["entryPrice"] > 0 else state_pos.get("entry", info["price"])
    price = info["price"]
    atr = info["atr"]
    regime = info["regime"]
    price_prec = spec["pricePrecision"]
    qty_prec = spec["quantityPrecision"]

    cur_regime = state_pos.get("regime", regime)
    cur_sl = state_pos.get("sl")
    cur_tp = state_pos.get("tp")
    target_15 = state_pos.get("target_15", ladder["high_15"] if side == "LONG" else ladder["low_15"])

    last_15 = c15m[-2]
    last_range = last_15["high"] - last_15["low"]
    last_body = abs(last_15["close"] - last_15["open"])
    strong_rev_bear = (last_15["close"] < last_15["open"] and last_range > 0 and (last_body / last_range) >= 0.65 and info["vol_ratio"] >= 1.3)
    strong_rev_bull = (last_15["close"] > last_15["open"] and last_range > 0 and (last_body / last_range) >= 0.65 and info["vol_ratio"] >= 1.3)

    if regime == "TREN_KUAT":
        if side == "LONG" and strong_rev_bear and price < info["ema20"]:
            if close_position_market(symbol, side, qty, qty_prec):
                print(f"  [TUTUP ARAH BERBALIK] {symbol}: Pasar berubah TREN_KUAT turun.")
                return None
        elif side == "SHORT" and strong_rev_bull and price > info["ema20"]:
            if close_position_market(symbol, side, qty, qty_prec):
                print(f"  [TUTUP ARAH BERBALIK] {symbol}: Pasar berubah TREN_KUAT naik.")
                return None

    total_dist = abs(target_15 - entry)
    traveled = (price - entry) if side == "LONG" else (entry - price)
    progress = (traveled / total_dist) if total_dist > 0 else 0.0

    if progress >= 0.60:
        if (side == "LONG" and strong_rev_bear) or (side == "SHORT" and strong_rev_bull):
            if close_position_market(symbol, side, qty, qty_prec):
                print(f"  [PENGAMAN 60%] {symbol}: Tenaga berbalik deras di {progress*100:.0f}% jalan, tutup amankan hasil.")
                return None

    new_sl = cur_sl
    new_tp = cur_tp

    if cur_regime in ["TREN_MERAYAP", "DATAR_LEBAR"] and regime == "TREN_KUAT":
        if (side == "LONG" and price > entry * 1.003) or (side == "SHORT" and price < entry * 0.997):
            cur_regime = "TREN_KUAT"
            new_tp = None
            be_sl = entry * (1.0015 if side == "LONG" else 0.9985)
            if cur_sl is None or (side == "LONG" and be_sl > cur_sl) or (side == "SHORT" and be_sl < cur_sl):
                new_sl = be_sl
            print(f"  [UPGRADE SHOOT] {symbol}: Status naik ke TREN_KUAT, TP pendek dicabut & SL dikunci BE+.")

    if cur_regime == "TREN_KUAT":
        new_tp = None
        if progress >= 1.0:
            if (side == "LONG" and last_15["close"] < last_15["open"]) or (side == "SHORT" and last_15["close"] > last_15["open"]):
                if close_position_market(symbol, side, qty, qty_prec):
                    print(f"  [PANEN TREN KUAT] {symbol}: Melewati Angka 15 dan tenaga mulai melandai, tutup profit penuh.")
                    return None
            trail_sl = (price - 0.7 * atr) if side == "LONG" else (price + 0.7 * atr)
            if new_sl is None or (side == "LONG" and trail_sl > new_sl) or (side == "SHORT" and trail_sl < new_sl):
                new_sl = trail_sl
        elif progress >= 0.60:
            be_sl = entry * (1.0015 if side == "LONG" else 0.9985)
            if new_sl is None or (side == "LONG" and be_sl > new_sl) or (side == "SHORT" and be_sl < new_sl):
                new_sl = be_sl
    else:
        if side == "LONG":
            struct_sl = ladder["low_10"] - (0.25 * atr)
            if new_sl is None or (struct_sl > new_sl and struct_sl < price * 0.996):
                new_sl = struct_sl
            if progress >= 0.60:
                be_sl = entry * 1.0015
                if be_sl > new_sl and be_sl < price * 0.996:
                    new_sl = be_sl
            struct_tp = entry + 0.90 * max(0.0, ladder["high_15"] - entry)
            if struct_tp > entry * (1.0 + ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT) and struct_tp > price * 1.003:
                new_tp = struct_tp
        else:
            struct_sl = ladder["high_10"] + (0.25 * atr)
            if new_sl is None or (struct_sl < new_sl and struct_sl > price * 1.004):
                new_sl = struct_sl
            if progress >= 0.60:
                be_sl = entry * 0.9985
                if be_sl < new_sl and be_sl > price * 1.004:
                    new_sl = be_sl
            struct_tp = entry - 0.90 * max(0.0, entry - ladder["low_15"])
            if struct_tp < entry * (1.0 - ROUND_TRIP_FEE_PCT - MIN_NET_PROFIT_PCT) and struct_tp < price * 0.997:
                new_tp = struct_tp

    final_sl, final_tp = ensure_safe_sl_and_tp(symbol, side, qty, price, entry, new_sl, new_tp, spec)
    state_pos["regime"] = cur_regime
    state_pos["sl"] = final_sl
    state_pos["tp"] = final_tp
    state_pos["entry"] = entry
    return state_pos


def run():
    print(f"=== BOT BINGX 6 WAJAH PASAR (SAFE-SL & DINAMIS 5M) | {now_wib()} ===")
    if not API_KEY or not SECRET_KEY:
        print("API Key BingX belum disetel.")
        return

    state = load_state()
    avail, equity = get_account_balance()
    print(f"Saldo Tersedia: {avail:.4f} USDT | Ekuitas: {equity:.4f} USDT")

    specs = get_contract_specs()
    open_positions = get_open_positions_bingx()
    sync_closed_positions(state, open_positions)

    for sym in SYMBOLS:
        spec = specs.get(sym)
        if not spec:
            print(f"{sym}: Spesifikasi kontrak tidak ditemukan.")
            continue

        c15m = get_klines(sym, "15m", 120)
        time.sleep(0.25)
        c5m = get_klines(sym, "5m", 60)
        time.sleep(0.25)
        c1h = get_klines(sym, "1h", 80)
        time.sleep(0.25)

        if len(c15m) < 30 or len(c5m) < 30 or len(c1h) < 30:
            print(f"{sym}: Data candle belum lengkap setelah retry, dilewati.")
            continue

        ladder = map_ladder_levels(c15m, c1h)
        info = classify_market_regime(c15m, c5m, ladder)

        if sym in open_positions:
            pos = open_positions[sym]
            st_pos = state["active_positions"].get(sym, {
                "side": pos["side"],
                "entry": pos["entryPrice"],
                "regime": info["regime"],
                "open_timestamp": int(time.time() * 1000)
            })
            updated = manage_active_position(sym, pos, st_pos, c15m, c5m, ladder, info, spec)
            if updated is not None:
                state["active_positions"][sym] = updated
                print(f"{sym}: Posisi {pos['side']} aktif | PnL={pos['unrealizedProfit']:+.4f} | SL={updated.get('sl')} | TP={updated.get('tp')} | Mode={updated.get('regime')}")
            else:
                state["active_positions"].pop(sym, None)
            continue

        if len(open_positions) >= MAX_OPEN_POSITIONS:
            print(f"{sym}: Batas maksimal posisi terbuka tercapai.")
            continue

        signal, reason = evaluate_entry_signal(sym, c15m, c5m, ladder, info, spec)
        if not signal:
            print(f"{sym}: Regime={info['regime']} (ADX={info['adx']}, RSI={info['rsi']}) -> {reason}")
            continue

        setup_symbol_margin_leverage(sym)
        lev = LEVERAGE_MAP.get(sym, 4)
        margin_usdt = equity * RISK_PER_TRADE
        if avail < margin_usdt * 0.95:
            print(f"{sym}: Saldo tersedia tidak mencukupi ({avail:.2f} USDT).")
            continue

        notional = margin_usdt * lev
        raw_qty = notional / info["price"]
        qty = round_qty(raw_qty, spec["quantityPrecision"])
        if qty < spec["tradeMinQuantity"]:
            print(f"{sym}: Ukuran qty ({qty}) di bawah minimum ({spec['tradeMinQuantity']}).")
            continue

        order_side = "BUY" if signal["side"] == "LONG" else "SELL"
        res_open = bingx_request("POST", "/openApi/swap/v2/trade/order", {
            "symbol": sym,
            "side": order_side,
            "positionSide": signal["side"],
            "type": "MARKET",
            "quantity": qty
        }, signed=True, retries=3)

        if res_open.get("code") == 0:
            time.sleep(0.5)
            final_sl, final_tp = ensure_safe_sl_and_tp(
                sym, signal["side"], qty, info["price"], info["price"],
                signal["sl"], signal["tp"], spec
            )
            state["active_positions"][sym] = {
                "side": signal["side"],
                "entry": info["price"],
                "sl": final_sl,
                "tp": final_tp,
                "target_15": signal["target_15"],
                "regime": signal["regime"],
                "open_timestamp": int(time.time() * 1000)
            }
            open_positions[sym] = {"side": signal["side"], "qty": qty, "entryPrice": info["price"], "unrealizedProfit": 0.0}
            msg = (f"[{now_wib()}] BUKA {signal['side']} {sym} ({lev}x {MARGIN_MODE}) | "
                   f"Harga={info['price']} | Qty={qty} | SL={final_sl} | TP={final_tp} | "
                   f"Mode={signal['regime']} (Reward={signal['reward_pct']}%, Risk={signal['risk_pct']}%)")
            print(f"  {msg}")
            send_telegram(msg)
        else:
            print(f"{sym}: Gagal membuka posisi -> {res_open.get('msg')}")

    avail_end, equity_end = get_account_balance()
    update_weekly_report(state, avail_end, equity_end)
    save_state(state)


if __name__ == "__main__":
    run()
