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
BASE_URL = "https://open-api.bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

MAX_SLOTS = 1
MAX_MARGIN_CAP = 0.95           # Maksimal 95% saldo (5% buffer wajib untuk fee & slippage)
RISK_BUDGET_PCT = 0.04          # Target maksimal rugi per trade = 4% dari saldo (~$0.17)
DEFAULT_LEVERAGE = 3            # Leverage 3x agar tahan ayunan candle koin liar
DAILY_DRAWDOWN_LIMIT = 0.25

MIN_24H_VOLUME_USDT = 1_000_000.0
MIN_24H_CHANGE_PCT = 2.5
MAX_SCAN_CANDIDATES = 30
MIN_ATR_PCT = 0.0025
MIN_ADX_5M = 22.0

# SL & Trailing Dinamis Berbasis ATR (Tanpa TP kaku agar profit bisa lari jauh)
ATR_SL_MULT = 2.2               # Jarak SL awal = 2.2x ayunan rata-rata candle 5m
MIN_SL_PCT = 0.010              # Minimal jarak SL 1.0% (kebal wick sesaat)
MAX_SL_PCT = 0.035              # Maksimal jarak SL 3.5%

# Tahap 1: Kunci Fee + Bantalan Profit begitu harga bergerak searah >= +1.0%
PROFIT_LOCK_TRIGGER_PCT = 0.010
SLIPPAGE_BUFFER_PCT = 0.0015
DEFAULT_TAKER_FEE_RATE = 0.0005

# Tahap 2: Trailing Stop aktif mengawal kelanjutan tren setelah melewati +1.2%
TRAILING_ACTIVATION_PCT = 0.012 # Mulai aktif mengekor harga setelah profit +1.2%
TRAILING_CALLBACK_RATE = 0.009  # Jarak ekor trailing normal 0.9% dari puncak harga
TRAILING_TIGHT_PROFIT_PCT = 0.030 # Rapatkan trailing jika profit sudah lari >= +3.0%
TRAILING_TIGHT_CALLBACK = 0.005 # Jarak ekor trailing rapat 0.5% saat RSI jenuh
RSI_OVERBOUGHT_TIGHT = 76.0
RSI_OVERSOLD_TIGHT = 24.0

WIB = timezone(timedelta(hours=7))
NON_CRYPTO = {
    "MU", "NVDA", "TSLA", "AAPL", "AMZN", "MSFT", "GOOGL", "GOOG", "META",
    "AMD", "COIN", "MSTR", "NFLX", "INTC", "PLTR", "SPY", "QQQ", "DIA", "IWM",
    "XAU", "XAG", "XAUT", "PAXG", "EUR", "GBP", "JPY", "NAS100", "SP500",
    "US30", "US100", "US500", "WTI", "BRENT", "NATGAS", "BABA", "NIO",
}
HEAVY_COINS = {"BTC", "ETH"}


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
                and base not in HEAVY_COINS
                and str(c.get("apiStateOpen", "true")).lower() == "true"
            ):
                info[sym] = {
                    "qp": int(c.get("quantityPrecision", 0)),
                    "pp": int(c.get("pricePrecision", 4)),
                    "mq": float(c.get("tradeMinQuantity", 0.0001)),
                    "mu": float(c.get("tradeMinUSDT", 2.0)),
                }
    return info


def fetch_klines(sym, interval, limit=80):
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


def get_active_scalp_coins(contracts, max_notional):
    res = bx_req("GET", "/openApi/swap/v2/quote/ticker")
    cands = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = str(t.get("symbol", "")).upper()
            if sym not in contracts:
                continue
            sp = contracts[sym]
            vol = float(t.get("quoteVolume", 0))
            pct = float(t.get("priceChangePercent", 0))
            last_pr = float(t.get("lastPrice", 0))
            if last_pr <= 0 or vol < MIN_24H_VOLUME_USDT or abs(pct) < MIN_24H_CHANGE_PCT:
                continue
            est_qty = floor_step(max_notional / last_pr, sp["qp"])
            if est_qty < sp["mq"] or (est_qty * last_pr) < sp["mu"]:
                continue
            cands.append((sym, pct, vol))
    cands.sort(key=lambda x: (abs(x[1]), x[2]), reverse=True)
    return cands[:MAX_SCAN_CANDIDATES]


def add_ind(df):
    c, h, l = df["close"], df["high"], df["low"]
    df["e9"] = c.ewm(span=9, adjust=False).mean()
    df["e21"] = c.ewm(span=21, adjust=False).mean()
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
    df["pdi"] = pdi.fillna(0.0)
    df["mdi"] = mdi.fillna(0.0)
    return df


