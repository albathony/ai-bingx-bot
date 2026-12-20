import os
import json
import math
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
DEFAULT_LEVERAGE = 4
MAX_SL_DISTANCE_PCT = 0.05
DAILY_DRAWDOWN_LIMIT = 0.15

MIN_24H_VOLUME_USDT = 300_000.0
MIN_24H_GAIN_PCT = 4.0
MAX_SCAN_CANDIDATES = 30
MIN_ATR_PCT = 0.0045
MAX_EMA_DIST_ATR = 1.8

EXHAUSTION_MIN_UPPER_WICK_RATIO = 0.35
EXHAUSTION_MIN_C2_BODY_RATIO = 0.55
EXHAUSTION_MAX_C2_LOWER_WICK_RATIO = 0.22
EXHAUSTION_MIN_C2_BODY_ATR = 0.45
EXHAUSTION_PRIORITY_BONUS = 25.0

PROFIT_LOCK_TRIGGER_PCT = 0.012
SLIPPAGE_BUFFER_PCT = 0.0012
DEFAULT_TAKER_FEE_RATE = 0.0005

TRAILING_CALLBACK_RATE = 0.035
TRAILING_TIGHT_CALLBACK_RATE = 0.012
TRAILING_TIGHT_PROFIT_PCT = 0.080
RSI_OVERBOUGHT_TIGHT = 75.0
RSI_OVERSOLD_TIGHT = 25.0

