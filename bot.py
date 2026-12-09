import os
import time
import hmac
import hashlib
import json
import urllib.parse
from datetime import datetime, timezone, timedelta
import requests

API_KEY = os.environ.get("BINGX_API_KEY", "").strip()
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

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
WIB = timezone(timedelta(hours=7))


def now_wib_str():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def log(msg):
    print(f"[{now_wib_str()}] {msg}", flush=True)


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as e:
        log(f"Telegram gagal: {e}")


def load_state():
    default_state = {
        "initial_balance": None,
        "peak_balance": None,
        "max_drawdown_pct": 0.0,
        "total_trades": 0,
        "wins": 0,
        "losses": 0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
        "total_fees": 0.0,
        "net_pnl": 0.0,
        "active_positions": {},
        "history": [],
        "recorded_income_ids": [],
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for k, v in default_state.items():
                if k not in data:
                    data[k] = v
            return data
        except Exception:
            pass
    return default_state


def save_state(state):
    if len(state.get("history", [])) > 150:
        state["history"] = state["history"][-150:]
    if len(state.get("recorded_income_ids", [])) > 300:
        state["recorded_income_ids"] = state["recorded_income_ids"][-300:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def update_weekly_report(state, current_equity):
    init_bal = state.get("initial_balance") or current_equity
    if init_bal and init_bal > 0:
        growth_pct = ((current_equity - init_bal) / init_bal) * 100.0
    else:
        growth_pct = 0.0

    total_trades = state.get("total_trades", 0)
    wins = state.get("wins", 0)
    losses = state.get("losses", 0)
    win_rate = (wins / total_trades * 100.0) if total_trades > 0 else 0.0

    gross_profit = state.get("gross_profit", 0.0)
    gross_loss = abs(state.get("gross_loss", 0.0))
    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = 99.99
    else:
        profit_factor = 0.0

    lines = [
        "============================================================",
        f"LAPORAN AUDIT BOT TRADING BINGX (UPDATE: {now_wib_str()})",
        "============================================================",
        f"Modal Awal Uji Coba   : {init_bal:.4f} USDT",
        f"Ekuitas Saat Ini      : {current_equity:.4f} USDT",
        f"Pertumbuhan Bersih    : {growth_pct:+.2f}%",
        f"Total Transaksi Tutup : {total_trades} (Menang: {wins} | Kalah: {losses})",
        f"Win Rate              : {win_rate:.2f}%",
        f"Profit Factor         : {profit_factor:.2f}",
        f"Max Drawdown          : {state.get('max_drawdown_pct', 0.0):.2f}%",
        f"Estimasi Total Fee    : {state.get('total_fees', 0.0):.4f} USDT",
        f"Net PnL Tercatat      : {state.get('net_pnl', 0.0):+.4f} USDT",
        "",
        "RIWAYAT TRANSAKSI TERAKHIR:",
        "------------------------------------------------------------",
    ]
    for item in state.get("history", [])[-25:]:
        lines.append(item)
    lines.append("============================================================")

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def sign_request(params):
    query = urllib.parse.urlencode(sorted(params.items()))
    signature = hmac.new(
        SECRET_KEY.encode("utf-8"), query.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{query}&signature={signature}"


def api_request(method, path, params=None, signed=True, retries=3):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    for attempt in range(retries):
        req_params = dict(params)
        if signed:
            req_params["timestamp"] = int(time.time() * 1000)
            req_params["recvWindow"] = 10000
            qs = sign_request(req_params)
        else:
            qs = urllib.parse.urlencode(sorted(req_params.items()))
        url = f"{BASE_URL}{path}?{qs}" if qs else f"{BASE_URL}{path}"
        try:
            if method == "GET":
                resp = requests.get(url, headers=headers, timeout=15)
            elif method == "POST":
                resp = requests.post(url, headers=headers, timeout=15)
            elif method == "DELETE":
                resp = requests.delete(url, headers=headers, timeout=15)
            else:
                return None

            if resp.status_code == 200:
                data = resp.json()
                if data.get("code") == 0:
                    return data.get("data")
                if attempt < retries - 1:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                log(f"API {path} code={data.get('code')} msg={data.get('msg')}")
                return None
            if attempt < retries - 1:
                time.sleep(0.5 * (2 ** attempt))
        except Exception as e:
            if attempt == retries - 1:
                log(f"API error {path}: {e}")
            else:
                time.sleep(0.5 * (2 ** attempt))
    return None


def get_balance():
    data = api_request("GET", "/openApi/swap/v2/user/balance", signed=True)
    if not data:
        return None, None
    bal_obj = data.get("balance", data)
    if isinstance(bal_obj, list):
        for item in bal_obj:
            if item.get("asset") == "USDT":
                avail = float(item.get("availableMargin", item.get("balance", 0)))
                eq = float(item.get("equity", item.get("balance", avail)))
                return avail, eq
    elif isinstance(bal_obj, dict):
        avail = float(bal_obj.get("availableMargin", bal_obj.get("balance", 0)))
        eq = float(bal_obj.get("equity", bal_obj.get("balance", avail)))
        return avail, eq
    return None, None


def get_contract_info(symbol):
    data = api_request("GET", "/openApi/swap/v2/quote/contracts", signed=False)
    if not data:
        return {"qty_precision": 4, "price_precision": 4, "min_qty": 0.0001}
    for c in data:
        if c.get("symbol") == symbol:
            return {
                "qty_precision": int(c.get("quantityPrecision", 4)),
                "price_precision": int(c.get("pricePrecision", 4)),
                "min_qty": float(c.get("tradeMinQuantity", 0.0001)),
            }
    return {"qty_precision": 4, "price_precision": 4, "min_qty": 0.0001}


def get_klines(symbol, interval, limit=120):
    endpoints = [
        "/openApi/swap/v3/quote/klines",
        "/openApi/swap/v2/quote/klines",
    ]
    for attempt in range(4):
        ep = endpoints[attempt % len(endpoints)]
        data = api_request(
            "GET",
            ep,
            {"symbol": symbol, "interval": interval, "limit": limit},
            signed=False,
            retries=1,
        )
        if data and isinstance(data, list) and len(data) >= 35:
            candles = []
            for row in data:
                if isinstance(row, dict):
                    candles.append({
                        "time": int(row.get("time", 0)),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row.get("volume", 0)),
                    })
                elif isinstance(row, list) and len(row) >= 6:
                    candles.append({
                        "time": int(row[0]),
                        "open": float(row[1]),
                        "high": float(row[2]),
                        "low": float(row[3]),
                        "close": float(row[4]),
                        "volume": float(row[5]),
                    })
            candles.sort(key=lambda x: x["time"])
            if len(candles) >= 35:
                return candles
        time.sleep(0.5 * (2 ** attempt))
    return None


def get_open_positions():
    data = api_request("GET", "/openApi/swap/v2/user/positions", signed=True)
    positions = {}
    if not data:
        return positions
    for p in data:
        amt = float(p.get("positionAmt", 0))
        if abs(amt) > 0:
            sym = p.get("symbol")
            side = p.get("positionSide", "LONG" if amt > 0 else "SHORT")
            if side == "BOTH":
                side = "LONG" if amt > 0 else "SHORT"
            positions[sym] = {
                "symbol": sym,
                "side": side,
                "qty": abs(amt),
                "entry_price": float(p.get("avgPrice", 0)),
                "unrealized_pnl": float(p.get("unrealizedProfit", 0)),
            }
    return positions


def fetch_recent_realized_pnl(symbol, after_ts_ms, recorded_ids):
    params = {
        "symbol": symbol,
        "incomeType": "REALIZED_PNL",
        "limit": 20,
    }
    if after_ts_ms:
        params["startTime"] = int(after_ts_ms) - 60000
    data = api_request("GET", "/openApi/swap/v2/user/income", params=params, signed=True)
    total_pnl = 0.0
    found = False
    new_ids = []
    if data and isinstance(data, list):
        for item in data:
            inc_id = str(item.get("tranId") or f"{item.get('time')}_{item.get('income')}")
            if inc_id in recorded_ids:
                continue
            inc_val = float(item.get("income", 0))
            total_pnl += inc_val
            found = True
            new_ids.append(inc_id)

    fee_params = {
        "symbol": symbol,
        "incomeType": "TRADING_FEE",
        "limit": 20,
    }
    if after_ts_ms:
        fee_params["startTime"] = int(after_ts_ms) - 60000
    fee_data = api_request("GET", "/openApi/swap/v2/user/income", params=fee_params, signed=True)
    total_fee = 0.0
    if fee_data and isinstance(fee_data, list):
        for item in fee_data:
            f_id = str(item.get("tranId") or f"fee_{item.get('time')}_{item.get('income')}")
            if f_id in recorded_ids:
                continue
            total_fee += abs(float(item.get("income", 0)))
            new_ids.append(f_id)

    return found, total_pnl, total_fee, new_ids


def sync_closed_positions(state, live_positions, current_equity):
    active_map = state.get("active_positions", {})
    closed_syms = [sym for sym in list(active_map.keys()) if sym not in live_positions]
    if not closed_syms:
        return

    recorded_ids = set(state.get("recorded_income_ids", []))
    for sym in closed_syms:
        pos_info = active_map.pop(sym)
        opened_ts = pos_info.get("opened_ts_ms", 0)
        found, realized_pnl, fee_paid, new_ids = fetch_recent_realized_pnl(
            sym, opened_ts, recorded_ids
        )
        for nid in new_ids:
            recorded_ids.add(nid)

        if not found:
            prev_eq = pos_info.get("equity_at_open", current_equity)
            realized_pnl = current_equity - prev_eq
            notional = pos_info.get("entry_price", 0) * pos_info.get("qty", 0)
            fee_paid = notional * FEE_ROUND_TRIP

        net_result = realized_pnl - fee_paid if found else realized_pnl
        state["total_trades"] = state.get("total_trades", 0) + 1
        state["total_fees"] = state.get("total_fees", 0.0) + fee_paid
        state["net_pnl"] = state.get("net_pnl", 0.0) + net_result

        if net_result >= 0:
            state["wins"] = state.get("wins", 0) + 1
            state["gross_profit"] = state.get("gross_profit", 0.0) + net_result
            status_tag = "PROFIT"
        else:
            state["losses"] = state.get("losses", 0) + 1
            state["gross_loss"] = state.get("gross_loss", 0.0) + abs(net_result)
            status_tag = "LOSS"

        msg = (
            f"[{now_wib_str()}] TUTUP {pos_info.get('side')} {sym} ({status_tag}) | "
            f"Net={net_result:+.4f} USDT | Fee={fee_paid:.4f} USDT"
        )
        log(msg)
        state["history"].append(msg)
        send_telegram(
            f"<b>{status_tag}: {pos_info.get('side')} {sym}</b>\n"
            f"Hasil Bersih: <code>{net_result:+.4f} USDT</code>\n"
            f"Biaya Fee: <code>{fee_paid:.4f} USDT</code>\n"
            f"Ekuitas Kini: <code>{current_equity:.4f} USDT</code>"
        )

    state["recorded_income_ids"] = list(recorded_ids)
    state["active_positions"] = active_map


def setup_margin_and_leverage(symbol, leverage):
    api_request(
        "POST",
        "/openApi/swap/v2/trade/marginType",
        {"symbol": symbol, "marginType": MARGIN_MODE},
        signed=True,
    )
    for side in ["LONG", "SHORT"]:
        api_request(
            "POST",
            "/openApi/swap/v2/trade/leverage",
            {"symbol": symbol, "side": side, "leverage": leverage},
            signed=True,
        )


def cancel_all_open_orders(symbol):
    api_request(
        "DELETE",
        "/openApi/swap/v2/trade/allOpenOrders",
        {"symbol": symbol},
        signed=True,
    )


def place_protection_orders(symbol, position_side, qty, sl_price, tp_price, price_prec):
    close_side = "SELL" if position_side == "LONG" else "BUY"
    if sl_price and sl_price > 0:
        sl_str = f"{round(sl_price, price_prec):.{price_prec}f}"
        sl_params = {
            "symbol": symbol,
            "side": close_side,
            "positionSide": position_side,
            "type": "STOP_MARKET",
            "quantity": qty,
            "stopPrice": sl_str,
            "workingType": "MARK_PRICE",
        }
        api_request("POST", "/openApi/swap/v2/trade/order", sl_params, signed=True)

    if tp_price and tp_price > 0:
        tp_str = f"{round(tp_price, price_prec):.{price_prec}f}"
        tp_params = {
            "symbol": symbol,
            "side": close_side,
            "positionSide": position_side,
            "type": "TAKE_PROFIT_MARKET",
            "quantity": qty,
            "stopPrice": tp_str,
            "workingType": "MARK_PRICE",
        }
        api_request("POST", "/openApi/swap/v2/trade/order", tp_params, signed=True)


def close_position_market(symbol, position_side, qty):
    cancel_all_open_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": qty,
    }
    return api_request("POST", "/openApi/swap/v2/trade/order", params, signed=True)


def calc_ema(values, period):
    if len(values) < period:
        return values[-1]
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
        return candles[-1]["high"] - candles[-1]["low"]
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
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

    tr_s = sum(tr_list[:period])
    p_s = sum(plus_dm[:period])
    m_s = sum(minus_dm[:period])
    dx_list = []
    for i in range(period, len(tr_list)):
        tr_s = tr_s - (tr_s / period) + tr_list[i]
        p_s = p_s - (p_s / period) + plus_dm[i]
        m_s = m_s - (m_s / period) + minus_dm[i]
        if tr_s == 0:
            continue
        p_di = 100.0 * (p_s / tr_s)
        m_di = 100.0 * (m_s / tr_s)
        denom = p_di + m_di
        dx = 100.0 * abs(p_di - m_di) / denom if denom > 0 else 0.0
        dx_list.append(dx)
    if not dx_list:
        return 20.0
    return sum(dx_list[-period:]) / min(len(dx_list), period)


def analyze_market_6_regimes(c15, c5, c1h):
    closes15 = [x["close"] for x in c15]
    price = closes15[-1]
    prev_c = c15[-2]
    curr_c = c15[-1]

    ema20 = calc_ema(closes15, 20)
    ema50 = calc_ema(closes15, 50)
    rsi14 = calc_rsi(closes15, 14)
    atr14 = calc_atr(c15, 14)
    adx14 = calc_adx(c15, 14)

    vols = [x["volume"] for x in c15[-21:-1]]
    avg_vol = sum(vols) / len(vols) if vols else 1.0
    vol_ratio = prev_c["volume"] / avg_vol if avg_vol > 0 else 1.0

    win10 = c15[-18:-1]
    low10 = min(x["low"] for x in win10)
    high10 = max(x["high"] for x in win10)

    win15 = c15[-97:-1]
    low15 = min(x["low"] for x in win15)
    high15 = max(x["high"] for x in win15)

    win20 = c1h[-61:-1]
    low20 = min(x["low"] for x in win20)
    high20 = max(x["high"] for x in win20)

    prev_range = prev_c["high"] - prev_c["low"]
    curr_range = curr_c["high"] - curr_c["low"]

    if prev_range > 2.5 * atr14 or curr_range > 2.5 * atr14:
        return {"regime": "GEJOLAK_LIAR", "action": "WAIT", "reason": "Jarum ekstrem > 2.5x ATR"}

    box_width_pct = (high10 - low10) / price if price > 0 else 0.0

    if adx14 < 20.0:
        if box_width_pct < 0.0055:
            return {
                "regime": "DATAR_SEMPIT",
                "action": "WAIT",
                "reason": f"Kotak sempit ({box_width_pct*100:.2f}%)",
            }
        dist_low = (price - low10) / (high10 - low10)
        c5_up = c5[-1]["close"] > c5[-2]["close"]
        c5_down = c5[-1]["close"] < c5[-2]["close"]

        if dist_low <= 0.28 and rsi14 < 42 and c5_up:
            sl = low10 - 0.5 * atr14
            tp15 = low10 + 0.85 * (high10 - low10)
            return {
                "regime": "DATAR_LEBAR",
                "action": "LONG",
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp15,
                "atr": atr14,
                "adx": adx14,
                "extend_allowed": False,
            }
        if dist_low >= 0.72 and rsi14 > 58 and c5_down:
            sl = high10 + 0.5 * atr14
            tp15 = high10 - 0.85 * (high10 - low10)
            return {
                "regime": "DATAR_LEBAR",
                "action": "SHORT",
                "entry": price,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp15,
                "atr": atr14,
                "adx": adx14,
                "extend_allowed": False,
            }
        return {
            "regime": "DATAR_LEBAR",
            "action": "WAIT",
            "reason": f"ADX={adx14:.1f} harga di tengah kotak",
        }

    regime = "TREN_KUAT" if (adx14 >= 25.0 and vol_ratio >= 1.15) else "TREN_MERAYAP"
    extend_allowed = regime == "TREN_KUAT"

    if prev_range > 1.8 * atr14:
        return {
            "regime": regime,
            "action": "WAIT",
            "reason": f"ADX={adx14:.1f} anti-pucuk candle terlalu panjang",
        }

    c5_up = c5[-1]["close"] > c5[-2]["high"] or (
        c5[-1]["close"] > c5[-1]["open"] and c5[-2]["close"] > c5[-2]["open"]
    )
    c5_down = c5[-1]["close"] < c5[-2]["low"] or (
        c5[-1]["close"] < c5[-1]["open"] and c5[-2]["close"] < c5[-2]["open"]
    )

    if price > ema20 and ema20 >= ema50 * 0.998 and rsi14 < 72 and c5_up:
        sl = max(low10 - 0.35 * atr14, price - 1.6 * atr14)
        tp15 = high15 if high15 > price * 1.0035 else price + 2.2 * atr14
        tp20 = high20 if high20 > tp15 else tp15 + 1.5 * atr14
        return {
            "regime": regime,
            "action": "LONG",
            "entry": price,
            "sl": sl,
            "tp15": tp15,
            "tp20": tp20,
            "atr": atr14,
            "adx": adx14,
            "extend_allowed": extend_allowed,
        }

    if price < ema20 and ema20 <= ema50 * 1.002 and rsi14 > 28 and c5_down:
        sl = min(high10 + 0.35 * atr14, price + 1.6 * atr14)
        tp15 = low15 if low15 < price * 0.9965 else price - 2.2 * atr14
        tp20 = low20 if low20 < tp15 else tp15 - 1.5 * atr14
        return {
            "regime": regime,
            "action": "SHORT",
            "entry": price,
            "sl": sl,
            "tp15": tp15,
            "tp20": tp20,
            "atr": atr14,
            "adx": adx14,
            "extend_allowed": extend_allowed,
        }

    return {
        "regime": regime,
        "action": "WAIT",
        "reason": f"ADX={adx14:.1f} belum ada pemicu pantulan/dorongan",
    }


def manage_active_position(sym, pos, pos_meta, c15, c5, info):
    side = pos["side"]
    qty = pos["qty"]
    entry = pos_meta.get("entry_price") or pos["entry_price"]
    tp15 = pos_meta.get("tp15")
    tp20 = pos_meta.get("tp20")
    sl = pos_meta.get("sl")
    extend_allowed = pos_meta.get("extend_allowed", False)
    extended_to_20 = pos_meta.get("extended_to_20", False)
    mid_secured = pos_meta.get("mid_secured", False)

    price = c15[-1]["close"]
    atr = calc_atr(c15, 14)
    price_prec = info["price_precision"]

    if not tp15 or not sl or entry <= 0:
        return pos_meta

    target_dist = abs(tp15 - entry)
    if target_dist <= 0:
        return pos_meta

    progress = (price - entry) / target_dist if side == "LONG" else (entry - price) / target_dist

    if progress >= 0.60 and not mid_secured:
        c5_reversal = (
            (side == "LONG" and c5[-1]["close"] < c5[-2]["low"] and c5[-1]["close"] < c5[-1]["open"])
            or (side == "SHORT" and c5[-1]["close"] > c5[-2]["high"] and c5[-1]["close"] > c5[-1]["open"])
        )
        if c5_reversal:
            log(f"{sym}: Pengaman 60% aktif -> Tenaga berbalik deras, tutup awal di {price}")
            close_position_market(sym, side, qty)
            return pos_meta

        be_price = entry * (1.0018 if side == "LONG" else 0.9982)
        if (side == "LONG" and be_price > sl) or (side == "SHORT" and be_price < sl):
            cancel_all_open_orders(sym)
            active_tp = tp20 if extended_to_20 else tp15
            place_protection_orders(sym, side, qty, be_price, active_tp, price_prec)
            pos_meta["sl"] = be_price
            pos_meta["mid_secured"] = True
            log(f"{sym}: Pengaman 60% tercapai -> SL digeser ke Break-Even+ ({be_price:.{price_prec}f})")

    if progress >= 0.95 and extend_allowed and not extended_to_20 and tp20:
        vols = [x["volume"] for x in c15[-15:-1]]
        avg_v = sum(vols) / len(vols) if vols else 1.0
        strong_momentum = c15[-1]["volume"] >= avg_v * 0.9
        if strong_momentum:
            loose_sl = price - 0.7 * atr if side == "LONG" else price + 0.7 * atr
            cancel_all_open_orders(sym)
            place_protection_orders(sym, side, qty, loose_sl, tp20, price_prec)
            pos_meta["sl"] = loose_sl
            pos_meta["extended_to_20"] = True
            log(f"{sym}: Tembus 15 dengan tenaga kuat -> Lanjut target 20 ({tp20:.{price_prec}f})")

    return pos_meta


def run():
    log("=== MEMULAI PUTARAN BOT TRADING (6-WAJAH PASAR | AUTO-SYNC LAPORAN) ===")
    if not API_KEY or not SECRET_KEY:
        log("BINGX_API_KEY atau BINGX_SECRET_KEY kosong!")
        return

    avail, equity = get_balance()
    if avail is None:
        log("Gagal membaca saldo BingX.")
        return

    log(f"Saldo Tersedia: {avail:.4f} USDT | Ekuitas: {equity:.4f} USDT")
    state = load_state()

    if state["initial_balance"] is None:
        state["initial_balance"] = equity
    if state["peak_balance"] is None or equity > state["peak_balance"]:
        state["peak_balance"] = equity

    if state["peak_balance"] > 0:
        dd = ((state["peak_balance"] - equity) / state["peak_balance"]) * 100.0
        if dd > state.get("max_drawdown_pct", 0.0):
            state["max_drawdown_pct"] = dd

    live_positions = get_open_positions()
    sync_closed_positions(state, live_positions, equity)

    for sym in SYMBOLS:
        info = get_contract_info(sym)
        c15 = get_klines(sym, "15m", 120)
        time.sleep(0.3)
        c5 = get_klines(sym, "5m", 60)
        time.sleep(0.3)
        c1h = get_klines(sym, "1h", 80)
        time.sleep(0.3)

        if not c15 or not c5 or not c1h:
            log(f"{sym}: Data candle belum lengkap setelah retry, melewati putaran ini.")
            continue

        if sym in live_positions:
            pos = live_positions[sym]
            meta = state["active_positions"].get(
                sym,
                {
                    "side": pos["side"],
                    "qty": pos["qty"],
                    "entry_price": pos["entry_price"],
                    "opened_ts_ms": int(time.time() * 1000),
                    "equity_at_open": equity,
                },
            )
            updated_meta = manage_active_position(sym, pos, meta, c15, c5, info)
            state["active_positions"][sym] = updated_meta
            log(f"{sym}: Posisi {pos['side']} aktif dipantau (PnL={pos['unrealized_pnl']:+.4f} USDT)")
            continue

        if len(live_positions) >= MAX_OPEN_POSITIONS:
            log(f"{sym}: Maksimal {MAX_OPEN_POSITIONS} posisi aktif tercapai.")
            continue

        signal = analyze_market_6_regimes(c15, c5, c1h)
        if signal["action"] == "WAIT":
            log(f"{sym}: Regime={signal['regime']} -> {signal['reason']}")
            continue

        entry = signal["entry"]
        sl = signal["sl"]
        tp15 = signal["tp15"]
        tp20 = signal["tp20"]
        side = signal["action"]

        profit_pct = abs(tp15 - entry) / entry
        risk_pct = abs(entry - sl) / entry
        min_required_pct = FEE_ROUND_TRIP + MIN_NET_PROFIT_PCT

        if profit_pct < min_required_pct:
            log(
                f"{sym}: Regime={signal['regime']} {side} DITOLAK -> "
                f"EstProfit ({profit_pct*100:.2f}%) < MinProfit+Fee ({min_required_pct*100:.2f}%)"
            )
            continue

        if profit_pct < risk_pct * 1.0:
            log(
                f"{sym}: Regime={signal['regime']} {side} DITOLAK -> "
                f"Profit ({profit_pct*100:.2f}%) < Risiko SL ({risk_pct*100:.2f}%)"
            )
            continue

        leverage = LEVERAGE_MAP.get(sym, 4)
        setup_margin_and_leverage(sym, leverage)

        margin_usdt = equity * RISK_PER_TRADE
        if avail < margin_usdt * 0.95:
            log(f"{sym}: Margin tersedia ({avail:.2f}) tidak cukup untuk alokasi 25% ({margin_usdt:.2f}).")
            continue

        notional = margin_usdt * leverage
        raw_qty = notional / entry
        qty_prec = info["qty_precision"]
        price_prec = info["price_precision"]
        qty = round(raw_qty, qty_prec)

        if qty < info["min_qty"]:
            log(f"{sym}: Qty ({qty}) di bawah minimal kontrak ({info['min_qty']}).")
            continue

        order_side = "BUY" if side == "LONG" else "SELL"
        order_params = {
            "symbol": sym,
            "side": order_side,
            "positionSide": side,
            "type": "MARKET",
            "quantity": qty,
        }
        res = api_request("POST", "/openApi/swap/v2/trade/order", order_params, signed=True)
        if res:
            place_protection_orders(sym, side, qty, sl, tp15, price_prec)
            entry_msg = (
                f"[{now_wib_str()}] BUKA {side} {sym} | Regime={signal['regime']} | "
                f"Qty={qty} | Entry={entry:.{price_prec}f} | SL={sl:.{price_prec}f} | "
                f"TP15={tp15:.{price_prec}f} | EstProfit={profit_pct*100:.2f}% (Fee=0.10%)"
            )
            log(entry_msg)
            state["history"].append(entry_msg)
            state["active_positions"][sym] = {
                "side": side,
                "qty": qty,
                "entry_price": entry,
                "sl": sl,
                "tp15": tp15,
                "tp20": tp20,
                "extend_allowed": signal["extend_allowed"],
                "extended_to_20": False,
                "mid_secured": False,
                "opened_ts_ms": int(time.time() * 1000),
                "equity_at_open": equity,
            }
            live_positions[sym] = {"side": side, "qty": qty, "entry_price": entry}
            send_telegram(
                f"<b>BUKA {side} {sym} ({leverage}x)</b>\n"
                f"Wajah Pasar: <code>{signal['regime']}</code>\n"
                f"Entry: <code>{entry:.{price_prec}f}</code>\n"
                f"SL: <code>{sl:.{price_prec}f}</code> | TP: <code>{tp15:.{price_prec}f}</code>\n"
                f"Est. Profit: <code>{profit_pct*100:.2f}%</code>"
            )

    save_state(state)
    update_weekly_report(state, equity)
    log("=== SELESAI PUTARAN BOT TRADING ===")


if __name__ == "__main__":
    run()