def eval_scalp_setup(sym, pct24, vol24, state):
    df = fetch_klines(sym, "5m", 65)
    if df is None or len(df) < 55:
        return None, "data 5m kurang"

    df = add_ind(df)
    c_prev = df.iloc[-3]
    c_close = df.iloc[-2]
    c_live = df.iloc[-1]

    candle_key = str(c_close["time"])
    if state.get("last_entry_candle", {}).get(sym) == candle_key:
        return None, "sudah entry di candle 5m ini"

    pr = float(c_live["close"])
    atr = float(c_close["atr"])
    adx = float(c_close["adx"])
    pdi = float(c_close["pdi"])
    mdi = float(c_close["mdi"])
    rsi = float(c_close["rsi"])
    vol = float(c_close["volume"])
    vma = float(c_close["vma"])

    if pr <= 0 or atr <= 0 or (atr / pr) < MIN_ATR_PCT:
        return None, "volatilitas 5m terlalu kecil"
    if adx < MIN_ADX_5M:
        return None, f"pasar sideways (ADX {adx:.1f} < {MIN_ADX_5M:.0f})"
    if vma <= 0:
        return None, "volume rata-rata nol"

    op1, hi1, lo1, cl1 = (
        float(c_close["open"]), float(c_close["high"]),
        float(c_close["low"]), float(c_close["close"])
    )
    rng1 = hi1 - lo1
    if rng1 <= 0:
        return None, "candle 5m datar"

    body1 = abs(cl1 - op1)
    body_ratio = body1 / rng1
    upper_wick_ratio = (hi1 - max(op1, cl1)) / rng1
    lower_wick_ratio = (min(op1, cl1) - lo1) / rng1
    vol_ratio = vol / vma

    if body_ratio < 0.45 or vol_ratio < 1.15:
        return None, f"candle 5m ragu (body {body_ratio*100:.0f}%, vol {vol_ratio:.1f}x)"

    e9_prev, e21_prev = float(c_prev["e9"]), float(c_prev["e21"])
    e9_now, e21_now = float(c_close["e9"]), float(c_close["e21"])
    e50_now = float(c_close["e50"])

    raw_sl_pct = (ATR_SL_MULT * atr) / pr
    sl_dist = max(MIN_SL_PCT, min(MAX_SL_PCT, raw_sl_pct))

    liq_score = min(math.log10(max(vol24, 1.0)), 9.0) * 3.0
    mom_score = min(vol_ratio, 4.0) * 5.0
    sc = liq_score + mom_score + min(adx, 45.0) + abs(pct24) * 0.4

    bull_candle = (
        cl1 > op1
        and upper_wick_ratio <= 0.30
        and cl1 > float(c_prev["high"])
        and pr >= cl1
    )
    bull_trend = (
        e9_now > e21_now
        and (e9_now - e21_now) >= (e9_prev - e21_prev)
        and cl1 > e50_now
        and pdi > mdi
        and (50.0 <= rsi <= 70.0)
    )

    if bull_candle and bull_trend:
        sl = pr * (1.0 - sl_dist)
        return {
            "sym": sym,
            "setup": "SCALP-5M-LONG",
            "dir": "LONG",
            "side": "BUY",
            "pr": pr,
            "sl": sl,
            "sl_dist": sl_dist,
            "pct24": pct24,
            "vol24": vol24,
            "adx": adx,
            "rsi": rsi,
            "candle_key": candle_key,
            "sc": sc,
        }, f"siap LONG (SL {sl_dist*100:.2f}% | Trailing)"

    bear_candle = (
        cl1 < op1
        and lower_wick_ratio <= 0.30
        and cl1 < float(c_prev["low"])
        and pr <= cl1
    )
    bear_trend = (
        e9_now < e21_now
        and (e21_now - e9_now) >= (e21_prev - e9_prev)
        and cl1 < e50_now
        and mdi > pdi
        and (30.0 <= rsi <= 50.0)
    )

    if bear_candle and bear_trend:
        sl = pr * (1.0 + sl_dist)
        return {
            "sym": sym,
            "setup": "SCALP-5M-SHORT",
            "dir": "SHORT",
            "side": "SELL",
            "pr": pr,
            "sl": sl,
            "sl_dist": sl_dist,
            "pct24": pct24,
            "vol24": vol24,
            "adx": adx,
            "rsi": rsi,
            "candle_key": candle_key,
            "sc": sc,
        }, f"siap SHORT (SL {sl_dist*100:.2f}% | Trailing)"

    return None, f"tunggu arah candle 5m solid (ADX {adx:.1f}, RSI {rsi:.1f})"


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