WIB = timezone(timedelta(hours=7))
NON_CRYPTO = {
    "MU", "NVDA", "TSLA", "AAPL", "AMZN", "MSFT", "GOOGL", "GOOG", "META",
    "AMD", "COIN", "MSTR", "NFLX", "INTC", "PLTR", "SPY", "QQQ", "DIA", "IWM",
    "XAU", "XAG", "XAUT", "PAXG", "EUR", "GBP", "JPY", "NAS100", "SP500",
    "US30", "US100", "US500", "WTI", "BRENT", "NATGAS", "BABA", "NIO",
}
MAJOR_COINS = {"BTC", "ETH", "SOL", "XRP", "BNB"}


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
            json.dump(state, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def send_tg(msg):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = "https://" + "api." + f"telegram.org/bot{TG_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass


def sign_params(params):
    q = "&".join(
        f"{k}={urllib.parse.quote(str(params[k]), safe='')}"
        for k in sorted(params.keys())
    )
    sig = hmac.new(
        SECRET_KEY.encode("utf-8"), q.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{q}&signature={sig}"


def bx_req(method, path, params=None, signed=False):
    params = dict(params or {})
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        url = f"{BASE_URL}{path}?{sign_params(params)}"
    else:
        q = urllib.parse.urlencode(params, safe="")
        url = f"{BASE_URL}{path}?{q}" if q else f"{BASE_URL}{path}"
    try:
        return requests.request(method, url, headers=headers, timeout=15).json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}


def floor_step(val, precision):
    if precision <= 0:
        return int(math.floor(val))
    factor = 10 ** precision
    return math.floor(val * factor) / factor


def get_balance():
    res = bx_req("GET", "/openApi/swap/v2/user/balance", signed=True)
    if res.get("code") == 0:
        b = res.get("data", {}).get("balance", {})
        av = float(b.get("availableMargin", 0))
        return av, float(b.get("equity", av))
    return 0.0, 0.0


def get_positions():
    res = bx_req("GET", "/openApi/swap/v2/user/positions", signed=True)
    if res.get("code") == 0:
        return [
            p for p in res.get("data", [])
            if abs(float(p.get("positionAmt", 0))) > 0
        ]
    return []


def get_orders(sym):
    res = bx_req(
        "GET", "/openApi/swap/v2/trade/openOrders", {"symbol": sym}, signed=True
    )
    return res.get("data", {}).get("orders", []) if res.get("code") == 0 else []


def get_taker_fee_rate(sym):
    res = bx_req(
        "GET",
        "/openApi/swap/v2/user/commissionRate",
        {"symbol": sym},
        signed=True,
    )
    if res.get("code") == 0:
        data = res.get("data", {})
        if isinstance(data, dict):
            comm = data.get("commission", data)
            for key in ("takerCommissionRate", "takerFeeRate", "taker"):
                if comm.get(key) is not None:
                    try:
                        rate = float(comm[key])
                        if 0 < rate < 0.02:
                            return rate
                    except Exception:
                        pass
    return DEFAULT_TAKER_FEE_RATE


def get_funding_paid_ratio(sym, open_ts, notional):
    if notional <= 0:
        return 0.0
    res = bx_req(
        "GET",
        "/openApi/swap/v2/user/income",
        {
            "symbol": sym,
            "incomeType": "FUNDING_FEE",
            "startTime": int(open_ts * 1000),
            "limit": 50,
        },
        signed=True,
    )
    if res.get("code") == 0 and isinstance(res.get("data"), list):
        net_funding = sum(float(item.get("income", 0)) for item in res["data"])
        if net_funding < 0:
            return abs(net_funding) / notional
    return 0.0


def get_contracts():
    res = bx_req("GET", "/openApi/swap/v2/quote/contracts")
    info = {}
    if res.get("code") == 0:
        for c in res.get("data", []):
            sym = str(c.get("symbol", "")).upper()
            base = sym.split("-")[0]
            if (
                sym.endswith("-USDT")
                and int(c.get("status", 1)) == 1
                and base not in NON_CRYPTO
                and base not in MAJOR_COINS
                and str(c.get("apiStateOpen", "true")).lower() == "true"
            ):
                info[sym] = {
                    "qp": int(c.get("quantityPrecision", 0)),
                    "pp": int(c.get("pricePrecision", 4)),
                    "mq": float(c.get("tradeMinQuantity", 0.0001)),
                    "mu": float(c.get("tradeMinUSDT", 5.0)),
                }
    return info


def fetch_klines(sym, interval, limit=100):
    res = bx_req(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": sym, "interval": interval, "limit": limit},
    )
    if res.get("code") != 0 or not res.get("data"):
        return None
    df = pd.DataFrame(res["data"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    return df.sort_values("time").reset_index(drop=True)


def get_top_gainers(contracts):
    res = bx_req("GET", "/openApi/swap/v2/quote/ticker")
    cands = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = str(t.get("symbol", "")).upper()
            if sym not in contracts:
                continue
            vol = float(t.get("quoteVolume", 0))
            pct = float(t.get("priceChangePercent", 0))
            if vol >= MIN_24H_VOLUME_USDT and pct >= MIN_24H_GAIN_PCT:
                cands.append((sym, pct, vol))
    cands.sort(key=lambda x: (x[1], x[2]), reverse=True)
    return cands[:MAX_SCAN_CANDIDATES]


def add_ind(df):
    c, h, l = df["close"], df["high"], df["low"]
    df["e20"] = c.ewm(span=20, adjust=False).mean()
    df["e50"] = c.ewm(span=50, adjust=False).mean()
    df["vma"] = df["volume"].rolling(20, min_periods=3).mean()
    d = c.diff()
    g = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    ls = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    df["rsi"] = (100 - (100 / (1 + g / ls.replace(0, np.nan)))).fillna(50.0)
    tr = pd.concat(
        [h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1
    ).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atrs = df["atr"].replace(0, np.nan)
    pdi = 100 * (pd.Series(pdm).ewm(alpha=1 / 14, adjust=False).mean() / atrs)
    mdi = 100 * (pd.Series(mdm).ewm(alpha=1 / 14, adjust=False).mean() / atrs)
    dx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).fillna(0.0)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df["pdi"], df["mdi"] = pdi.fillna(0.0), mdi.fillna(0.0)
    return df


def get_1h_compass(sym):
    df1h = fetch_klines(sym, "1h", 80)
    if df1h is None or len(df1h) < 55:
        return None
    df1h = add_ind(df1h)
    c1 = df1h.iloc[-2]
    cl, e20, e50 = float(c1["close"]), float(c1["e20"]), float(c1["e50"])
    if e20 > e50 and cl > e20 and cl > e50:
        return "LONG"
    if e20 < e50 and cl < e20 and cl < e50:
        return "SHORT"
    return None


def eval_exhaustion_short(sym, pct24, vol24, df, candle_key):
    if len(df) < 25:
        return None
    pk = df.iloc[-4]
    eng = df.iloc[-3]
    c2 = df.iloc[-2]
    lv = df.iloc[-1]

    pr = float(lv["close"])
    atr = float(c2["atr"])
    if pr <= 0 or atr <= 0 or (atr / pr) < MIN_ATR_PCT:
        return None

    pk_o, pk_h, pk_l, pk_c = (
        float(pk["open"]), float(pk["high"]), float(pk["low"]), float(pk["close"])
    )
    pk_rng = pk_h - pk_l
    if pk_rng <= 0:
        return None
    recent_high = float(df.iloc[-24:-1]["high"].max())
    if pk_h < recent_high * 0.995:
        return None
    pk_upper_wick = pk_h - max(pk_o, pk_c)
    if (pk_upper_wick / pk_rng) < EXHAUSTION_MIN_UPPER_WICK_RATIO:
        return None

    eng_o, eng_c = float(eng["open"]), float(eng["close"])
    pk_body_top = max(pk_o, pk_c)
    pk_body_bot = min(pk_o, pk_c)
    if not (eng_c < eng_o and eng_o >= pk_body_top and eng_c <= pk_body_bot):
        return None

    c2_o, c2_h, c2_l, c2_c = (
        float(c2["open"]), float(c2["high"]), float(c2["low"]), float(c2["close"])
    )
    c2_rng = c2_h - c2_l
    c2_body = c2_o - c2_c
    c2_lower_wick = c2_c - c2_l
    if c2_rng <= 0 or c2_c >= c2_o:
        return None
    if (c2_body / c2_rng) < EXHAUSTION_MIN_C2_BODY_RATIO:
        return None
    if (c2_lower_wick / c2_rng) > EXHAUSTION_MAX_C2_LOWER_WICK_RATIO:
        return None
    if c2_body < (EXHAUSTION_MIN_C2_BODY_ATR * atr) or c2_rng > (2.2 * atr):
        return None
    if c2_c >= eng_c or pr > c2_c:
        return None

    sl = max(pk_h + 0.25 * atr, pr * 1.015)
    if ((sl - pr) / pr) > MAX_SL_DISTANCE_PCT:
        return None

    liq_bonus = min(math.log10(max(vol24, 1.0)), 8.0) * 3.0
    sc = EXHAUSTION_PRIORITY_BONUS + float(c2["adx"]) + liq_bonus
    return {
        "sym": sym,
        "setup": "EXHAUSTION-SHORT",
        "dir": "SHORT",
        "side": "SELL",
        "pr": pr,
        "sl": sl,
        "pct24": pct24,
        "vol24": vol24,
        "adx": float(c2["adx"]),
        "rsi": float(c2["rsi"]),
        "candle_key": candle_key,
        "sc": sc,
    }


def eval_setup(sym, pct24, vol24, state):
    df = fetch_klines(sym, "15m", 96)
    if df is None or len(df) < 40:
        return None, "data 15m kurang"
    df = add_ind(df)
    c2, c1, lv = df.iloc[-3], df.iloc[-2], df.iloc[-1]
    candle_key = str(c1["time"])
    if state.get("last_entry_candle", {}).get(sym) == candle_key:
        return None, "sudah entry di candle 15m ini"

    exh_sig = eval_exhaustion_short(sym, pct24, vol24, df, candle_key)
    if exh_sig is not None:
        return exh_sig, "siap EXHAUSTION-SHORT (pintu 1)"

    bias = get_1h_compass(sym)
    if bias is None:
        return None, "kompas 1h abu-abu"

    pr = float(lv["close"])
    o1, cl1 = float(c1["open"]), float(c1["close"])
    h1, l1 = float(c1["high"]), float(c1["low"])
    e20, e50, e20l = float(c1["e20"]), float(c1["e50"]), float(lv["e20"])
    atr, adx, rsi = float(c1["atr"]), float(c1["adx"]), float(c1["rsi"])
    vol, vma = float(c1["volume"]), float(c1["vma"])
    if pr <= 0 or atr <= 0 or (atr / pr) < MIN_ATR_PCT:
        return None, "volatilitas 15m kecil"
    if adx < 22.0 or vma <= 0:
        return None, f"ADX 15m lemah ({adx:.1f})"
    if abs(pr - e20l) > (MAX_EMA_DIST_ATR * atr):
        return None, "harga terlalu jauh dari EMA20"
    rng, body, vr = h1 - l1, abs(cl1 - o1), vol / vma
    if rng <= 0 or (body / rng) < 0.42 or rng > 2.2 * atr or not (0.90 <= vr <= 3.20):
        return None, "candle pemicu 15m belum rapi"
    win = df.iloc[-34:-2]
    prior, pb = win.iloc[:22], win.iloc[22:]
    maj_h, maj_l = float(prior["high"].max()), float(prior["low"].min())
    pb_h, pb_l = float(pb["high"].max()), float(pb["low"].min())
    if maj_h <= maj_l:
        return None, "struktur belum terbentuk"
    pos = (pr - maj_l) / (maj_h - maj_l)
    liq_bonus = min(math.log10(max(vol24, 1.0)), 8.0) * 3.0
    prox_bonus = max(0.0, 1.8 - abs(pr - e20l) / atr) * 8.0
    sc = min(adx, 45.0) + prox_bonus + liq_bonus
    if (
        bias == "SHORT"
        and (pb_h < maj_h)
        and ((pb_h - pb_l) >= 0.8 * atr)
        and (pb_h >= e20 - 0.3 * atr)
        and (pos >= 0.25)
        and (e20 < e50)
        and (cl1 < e20)
        and (pr < e20l)
        and (c1["mdi"] > c1["pdi"])
        and (cl1 < o1)
        and (cl1 < float(c2["low"]))
        and (pr <= cl1)
        and (35.0 <= rsi <= 58.0)
    ):
        sl = max(pb_h + 0.35 * atr, pr * 1.015)
        if ((sl - pr) / pr) <= MAX_SL_DISTANCE_PCT:
            return {
                "sym": sym, "setup": "PULLBACK-SHORT", "dir": "SHORT",
                "side": "SELL", "pr": pr, "sl": sl, "pct24": pct24,
                "vol24": vol24, "adx": adx, "rsi": rsi,
                "candle_key": candle_key, "sc": sc,
            }, "siap SHORT (pintu 2)"
        return None, f"jarak SL > {int(MAX_SL_DISTANCE_PCT * 100)}%"
    if (
        bias == "LONG"
        and (pb_l > maj_l)
        and ((pb_h - pb_l) >= 0.8 * atr)
        and (pb_l <= e20 + 0.3 * atr)
        and (pos <= 0.75)
        and (e20 > e50)
        and (cl1 > e20)
        and (pr > e20l)
        and (c1["pdi"] > c1["mdi"])
        and (cl1 > o1)
        and (cl1 > float(c2["high"]))
        and (pr >= cl1)
        and (42.0 <= rsi <= 65.0)
    ):
        sl = min(pb_l - 0.35 * atr, pr * 0.985)
        if ((pr - sl) / pr) <= MAX_SL_DISTANCE_PCT:
            return {
                "sym": sym, "setup": "PULLBACK-LONG", "dir": "LONG",
                "side": "BUY", "pr": pr, "sl": sl, "pct24": pct24,
                "vol24": vol24, "adx": adx, "rsi": rsi,
                "candle_key": candle_key, "sc": sc,
            }, "siap LONG (pintu 2)"
        return None, f"jarak SL > {int(MAX_SL_DISTANCE_PCT * 100)}%"
    return None, f"tunggu pullback {bias} dekat EMA20"


def send_ord(params, pside):
    p = dict(params)
    res = bx_req("POST", "/openApi/swap/v2/trade/order", p, signed=True)
    if res.get("code") != 0:
        p["positionSide"] = pside
        if "workingType" in p:
            p["workingType"] = "CONTRACT_PRICE"
        res = bx_req("POST", "/openApi/swap/v2/trade/order", p, signed=True)
    return res


def cancel_sl_orders(sym, orders):
    for o in orders:
        otype = o.get("type", "")
        if "STOP" in otype and "PROFIT" not in otype and "TRAILING" not in otype:
            oid = o.get("orderId")
            if oid is not None:
                bx_req(
                    "DELETE",
                    "/openApi/swap/v2/trade/order",
                    {"symbol": sym, "orderId": oid},
                    signed=True,
                )


def cancel_trailing_orders(sym, orders):
    for o in orders:
        if "TRAILING" in o.get("type", ""):
            oid = o.get("orderId")
            if oid is not None:
                bx_req(
                    "DELETE",
                    "/openApi/swap/v2/trade/order",
                    {"symbol": sym, "orderId": oid},
                    signed=True,
                )


def get_latest_rsi15(sym):
    df = fetch_klines(sym, "15m", 40)
    if df is None or len(df) < 20:
        return None
    df = add_ind(df)
    return float(df.iloc[-2]["rsi"])


def open_pos(sig, eq, contracts, state):
    sym = sig["sym"]
    sp = contracts[sym]
    lev = DEFAULT_LEVERAGE
    bx_req(
        "POST",
        "/openApi/swap/v2/trade/marginType",
        {"symbol": sym, "marginType": "ISOLATED"},
        signed=True,
    )
    for s in ["BOTH", "LONG", "SHORT"]:
        bx_req(
            "POST",
            "/openApi/swap/v2/trade/leverage",
            {"symbol": sym, "side": s, "leverage": lev},
            signed=True,
        )
    rq = (eq * RISK_PER_TRADE * lev) / sig["pr"]
    qty = floor_step(rq, sp["qp"])
    if qty < sp["mq"] or (qty * sig["pr"]) < sp["mu"]:
        return False
    ord_res = send_ord(
        {"symbol": sym, "side": sig["side"], "type": "MARKET", "quantity": qty},
        sig["dir"],
    )
    if ord_res.get("code") != 0:
        return False
    cs = "SELL" if sig["dir"] == "LONG" else "BUY"
    pp = sp["pp"]
    send_ord(
        {
            "symbol": sym, "side": cs, "type": "STOP_MARKET",
            "stopPrice": f"{sig['sl']:.{pp}f}", "quantity": qty,
            "workingType": "MARK_PRICE",
        },
        sig["dir"],
    )
    act = (
        sig["pr"] * (1.0 + PROFIT_LOCK_TRIGGER_PCT)
        if sig["dir"] == "LONG"
        else sig["pr"] * (1.0 - PROFIT_LOCK_TRIGGER_PCT)
    )
    send_ord(
        {
            "symbol": sym, "side": cs, "type": "TRAILING_STOP_MARKET",
            "activationPrice": f"{act:.{pp}f}",
            "priceRate": TRAILING_CALLBACK_RATE,
            "quantity": qty, "workingType": "MARK_PRICE",
        },
        sig["dir"],
    )
    state["active_trade"] = {
        "symbol": sym, "direction": sig["dir"], "open_ts": int(time.time()),
        "profit_locked": False, "locked_price": None, "trailing_tight": False,
    }
    state.setdefault("last_entry_candle", {})[sym] = sig["candle_key"]
    save_state(state)
    msg = (
        f"{sig['setup']}: {sym} ({sig['dir']})\n"
        f"24j: +{sig['pct24']:.2f}% | Entry: {sig['pr']}\n"
        f"SL Napas: {sig['sl']:.{pp}f} | Trailing: {TRAILING_CALLBACK_RATE * 100:.1f}%"
    )
    print(msg.replace("\n", " | "))
    send_tg(msg)
    return True


def manage_pos(pos, contracts, state):
    sym = pos.get("symbol")
    raw_amt = float(pos.get("positionAmt", 0))
    amt = abs(raw_amt)
    ep = float(pos.get("avgPrice", 0))
    mp = float(pos.get("markPrice", ep))
    ps = pos.get("positionSide", "BOTH")
    d = ps if ps in ("LONG", "SHORT") else ("LONG" if raw_amt > 0 else "SHORT")
    orders = get_orders(sym)
    sl_ord = [
        o for o in orders
        if "STOP" in o.get("type", "")
        and "PROFIT" not in o.get("type", "")
        and "TRAILING" not in o.get("type", "")
    ]
    if not sl_ord:
        print(f"[MANUAL LOCK] {sym} posisi manual tanpa SL bot.")
        return
    meta = state.get("active_trade", {})
    if meta.get("symbol") != sym:
        meta = {
            "symbol": sym, "direction": d, "open_ts": int(time.time()),
            "profit_locked": False, "locked_price": None, "trailing_tight": False,
        }
        state["active_trade"] = meta
        save_state(state)
    mv = ((mp - ep) / ep) if d == "LONG" else ((ep - mp) / ep)
    pp = contracts.get(sym, {}).get("pp", 4)
    cs = "SELL" if d == "LONG" else "BUY"

    if not meta.get("profit_locked") and mv >= PROFIT_LOCK_TRIGGER_PCT:
        fee_rate = get_taker_fee_rate(sym)
        funding_ratio = get_funding_paid_ratio(
            sym, meta.get("open_ts", time.time()), amt * ep
        )
        net_offset = (fee_rate * 2.0) + funding_ratio + SLIPPAGE_BUFFER_PCT
        lock_price = (
            ep * (1.0 + net_offset) if d == "LONG" else ep * (1.0 - net_offset)
        )
        cancel_sl_orders(sym, orders)
        res = send_ord(
            {
                "symbol": sym, "side": cs, "type": "STOP_MARKET",
                "stopPrice": f"{lock_price:.{pp}f}", "quantity": amt,
                "workingType": "MARK_PRICE",
            },
            d,
        )
        if res.get("code") == 0:
            meta["profit_locked"] = True
            meta["locked_price"] = round(lock_price, pp)
            state["active_trade"] = meta
            save_state(state)
            msg = (
                f"PROFIT TERKUNCI: {sym} ({d})\n"
                f"Entry: {ep} | SL Baru: {lock_price:.{pp}f}\n"
                f"Taker API: {fee_rate * 100:.3f}% x2 + bantalan {SLIPPAGE_BUFFER_PCT * 100:.2f}%"
            )
            print(msg.replace("\n", " | "))
            send_tg(msg)
            return

    if not meta.get("trailing_tight") and mv >= TRAILING_TIGHT_PROFIT_PCT:
        rsi15 = get_latest_rsi15(sym)
        is_exhausted = (
            rsi15 is not None
            and (
                (d == "LONG" and rsi15 >= RSI_OVERBOUGHT_TIGHT)
                or (d == "SHORT" and rsi15 <= RSI_OVERSOLD_TIGHT)
            )
        )
        if is_exhausted:
            cancel_trailing_orders(sym, orders)
            res = send_ord(
                {
                    "symbol": sym, "side": cs, "type": "TRAILING_STOP_MARKET",
                    "activationPrice": f"{mp:.{pp}f}",
                    "priceRate": TRAILING_TIGHT_CALLBACK_RATE,
                    "quantity": amt, "workingType": "MARK_PRICE",
                },
                d,
            )
            if res.get("code") == 0:
                meta["trailing_tight"] = True
                state["active_trade"] = meta
                save_state(state)
                msg = (
                    f"TRAILING DIRAPATKAN: {sym} ({d})\n"
                    f"Profit: {mv * 100:+.2f}% | RSI15: {rsi15:.1f}\n"
                    f"Callback: {TRAILING_TIGHT_CALLBACK_RATE * 100:.1f}%"
                )
                print(msg.replace("\n", " | "))
                send_tg(msg)
                return

    print(f"[KAWAL] {sym} ({d}) Entry={ep} | Mark={mp} ({mv * 100:+.2f}%)")


def write_rep(av, eq, cnt, dd, radar):
    radar_lines = (
        "\n".join(radar[:3]) if radar else "- Belum ada kandidat lolos saringan awal"
    )
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(
            "==========================================\n"
            "  LAPORAN BOT HYBRID PERAIH (1H + 15M)    \n"
            "==========================================\n"
            f"UPDATE TERAKHIR : {now_wib()}\n"
            f"Saldo Tersedia  : {av:.4f} USDT\n"
            f"Ekuitas Saat Ini: {eq:.4f} USDT\n"
            f"Perubahan Harian: {dd:+.2f}%\n"
            f"Slot Aktif      : {cnt}/{MAX_SLOTS} (Margin {int(RISK_PER_TRADE * 100)}% x {DEFAULT_LEVERAGE}x | Max SL {int(MAX_SL_DISTANCE_PCT * 100)}%)\n"
            f"Kunci Profit    : +{PROFIT_LOCK_TRIGGER_PCT * 100:.1f}% -> Fee API + {SLIPPAGE_BUFFER_PCT * 100:.2f}% | Trailing {TRAILING_CALLBACK_RATE * 100:.1f}% -> {TRAILING_TIGHT_CALLBACK_RATE * 100:.1f}%\n"
            "3 Kandidat Teratas:\n"
            f"{radar_lines}\n"
            "==========================================\n"
        )


def main():
    print(f"=== BOT HYBRID PERAIH ({now_wib()}) ===")
    av, eq = get_balance()
    pos = get_positions()
    contracts = get_contracts()
    state = load_state()
    td = today_wib()
    if state.get("date") != td and eq > 0:
        state["date"], state["daily_start_equity"] = td, eq
        save_state(state)
    ds = float(state.get("daily_start_equity", eq))
    dd = ((eq - ds) / ds * 100) if ds > 0 else 0.0
    print(
        f"Saldo: {av:.4f} | Ekuitas: {eq:.4f} | Harian: {dd:+.2f}% | Slot: {len(pos)}/{MAX_SLOTS}"
    )
    if len(pos) >= MAX_SLOTS:
        for p in pos:
            manage_pos(p, contracts, state)
        active_syms = ", ".join(str(p.get("symbol", "")) for p in pos)
        write_rep(av, eq, len(pos), dd, [f"- Sedang mengawal posisi aktif: {active_syms}"])
        return
    prev = state.pop("active_trade", None)
    if prev and prev.get("symbol"):
        psym = prev["symbol"]
        bx_req(
            "DELETE",
            "/openApi/swap/v2/trade/allOpenOrders",
            {"symbol": psym},
            signed=True,
        )
        save_state(state)
        send_tg(
            f"POSISI TERTUTUP: {psym} ({prev.get('direction', '')}) | Sisa order dibersihkan."
        )
    if dd <= -(DAILY_DRAWDOWN_LIMIT * 100):
        write_rep(av, eq, 0, dd, ["- Batas rugi harian tercapai"])
        return
    best = None
    radar = []
    for sym, pct, vol in get_top_gainers(contracts):
        sig, reason = eval_setup(sym, pct, vol, state)
        radar.append(f"- {sym} (+{pct:.2f}%, vol {vol / 1000:.0f}K): {reason}")
        if sig and (best is None or sig["sc"] > best["sc"]):
            best = sig
        time.sleep(0.05)
    if best:
        open_pos(best, eq, contracts, state)
    else:
        print("[HOLD] Belum ada sinyal lolos. Pantauan teratas:")
        for line in radar[:3]:
            print(line)
    write_rep(av, eq, len(get_positions()), dd, radar)


if __name__ == "__main__":
    main()
