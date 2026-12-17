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
MAX_SCAN_CANDIDATES = 15
MIN_ATR_PCT = 0.0045
TRAILING_ACTIVATION_PCT = 0.040
TRAILING_CALLBACK_RATE = 0.035
DEFAULT_LEVERAGE = 4
LEVERAGE_MAP = {"BTC-USDT": 5, "ETH-USDT": 5}
WIB = timezone(timedelta(hours=7))
NON_CRYPTO = {"MU","NVDA","TSLA","AAPL","AMZN","MSFT","GOOGL","GOOG","META","AMD","COIN","MSTR","NFLX","INTC","PLTR","SPY","QQQ","DIA","IWM","XAU","XAG","PAXG","EUR","GBP","JPY","NAS100","SP500","US30","US100","US500","WTI","BRENT","NATGAS","BABA","NIO"}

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

def send_tg(msg):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = "https://" + "api." + f"telegram.org/bot{TG_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TG_CHAT_ID, "text": msg}, timeout=10)
    except Exception:
        pass

def sign_params(params):
    q = "&".join(f"{k}={urllib.parse.quote(str(params[k]), safe='')}" for k in sorted(params.keys()))
    sig = hmac.new(SECRET_KEY.encode("utf-8"), q.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{query if False else q}&signature={sig}"

def bx_req(method, path, params=None, signed=False):
    params = params or {}
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 10000
        url = f"{BASE_URL}{path}?{sign_params(params)}"
    else:
        q = urllib.parse.urlencode(params)
        url = f"{BASE_URL}{path}?{q}" if q else f"{BASE_URL}{path}"
    try:
        return requests.request(method, url, headers=headers, timeout=15).json()
    except Exception as e:
        return {"code": -1, "msg": str(e)}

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
        return [p for p in res.get("data", []) if abs(float(p.get("positionAmt", 0))) > 0]
    return []

def get_orders(sym):
    res = bx_req("GET", "/openApi/swap/v2/trade/openOrders", {"symbol": sym}, signed=True)
    return res.get("data", {}).get("orders", []) if res.get("code") == 0 else []

def get_contracts():
    res = bx_req("GET", "/openApi/swap/v2/quote/contracts")
    info = {}
    if res.get("code") == 0:
        for c in res.get("data", []):
            sym = str(c.get("symbol", "")).upper()
            base = sym.split("-")[0]
            if sym.endswith("-USDT") and int(c.get("status", 1)) == 1 and base not in NON_CRYPTO and str(c.get("apiStateOpen", "true")).lower() == "true":
                info[sym] = {"qp": int(c.get("quantityPrecision", 0)), "pp": int(c.get("pricePrecision", 4)), "mq": float(c.get("tradeMinQuantity", 0.0001)), "mu": float(c.get("tradeMinUSDT", 5.0))}
    return info

def fetch_klines(sym, interval, limit=100):
    res = bx_req("GET", "/openApi/swap/v3/quote/klines", {"symbol": sym, "interval": interval, "limit": limit})
    if res.get("code") != 0 or not res.get("data"):
        return None
    df = pd.DataFrame(res["data"])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    return df.sort_values("time").reset_index(drop=True)

def is_new_7d(sym):
    df = fetch_klines(sym, "1d", 15)
    if df is None or df.empty or len(df) > MAX_LISTING_DAYS:
        return False, 999
    ts = float(df.iloc[0]["time"])
    if ts > 1e12:
        ts /= 1000.0
    age = (time.time() - ts) / 86400.0
    return age <= (MAX_LISTING_DAYS + 0.25), round(age, 1)

def get_new_movers(contracts):
    res = bx_req("GET", "/openApi/swap/v2/quote/ticker")
    cands = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = t.get("symbol", "")
            if sym in contracts:
                vol, pct = float(t.get("quoteVolume", 0)), float(t.get("priceChangePercent", 0))
                if vol >= MIN_24H_VOLUME_USDT and abs(pct) >= 4.0:
                    cands.append((sym, pct, vol))
    cands.sort(key=lambda x: (abs(x[1]), x[2]), reverse=True)
    out = []
    for sym, pct, _ in cands[:70]:
        ok, age = is_new_7d(sym)
        if ok:
            out.append((sym, pct, age))
            if len(out) >= MAX_SCAN_CANDIDATES:
                break
        time.sleep(0.05)
    return out
def add_ind(df):
    c, h, l = df["close"], df["high"], df["low"]
    df["e20"] = c.ewm(span=20, adjust=False).mean()
    df["e50"] = c.ewm(span=50, adjust=False).mean()
    df["vma"] = df["volume"].rolling(20, min_periods=3).mean()
    d = c.diff()
    g = d.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    ls = (-d.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    df["rsi"] = (100 - (100 / (1 + g / ls.replace(0, np.nan)))).fillna(50.0)
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    atrs = df["atr"].replace(0, np.nan)
    pdi = 100 * (pd.Series(pdm).ewm(alpha=1/14, adjust=False).mean() / atrs)
    mdi = 100 * (pd.Series(mdm).ewm(alpha=1/14, adjust=False).mean() / atrs)
    dx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).fillna(0.0)
    df["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    df["pdi"], df["mdi"] = pdi.fillna(0.0), mdi.fillna(0.0)
    return df

def eval_setup(sym, pct24, age):
    df = fetch_klines(sym, "15m", 96)
    if df is None or len(df) < 40:
        return None
    df = add_ind(df)
    c2, c1, lv = df.iloc[-3], df.iloc[-2], df.iloc[-1]
    pr, o1, cl1, h1, l1 = float(lv["close"]), float(c1["open"]), float(c1["close"]), float(c1["high"]), float(c1["low"])
    e20, e50, e20l = float(c1["e20"]), float(c1["e50"]), float(lv["e20"])
    atr, adx, rsi = float(c1["atr"]), float(c1["adx"]), float(c1["rsi"])
    vol, vma = float(c1["volume"]), float(c1["vma"])
    if pr <= 0 or atr <= 0 or (atr / pr) < MIN_ATR_PCT or adx < 22.0 or vma <= 0:
        return None
    rng, body, vr = h1 - l1, abs(cl1 - o1), vol / vma
    if rng <= 0 or (body / rng) < 0.42 or rng > 2.2 * atr or not (0.90 <= vr <= 3.20):
        return None

    win = df.iloc[-34:-2]
    prior, pb = win.iloc[:22], win.iloc[22:]
    maj_h, maj_l = float(prior["high"].max()), float(prior["low"].min())
    pb_h, pb_l = float(pb["high"].max()), float(pb["low"].min())
    if maj_h <= maj_l:
        return None
    pos = (pr - maj_l) / (maj_h - maj_l)

    if (pb_h < maj_h) and ((pb_h - pb_l) >= 0.8 * atr) and (pb_h >= e20 - 0.3 * atr) and (pos >= 0.25):
        if (e20 < e50) and (cl1 < e20) and (pr < e20l) and (c1["mdi"] > c1["pdi"]) and (cl1 < o1) and (cl1 < float(c2["low"])) and (pr <= cl1) and (35.0 <= rsi <= 58.0):
            sl = max(pb_h + 0.35 * atr, pr * 1.015)
            sld = sl - pr
            if (sld / pr) <= MAX_SL_DISTANCE_PCT:
                tp = max(pr - max(sld * 2.4, 3.0 * atr), pr * 0.55)
                return {"sym": sym, "setup": "PULLBACK-SHORT", "dir": "SHORT", "side": "SELL", "pr": pr, "sl": sl, "tp": tp, "age": age, "adx": adx, "rsi": rsi, "sc": adx + vr * 6.0 + pos * 20.0}

    if (pct24 <= 65.0) and (pb_l > maj_l) and ((pb_h - pb_l) >= 0.8 * atr) and (pb_l <= e20 + 0.3 * atr) and (pos <= 0.75):
        if (e20 > e50) and (cl1 > e20) and (pr > e20l) and (c1["pdi"] > c1["mdi"]) and (cl1 > o1) and (cl1 > float(c2["high"])) and (pr >= cl1) and (42.0 <= rsi <= 65.0):
            sl = min(pb_l - 0.35 * atr, pr * 0.985)
            sld = pr - sl
            if (sld / pr) <= MAX_SL_DISTANCE_PCT:
                tp = pr + max(sld * 2.4, 3.0 * atr)
                return {"sym": sym, "setup": "PULLBACK-LONG", "dir": "LONG", "side": "BUY", "pr": pr, "sl": sl, "tp": tp, "age": age, "adx": adx, "rsi": rsi, "sc": adx + vr * 6.0 + (1.0 - pos) * 20.0}
    return None

def send_ord(params, pside):
    res = bx_req("POST", "/openApi/swap/v2/trade/order", params, signed=True)
    if res.get("code") != 0:
        params["positionSide"] = pside
        if "workingType" in params:
            params["workingType"] = "CONTRACT_PRICE"
        res = bx_req("POST", "/openApi/swap/v2/trade/order", params, signed=True)
    return res

def open_pos(sig, eq, contracts, state):
    sym = sig["sym"]
    sp = contracts[sym]
    lev = LEVERAGE_MAP.get(sym, DEFAULT_LEVERAGE)
    bx_req("POST", "/openApi/swap/v2/trade/marginType", {"symbol": sym, "marginType": "ISOLATED"}, signed=True)
    for s in ["BOTH", "LONG", "SHORT"]:
        bx_req("POST", "/openApi/swap/v2/trade/leverage", {"symbol": sym, "side": s, "leverage": lev}, signed=True)
    rq = (eq * RISK_PER_TRADE * lev) / sig["pr"]
    qty = round(rq, sp["qp"]) if sp["qp"] > 0 else int(rq)
    if qty < sp["mq"] or (qty * sig["pr"]) < sp["mu"]:
        return False
    if send_ord({"symbol": sym, "side": sig["side"], "type": "MARKET", "quantity": qty}, sig["dir"]).get("code") != 0:
        return False
    cs = "SELL" if sig["dir"] == "LONG" else "BUY"
    pp = sp["pp"]
    send_ord({"symbol": sym, "side": cs, "type": "STOP_MARKET", "stopPrice": f"{sig['sl']:.{pp}f}", "quantity": qty, "workingType": "MARK_PRICE"}, sig["dir"])
    send_ord({"symbol": sym, "side": cs, "type": "TAKE_PROFIT_MARKET", "stopPrice": f"{sig['tp']:.{pp}f}", "quantity": qty, "workingType": "MARK_PRICE"}, sig["dir"])
    act = sig["pr"] * (1.0 + TRAILING_ACTIVATION_PCT) if sig["dir"] == "LONG" else sig["pr"] * (1.0 - TRAILING_ACTIVATION_PCT)
    send_ord({"symbol": sym, "side": cs, "type": "TRAILING_STOP_MARKET", "activationPrice": f"{act:.{pp}f}", "priceRate": TRAILING_CALLBACK_RATE, "quantity": qty, "workingType": "MARK_PRICE"}, sig["dir"])
    state["active_trade"] = {"symbol": sym, "direction": sig["dir"], "open_ts": int(time.time())}
    save_state(state)
    print(f"[{sig['setup']}] {sym} ({sig['dir']}) Usia={sig['age']}h Entry={sig['pr']} SL={sig['sl']:.{pp}f}")
    send_tg(f"{sig['setup']}: {sym} ({sig['dir']})\nUsia: {sig['age']}h | Entry: {sig['pr']}\nSL: {sig['sl']:.{pp}f} | TP: {sig['tp']:.{pp}f}")
    return True

def manage_pos(pos, state):
    sym = pos.get("symbol")
    amt, ep = float(pos.get("positionAmt", 0)), float(pos.get("avgPrice", 0))
    mp = float(pos.get("markPrice", ep))
    ps = pos.get("positionSide", "BOTH")
    d = ps if ps in ("LONG", "SHORT") else ("LONG" if amt > 0 else "SHORT")
    orders = get_orders(sym)
    sl_ord = [o for o in orders if "STOP" in o.get("type", "") and "PROFIT" not in o.get("type", "") and "TRAILING" not in o.get("type", "")]
    if not sl_ord:
        print(f"[MANUAL LOCK] {sym} posisi manual tanpa SL bot.")
        return
    meta = state.get("active_trade", {})
    if meta.get("symbol") != sym:
        meta = {"symbol": sym, "direction": d, "open_ts": int(time.time())}
        state["active_trade"] = meta
        save_state(state)
    hrs = (time.time() - float(meta.get("open_ts", time.time()))) / 3600.0
    mv = ((mp - ep) / ep) if d == "LONG" else ((ep - mp) / ep)
    if hrs >= MAX_STAGNANT_HOURS and (-0.01 <= mv <= 0.01):
        cs = "SELL" if d == "LONG" else "BUY"
        if send_ord({"symbol": sym, "side": cs, "type": "MARKET", "quantity": abs(amt)}, d).get("code") == 0:
            bx_req("DELETE", "/openApi/swap/v2/trade/allOpenOrders", {"symbol": sym}, signed=True)
            state.pop("active_trade", None)
            save_state(state)
            print(f"[TIME-STOP] {sym} datar ditutup.")
            return
    print(f"[KAWAL] {sym} ({d}) {hrs:.1f}j | Entry={ep} | Mark={mp} ({mv*100:+.2f}%)")

def write_rep(av, eq, cnt, dd):
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(f"==========================================\n   LAPORAN BOT KOIN BARU <= 7H (TEKNIKAL) \n==========================================\nUPDATE TERAKHIR : {now_wib()}\nSaldo Tersedia  : {av:.4f} USDT\nEkuitas Saat Ini: {eq:.4f} USDT\nPerubahan Harian: {dd:+.2f}%\nSlot Aktif      : {cnt}/{MAX_SLOTS} (Alokasi {int(RISK_PER_TRADE*100)}% | Max SL {int(MAX_SL_DISTANCE_PCT*100)}%)\nFilter Wajib    : Listing <= {MAX_LISTING_DAYS}h + Pullback Struktur + 4 Indikator\n==========================================\n")

def main():
    print(f"=== BOT KOIN BARU <= {MAX_LISTING_DAYS}H ({now_wib()}) ===")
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
    print(f"Saldo: {av:.4f} | Ekuitas: {eq:.4f} | Harian: {dd:+.2f}% | Slot: {len(pos)}/{MAX_SLOTS}")
    if len(pos) >= MAX_SLOTS:
        for p in pos:
            manage_pos(p, state)
        write_rep(av, eq, len(pos), dd)
        return
    if state.get("active_trade"):
        state.pop("active_trade", None)
        save_state(state)
    if dd <= -(DAILY_DRAWDOWN_LIMIT * 100):
        write_rep(av, eq, 0, dd)
        return
    best = None
    for sym, pct, age in get_new_movers(contracts):
        sig = eval_setup(sym, pct, age)
        if sig and (best is None or sig["sc"] > best["sc"]):
            best = sig
        time.sleep(0.08)
    if best:
        open_pos(best, eq, contracts, state)
    else:
        print(f"[HOLD] Belum ada koin baru <= {MAX_LISTING_DAYS}h yang memenuhi pullback & 4 teknikal.")
    write_rep(av, eq, len(get_positions()), dd)

if __name__ == "__main__":
    main()