def get_latest_rsi5(sym):
    df = fetch_klines(sym, "5m", 30)
    if df is None or len(df) < 18:
        return None
    df = add_ind(df)
    return float(df.iloc[-2]["rsi"])


def open_pos(sig, av, contracts, state):
    sym = sig["sym"]
    sp = contracts[sym]
    lev = DEFAULT_LEVERAGE

    real_fee = get_taker_fee_rate(sym)
    fee_roundtrip = real_fee * 2.0
    sl_dist = sig["sl_dist"]

    sl_price = (
        sig["pr"] * (1.0 - sl_dist)
        if sig["dir"] == "LONG"
        else sig["pr"] * (1.0 + sl_dist)
    )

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

    ideal_margin_pct = RISK_BUDGET_PCT / ((sl_dist + fee_roundtrip) * lev)
    used_margin_pct = min(MAX_MARGIN_CAP, max(0.35, ideal_margin_pct))

    rq = (av * used_margin_pct * lev) / sig["pr"]
    qty = floor_step(rq, sp["qp"])

    if qty < sp["mq"] or (qty * sig["pr"]) < sp["mu"]:
        used_margin_pct = MAX_MARGIN_CAP
        rq = (av * used_margin_pct * lev) / sig["pr"]
        qty = floor_step(rq, sp["qp"])

    if qty < sp["mq"] or (qty * sig["pr"]) < sp["mu"]:
        print(f"[SKIP] {sym} min order tidak cukup untuk saldo ${av:.2f}")
        return False

    ord_res = send_ord(
        {"symbol": sym, "side": sig["side"], "type": "MARKET", "quantity": qty},
        sig["dir"],
    )
    if ord_res.get("code") != 0:
        print(f"[GAGAL ENTRY] {sym}: {ord_res}")
        return False

    cs = "SELL" if sig["dir"] == "LONG" else "BUY"
    pp = sp["pp"]

    # 1. Pasang Stop Loss Dinamis Awal
    send_ord(
        {
            "symbol": sym,
            "side": cs,
            "type": "STOP_MARKET",
            "stopPrice": f"{sl_price:.{pp}f}",
            "quantity": qty,
            "workingType": "MARK_PRICE",
        },
        sig["dir"],
    )

    # 2. Pasang Trailing Stop (Aktif setelah +1.2% agar profit bisa lari tanpa batas kaku)
    act_price = (
        sig["pr"] * (1.0 + TRAILING_ACTIVATION_PCT)
        if sig["dir"] == "LONG"
        else sig["pr"] * (1.0 - TRAILING_ACTIVATION_PCT)
    )
    send_ord(
        {
            "symbol": sym,
            "side": cs,
            "type": "TRAILING_STOP_MARKET",
            "activationPrice": f"{act_price:.{pp}f}",
            "priceRate": TRAILING_CALLBACK_RATE,
            "quantity": qty,
            "workingType": "MARK_PRICE",
        },
        sig["dir"],
    )

    state["active_trade"] = {
        "symbol": sym,
        "direction": sig["dir"],
        "open_ts": int(time.time()),
        "profit_locked": False,
        "locked_price": None,
        "trailing_tight": False,
    }
    state.setdefault("last_entry_candle", {})[sym] = sig["candle_key"]
    save_state(state)

    notional = qty * sig["pr"]
    est_fee_usdt = notional * fee_roundtrip
    print(
        f"[ENTRY] {sig['setup']} {sym} ({sig['dir']}) | Entry: {sig['pr']} | "
        f"SL: {sl_price:.{pp}f} (-{sl_dist*100:.2f}%) | "
        f"Trailing Aktif: {act_price:.{pp}f} (Callback {TRAILING_CALLBACK_RATE*100:.1f}%) | "
        f"Margin: ${notional/lev:.2f} ({int(used_margin_pct*100)}% x {lev}x) | Est. Fee: ~${est_fee_usdt:.4f}"
    )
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
            "symbol": sym,
            "direction": d,
            "open_ts": int(time.time()),
            "profit_locked": False,
            "locked_price": None,
            "trailing_tight": False,
        }
        state["active_trade"] = meta
        save_state(state)

    mv = ((mp - ep) / ep) if d == "LONG" else ((ep - mp) / ep)
    pp = contracts.get(sym, {}).get("pp", 4)
    cs = "SELL" if d == "LONG" else "BUY"

    # Tahap 1: Geser SL ke BEP + Fee + Bantalan Profit begitu profit >= +1.0%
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
                "symbol": sym,
                "side": cs,
                "type": "STOP_MARKET",
                "stopPrice": f"{lock_price:.{pp}f}",
                "quantity": amt,
                "workingType": "MARK_PRICE",
            },
            d,
        )
        if res.get("code") == 0:
            meta["profit_locked"] = True
            meta["locked_price"] = round(lock_price, pp)
            state["active_trade"] = meta
            save_state(state)
            print(
                f"[PROFIT LOCKED] {sym} ({d}) | Entry: {ep} | SL Aman (+Fee): {lock_price:.{pp}f}"
            )
            return

    # Tahap 2: Jika tren lari kencang (>= +3.0%) & RSI sudah jenuh, rapatkan trailing ke 0.5%
    if not meta.get("trailing_tight") and mv >= TRAILING_TIGHT_PROFIT_PCT:
        rsi5 = get_latest_rsi5(sym)
        is_exhausted = (
            rsi5 is not None
            and (
                (d == "LONG" and rsi5 >= RSI_OVERBOUGHT_TIGHT)
                or (d == "SHORT" and rsi5 <= RSI_OVERSOLD_TIGHT)
            )
        )
        if is_exhausted:
            cancel_trailing_orders(sym, orders)
            res = send_ord(
                {
                    "symbol": sym,
                    "side": cs,
                    "type": "TRAILING_STOP_MARKET",
                    "activationPrice": f"{mp:.{pp}f}",
                    "priceRate": TRAILING_TIGHT_CALLBACK,
                    "quantity": amt,
                    "workingType": "MARK_PRICE",
                },
                d,
            )
            if res.get("code") == 0:
                meta["trailing_tight"] = True
                state["active_trade"] = meta
                save_state(state)
                print(
                    f"[TRAILING DIRAPATKAN] {sym} ({d}) | Profit: {mv*100:+.2f}% | RSI5: {rsi5:.1f} | Callback: {TRAILING_TIGHT_CALLBACK*100:.1f}%"
                )
                return

    print(f"[KAWAL TRAILING] {sym} ({d}) Entry={ep} | Mark={mp} ({mv * 100:+.2f}%)")


def write_rep(av, eq, cnt, dd, radar):
    radar_lines = (
        "\n".join(radar[:3]) if radar else "- Belum ada kandidat volume > 1M yang lolos"
    )
    lines = [
        "==========================================",
        "  LAPORAN BOT SCALPING 5M (LOCK+TRAILING) ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Saldo Tersedia  : {av:.4f} USDT",
        f"Ekuitas Saat Ini: {eq:.4f} USDT",
        f"Perubahan Harian: {dd:+.2f}%",
        f"Slot Aktif      : {cnt}/{MAX_SLOTS} (Max {int(MAX_MARGIN_CAP * 100)}% x {DEFAULT_LEVERAGE}x | Risk {int(RISK_BUDGET_PCT * 100)}%)",
        f"Proteksi Profit : Lock Fee +{PROFIT_LOCK_TRIGGER_PCT*100:.1f}% | Trail Aktif +{TRAILING_ACTIVATION_PCT*100:.1f}% ({TRAILING_CALLBACK_RATE*100:.1f}% -> {TRAILING_TIGHT_CALLBACK*100:.1f}%)",
        "3 Kandidat Teratas:",
        radar_lines,
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    print(f"=== BOT SCALPING 5M LOCK+TRAILING ({now_wib()}) ===")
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
        print(f"[CLEANUP] Posisi {psym} ({prev.get('direction', '')}) selesai, sisa order dibersihkan.")

    if dd <= -(DAILY_DRAWDOWN_LIMIT * 100):
        write_rep(av, eq, 0, dd, ["- Batas rugi harian tercapai"])
        return

    if av < 1.0:
        print(f"[STOP] Saldo tersedia (${av:.2f}) terlalu kecil untuk futures.")
        write_rep(av, eq, 0, dd, ["- Saldo di bawah $1"])
        return

    max_notional = av * MAX_MARGIN_CAP * DEFAULT_LEVERAGE
    best = None
    radar = []

    for sym, pct, vol in get_active_scalp_coins(contracts, max_notional):
        sig, reason = eval_scalp_setup(sym, pct, vol, state)
        radar.append(f"- {sym} ({pct:+.2f}%, vol ${vol / 1e6:.2f}M): {reason}")
        if sig and (best is None or sig["sc"] > best["sc"]):
            best = sig
        time.sleep(0.05)

    if best:
        open_pos(best, av, contracts, state)
    else:
        print("[HOLD] Belum ada sinyal scalping 5m. Pantauan teratas:")
        for line in radar[:3]:
            print(line)

    write_rep(av, eq, len(get_positions()), dd, radar)


if __name__ == "__main__":
    main()
