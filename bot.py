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
RISK_BUDGET_PCT = 0.045         # Target maksimal rugi per trade = 4.5% dari saldo
DEFAULT_LEVERAGE = 3            # Leverage 3x agar tahan ayunan candle 15m koin liar
DAILY_DRAWDOWN_LIMIT = 0.25

# Syarat Likuiditas & Saringan Awal Pasar
MIN_24H_VOLUME_USDT = 1_000_000.0
MIN_24H_CHANGE_PCT = 5.0
MAX_SCAN_CANDIDATES = 15

# ==============================================================================
# DETEKTOR KEAKTIFAN REAL-TIME TIMEFRAME 15 MENIT (15m)
# ==============================================================================
TIMEFRAME = "15m"
MIN_LAST_15M_SWING = 0.0080     # Lebar 1 candle 15m terakhir >= 0.80% (tolak koin baru diam)
MIN_RECENT_1H_SWING = 0.0095    # Rata-rata lebar 4 candle 15m (1 jam terakhir) >= 0.95%
MIN_RECENT_6H_MOVE = 0.055      # Dalam 6 jam terakhir (24 candle 15m) minimal gerak >= 5.5%
MIN_ENERGY_RETENTION = 0.55     # Kecepatan 1 jam terakhir minimal 55% dari puncak 6 jam
MIN_LIVE_VOL_RATIO = 0.65       # Volume 1 jam terakhir minimal 65% dari rata-rata normalnya
MAX_CONSECUTIVE_SL = 2          # Lepas kunci jika terkena 2x SL beruntun di koin yang sama
MIN_ADX_TREND = 20.0            # Minimal ADX khusus untuk Mode Lanjutan Tren Satu Arah

# Batas Keamanan SL & Trailing Adaptif (Timeframe 15m)
MIN_SL_PCT = 0.015              # Minimal jarak SL 1.5%
MAX_SL_PCT = 0.042              # Maksimal jarak SL 4.2%
SLIPPAGE_BUFFER_PCT = 0.0015
DEFAULT_TAKER_FEE_RATE = 0.0005

RSI_OVERBOUGHT_TIGHT = 76.0
RSI_OVERSOLD_TIGHT = 24.0

WIB = timezone(timedelta(hours=7))
NON_CRYPTO = {
    "MU", "NVDA", "TSLA", "AAPL", "AMZN", "MSFT", "GOOGL", "GOOG", "META",
    "AMD", "COIN", "MSTR", "NFLX", "INTC", "PLTR", "SPY", "QQQ", "DIA", "IWM",
    "XAU", "XAG", "XAUT", "PAXG", "EUR", "GBP", "JPY", "NAS100", "SP500",
    "US30", "US100", "US500", "WTI", "BRENT", "NATGAS", "BABA", "NIO",
}
EXCLUDED_MAJOR_COINS = {"BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "TRX", "LTC", "TON", "AVAX"}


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
                and base not in EXCLUDED_MAJOR_COINS
                and str(c.get("apiStateOpen", "true")).lower() == "true"
            ):
                info[sym] = {
                    "qp": int(c.get("quantityPrecision", 0)),
                    "pp": int(c.get("pricePrecision", 4)),
                    "mq": float(c.get("tradeMinQuantity", 0.0001)),
                    "mu": float(c.get("tradeMinUSDT", 2.0)),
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


def add_ind(df):
    c, h, l = df["close"], df["high"], df["low"]
    df["e9"] = c.ewm(span=9, adjust=False).mean()
    df["e21"] = c.ewm(span=21, adjust=False).mean()
    df["e50"] = c.ewm(span=50, adjust=False).mean()
    df["vma"] = df["volume"].rolling(20, min_periods=5).mean()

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


def candle_fingerprint(row):
    """Menerjemahkan 1 candle 15m menjadi sidik jari fisik"""
    op, hi, lo, cl = float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])
    vol = float(row["volume"])
    vma = float(row["vma"]) if not pd.isna(row["vma"]) and float(row["vma"]) > 0 else vol
    rng = hi - lo
    if rng <= 0:
        return "D"
    body = abs(cl - op)
    body_r = body / rng
    up_r = (hi - max(op, cl)) / rng
    lo_r = (min(op, cl) - lo) / rng
    vol_r = vol / vma if vma > 0 else 1.0

    if up_r >= 0.45 and body_r < 0.40:
        return "EA"  # Ekor atas panjang (penolakan pucuk)
    if lo_r >= 0.45 and body_r < 0.40:
        return "EB"  # Ekor bawah panjang (pantulan dasar)
    if body_r < 0.25:
        return "D"   # Doji / badan tipis ragu-ragu
    if cl > op:
        return "H+" if (body_r >= 0.52 and vol_r >= 1.10) else "H"
    return "M+" if (body_r >= 0.52 and vol_r >= 1.10) else "M"


def learn_single_candle_history(win_18h, sl_long_pct, sl_short_pct):
    """
    Cukup 1 candle 15m pemicu terakhir (c_close), dicocokkan langsung dengan
    jejak 18 jam terakhir (72 candle 15m) pada koin ini:
    - Tidak perlu menunggu 2 atau 3 candle selesai berurutan
    - Mengecek apakah tiap kali candle tipe ini muncul, 1-2 candle 15m berikutnya
      terbukti bergerak bersih > 1.2% tanpa menyentuh SL
    """
    n = len(win_18h)
    if n < 20:
        return None, "D", "data riwayat 15m kurang"

    prints = [candle_fingerprint(win_18h.iloc[i]) for i in range(n)]
    trigger_fp = prints[-1]

    if trigger_fp == "D":
        return None, trigger_fp, "candle 15m terakhir Doji tipis (tunggu candle kuat)"

    long_wins = 0
    short_wins = 0
    total_matches = 0
    best_up_list = []
    best_dn_list = []

    for i in range(0, n - 3):
        if prints[i] != trigger_fp:
            continue

        total_matches += 1
        entry_ref = float(win_18h.iloc[i]["close"])
        if entry_ref <= 0:
            continue

        # Ukur pergerakan 1-2 candle 15m (15-30 menit) setelah candle pemicu
        future_slice = win_18h.iloc[i + 1 : i + 3]
        max_up = (float(future_slice["high"].max()) - entry_ref) / entry_ref
        max_dn = (entry_ref - float(future_slice["low"].min())) / entry_ref
        end_ret = (float(future_slice.iloc[-1]["close"]) - entry_ref) / entry_ref

        if max_up >= 0.012 and max_dn < sl_long_pct and end_ret > 0.005:
            long_wins += 1
            best_up_list.append(max_up)

        if max_dn >= 0.012 and max_up < sl_short_pct and end_ret < -0.005:
            short_wins += 1
            best_dn_list.append(max_dn)

    if total_matches < 2:
        return None, trigger_fp, f"candle [{trigger_fp}] baru muncul {total_matches}x di 18j"

    long_rate = long_wins / total_matches
    short_rate = short_wins / total_matches

    if long_wins >= 2 and long_rate >= 0.55 and long_wins > short_wins:
        avg_up = float(np.mean(best_up_list)) * 100
        return (
            "LONG",
            trigger_fp,
            f"1-candle [{trigger_fp}] terbukti LONG ({long_wins}/{total_matches}x = {long_rate*100:.0f}%, avg +{avg_up:.1f}%)",
        )

    if short_wins >= 2 and short_rate >= 0.55 and short_wins > long_wins:
        avg_dn = float(np.mean(best_dn_list)) * 100
        return (
            "SHORT",
            trigger_fp,
            f"1-candle [{trigger_fp}] terbukti SHORT ({short_wins}/{total_matches}x = {short_rate*100:.0f}%, avg -{avg_dn:.1f}%)",
        )

    return (
        None,
        trigger_fp,
        f"candle [{trigger_fp}] belum konsisten ({long_wins}L/{short_wins}S dari {total_matches}x)",
    )


def learn_coin_rhythm_15m(df):
    """
    Mempelajari ritme koin di timeframe 15 menit (15m):
    - 18 jam terakhir (72 candle 15m) untuk jejak kebiasaan 1-candle
    - 6 jam terakhir (24 candle 15m) untuk deteksi keaktifan & tipe gerakan
    - 1 jam terakhir (4 candle 15m) & 15 menit terakhir (1 candle 15m) untuk deteksi DIAM/LAMBAT
    """
    c_close = df.iloc[-2]
    c_live = df.iloc[-1]
    pr = float(c_live["close"])
    atr = float(c_close["atr"])
    atr_pct = (atr / pr) if pr > 0 else 0.0

    # 72 candle 15m yang sudah tutup = 18 jam terakhir
    win_18h = df.iloc[-74:-2].copy().reset_index(drop=True)
    win_18h["rng_pct"] = (win_18h["high"] - win_18h["low"]) / win_18h["close"]

    # 24 candle 15m terakhir = 6 jam terakhir
    win_6h = win_18h.iloc[-24:].copy().reset_index(drop=True)
    # 12 candle 15m terakhir = 3 jam terakhir
    win_3h = win_18h.iloc[-12:].copy().reset_index(drop=True)
    # 4 candle 15m terakhir = 1 jam terakhir
    last_1h = win_18h.iloc[-4:]
    # 1 candle 15m terakhir = 15 menit terakhir
    last_15m = win_18h.iloc[-1]

    swing_15m = float(last_15m["rng_pct"])
    swing_1h = float(last_1h["rng_pct"].mean())

    rolling_4_max = float(win_6h["rng_pct"].rolling(4).mean().max())
    energy_retention = (swing_1h / rolling_4_max) if rolling_4_max > 0 else 1.0

    hi_6h = float(win_6h["high"].max())
    lo_6h = float(win_6h["low"].min())
    range_6h_pct = ((hi_6h - lo_6h) / lo_6h) if lo_6h > 0 else 0.0

    # Klasifikasi Tipe Koin dalam 3 jam terakhir (12 candle 15m): Satu Arah Ekstrem vs Bolak-Balik Ekstrem
    start_3h = float(win_3h.iloc[0]["open"])
    hi_3h = float(win_3h["high"].max())
    lo_3h = float(win_3h["low"].min())
    range_3h = hi_3h - lo_3h
    net_3h = ((pr - start_3h) / start_3h) if start_3h > 0 else 0.0
    directional_efficiency = (abs(pr - start_3h) / range_3h) if range_3h > 0 else 0.0

    if directional_efficiency >= 0.56 and net_3h >= 0.045:
        coin_mode = "ONE_WAY_UP"
        behavior_label = f"NAIK TERUS EKSTREM (+{net_3h*100:.1f}% / 3j)"
    elif directional_efficiency >= 0.56 and net_3h <= -0.045:
        coin_mode = "ONE_WAY_DOWN"
        behavior_label = f"TURUN TERUS EKSTREM ({net_3h*100:.1f}% / 3j)"
    else:
        coin_mode = "TWO_WAY_SWING"
        behavior_label = f"AYUNAN NAIK-TURUN EKSTREM (Rentang {range_6h_pct*100:.1f}% / 6j)"

    vol_1h = float(last_1h["volume"].mean())
    vol_prev = float(win_6h.iloc[:-4]["volume"].mean())
    vol_rhythm = (vol_1h / vol_prev) if vol_prev > 0 else 1.0

    upper_wicks_pct = (win_6h["high"] - win_6h[["open", "close"]].max(axis=1)) / win_6h["close"]
    lower_wicks_pct = (win_6h[["open", "close"]].min(axis=1) - win_6h["low"]) / win_6h["close"]
    typical_upper_wick = float(np.percentile(upper_wicks_pct, 80))
    typical_lower_wick = float(np.percentile(lower_wicks_pct, 80))

    is_awake = (
        range_6h_pct >= MIN_RECENT_6H_MOVE
        and swing_1h >= MIN_RECENT_1H_SWING
        and swing_15m >= MIN_LAST_15M_SWING
        and energy_retention >= MIN_ENERGY_RETENTION
        and vol_rhythm >= MIN_LIVE_VOL_RATIO
    )

    if not is_awake:
        if swing_15m < MIN_LAST_15M_SWING:
            wake_status = f"DIAM / LAMBAT (candle 15m terakhir mengecil {swing_15m*100:.2f}%)"
        elif swing_1h < MIN_RECENT_1H_SWING:
            wake_status = f"DIAM / LAMBAT (ayunan 1j cuma {swing_1h*100:.2f}%)"
        elif energy_retention < MIN_ENERGY_RETENTION:
            wake_status = f"MULAI DIAM (kecepatan 1j turun ke {energy_retention*100:.0f}% dari puncak 6j)"
        elif vol_rhythm < MIN_LIVE_VOL_RATIO:
            wake_status = f"SEPI / LAMBAT (volume 1j turun ke {vol_rhythm*100:.0f}%)"
        else:
            wake_status = f"KURANG EKSTREM (rentang 6j cuma {range_6h_pct*100:.1f}%)"
    else:
        wake_status = (
            f"AKTIF {behavior_label} | Lebar 15m/1j: {swing_15m*100:.2f}%/{swing_1h*100:.2f}%"
        )

    live_pace = max(swing_15m, swing_1h)
    sl_long_pct = max(MIN_SL_PCT, min(MAX_SL_PCT, max(1.35 * live_pace, typical_lower_wick * 1.40)))
    sl_short_pct = max(MIN_SL_PCT, min(MAX_SL_PCT, max(1.35 * live_pace, typical_upper_wick * 1.40)))

    lock_trigger_pct = max(0.012, min(0.025, live_pace * 1.25))
    trail_act_pct = lock_trigger_pct + 0.004
    trail_callback = max(0.010, min(0.020, max(live_pace * 0.95, max(typical_upper_wick, typical_lower_wick) * 1.10)))
    trail_tight_callback = max(0.006, trail_callback * 0.55)

    return {
        "is_awake": is_awake,
        "wake_status": wake_status,
        "coin_mode": coin_mode,
        "behavior_label": behavior_label,
        "win_18h": win_18h,
        "swing_15m": swing_15m,
        "swing_1h": swing_1h,
        "range_6h_pct": range_6h_pct,
        "energy_retention": energy_retention,
        "atr_pct": atr_pct,
        "typical_upper_wick": typical_upper_wick,
        "typical_lower_wick": typical_lower_wick,
        "vol_rhythm": vol_rhythm,
        "sl_long_pct": sl_long_pct,
        "sl_short_pct": sl_short_pct,
        "lock_trigger_pct": lock_trigger_pct,
        "trail_act_pct": trail_act_pct,
        "trail_callback": trail_callback,
        "trail_tight_callback": trail_tight_callback,
    }


def find_wildest_coin(contracts, max_notional, exclude_syms=None):
    exclude_syms = exclude_syms or set()
    res = bx_req("GET", "/openApi/swap/v2/quote/ticker")
    cands = []
    if res.get("code") == 0:
        for t in res.get("data", []):
            sym = str(t.get("symbol", "")).upper()
            if sym not in contracts or sym in exclude_syms:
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
            pre_score = (math.log10(max(vol, 1.0)) * 12.0) + min(abs(pct), 120.0)
            cands.append((sym, pct, vol, pre_score))

    cands.sort(key=lambda x: x[3], reverse=True)

    best_pick = None
    best_live_score = -1.0

    for sym, pct, vol, _ in cands[:MAX_SCAN_CANDIDATES]:
        df = fetch_klines(sym, TIMEFRAME, 95)
        if df is None or len(df) < 76:
            continue
        df = add_ind(df)
        rhythm = learn_coin_rhythm_15m(df)

        if not rhythm["is_awake"]:
            continue

        live_score = (
            (rhythm["swing_15m"] * 2200.0)
            + (rhythm["swing_1h"] * 1800.0)
            + (rhythm["range_6h_pct"] * 150.0)
            + (math.log10(max(vol, 1.0)) * 5.0)
        )
        if live_score > best_live_score:
            best_live_score = live_score
            best_pick = (sym, pct, vol, rhythm)
        time.sleep(0.05)

    return best_pick


def analyze_locked_coin(sym, state):
    """
    Memantau 1 koin terkunci pada timeframe 15m:
    1. Jika candle 15m terakhir mengecil/diam -> UNLOCK otomatis
    2. Jika Tipe ONE_WAY (Naik/Turun Terus Ekstrem) -> Ikut gelombang arus utama
    3. Jika Tipe TWO_WAY (Ayunan Naik-Turun Ekstrem) -> Langsung tembak berdasarkan
       1-candle 15m terakhir yang terbukti berhasil dalam jejak 18 jam koin tersebut
       + konfirmasi harga live saat ini
    """
    df = fetch_klines(sym, TIMEFRAME, 95)
    if df is None or len(df) < 76:
        return True, None, "data candle 15m sementara kurang"

    df = add_ind(df)
    rhythm = learn_coin_rhythm_15m(df)

    if not rhythm["is_awake"]:
        return False, None, rhythm["wake_status"]

    c_prev = df.iloc[-3]
    c_close = df.iloc[-2]
    c_live = df.iloc[-1]

    candle_key = str(c_close["time"])
    if state.get("last_entry_candle", {}).get(sym) == candle_key:
        return True, None, f"{rhythm['wake_status']} | sudah entry di candle 15m ini"

    pr = float(c_live["close"])
    op_live = float(c_live["open"])
    adx = float(c_close["adx"])
    pdi = float(c_close["pdi"])
    mdi = float(c_close["mdi"])
    rsi = float(c_close["rsi"])
    vol = float(c_close["volume"])
    vma = float(c_close["vma"])

    op1, hi1, lo1, cl1 = (
        float(c_close["open"]), float(c_close["high"]),
        float(c_close["low"]), float(c_close["close"])
    )
    rng1 = hi1 - lo1
    if rng1 <= 0 or vma <= 0:
        return True, None, f"candle 15m datar | {rhythm['wake_status']}"

    body_ratio = abs(cl1 - op1) / rng1
    upper_wick_ratio = (hi1 - max(op1, cl1)) / rng1
    lower_wick_ratio = (min(op1, cl1) - lo1) / rng1
    vol_ratio = vol / vma

    coin_mode = rhythm["coin_mode"]

    # ==========================================================================
    # JURUS A: KOIN NAIK TERUS / TURUN TERUS EKSTREM (IKUT GELOMBANG ARUS 15M)
    # ==========================================================================
    if coin_mode in ("ONE_WAY_UP", "ONE_WAY_DOWN"):
        if adx < MIN_ADX_TREND:
            return True, None, f"tren jeda (ADX {adx:.1f}) | {rhythm['wake_status']}"
        if body_ratio < 0.42 or vol_ratio < 1.05:
            return True, None, f"tunggu candle 15m solid (body {body_ratio*100:.0f}%, vol {vol_ratio:.1f}x) | {rhythm['wake_status']}"

        e9_now, e21_now = float(c_close["e9"]), float(c_close["e21"])

        if (
            coin_mode == "ONE_WAY_UP"
            and cl1 > op1
            and upper_wick_ratio <= 0.32
            and cl1 > float(c_prev["high"])
            and pr >= op_live
            and e9_now > e21_now
            and pdi > mdi
            and (48.0 <= rsi <= 76.0)
        ):
            sl_dist = rhythm["sl_long_pct"]
            return True, {
                "sym": sym,
                "setup": "TREND-15M-LONG",
                "dir": "LONG",
                "side": "BUY",
                "pr": pr,
                "sl_dist": sl_dist,
                "rhythm": rhythm,
                "candle_key": candle_key,
            }, f"ENTRY LONG (Arus Naik 15m) | SL {sl_dist*100:.2f}% | {rhythm['wake_status']}"

        if (
            coin_mode == "ONE_WAY_DOWN"
            and cl1 < op1
            and lower_wick_ratio <= 0.32
            and cl1 < float(c_prev["low"])
            and pr <= op_live
            and e9_now < e21_now
            and mdi > pdi
            and (24.0 <= rsi <= 52.0)
        ):
            sl_dist = rhythm["sl_short_pct"]
            return True, {
                "sym": sym,
                "setup": "TREND-15M-SHORT",
                "dir": "SHORT",
                "side": "SELL",
                "pr": pr,
                "sl_dist": sl_dist,
                "rhythm": rhythm,
                "candle_key": candle_key,
            }, f"ENTRY SHORT (Arus Turun 15m) | SL {sl_dist*100:.2f}% | {rhythm['wake_status']}"

        return True, None, f"mengawal arus {coin_mode} (RSI {rsi:.1f}) | {rhythm['wake_status']}"

    # ==========================================================================
    # JURUS B: KOIN AYUNAN NAIK-TURUN EKSTREM (1-CANDLE 15M + JEJAK 18 JAM)
    # ==========================================================================
    pat_dir, trigger_fp, pat_note = learn_single_candle_history(
        rhythm["win_18h"], rhythm["sl_long_pct"], rhythm["sl_short_pct"]
    )

    # Konfirmasi live: harga candle 15m berjalan searah dengan sinyal jejak 18 jam
    if pat_dir == "LONG" and pr >= op_live:
        sl_dist = rhythm["sl_long_pct"]
        return True, {
            "sym": sym,
            "setup": f"JEJAK-15M-LONG[{trigger_fp}]",
            "dir": "LONG",
            "side": "BUY",
            "pr": pr,
            "sl_dist": sl_dist,
            "rhythm": rhythm,
            "candle_key": candle_key,
        }, f"ENTRY LONG ({pat_note}) | SL {sl_dist*100:.2f}% | {rhythm['wake_status']}"

    if pat_dir == "SHORT" and pr <= op_live:
        sl_dist = rhythm["sl_short_pct"]
        return True, {
            "sym": sym,
            "setup": f"JEJAK-15M-SHORT[{trigger_fp}]",
            "dir": "SHORT",
            "side": "SELL",
            "pr": pr,
            "sl_dist": sl_dist,
            "rhythm": rhythm,
            "candle_key": candle_key,
        }, f"ENTRY SHORT ({pat_note}) | SL {sl_dist*100:.2f}% | {rhythm['wake_status']}"

    return True, None, f"analisa 15m: {pat_note} | {rhythm['wake_status']}"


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
    df = fetch_klines(sym, TIMEFRAME, 30)
    if df is None or len(df) < 18:
        return None
    df = add_ind(df)
    return float(df.iloc[-2]["rsi"])


def open_pos(sig, av, contracts, state):
    sym = sig["sym"]
    sp = contracts[sym]
    lev = DEFAULT_LEVERAGE
    rhythm = sig["rhythm"]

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

    act_pct = rhythm["trail_act_pct"]
    cb_rate = round(rhythm["trail_callback"], 4)
    act_price = (
        sig["pr"] * (1.0 + act_pct)
        if sig["dir"] == "LONG"
        else sig["pr"] * (1.0 - act_pct)
    )
    send_ord(
        {
            "symbol": sym,
            "side": cs,
            "type": "TRAILING_STOP_MARKET",
            "activationPrice": f"{act_price:.{pp}f}",
            "priceRate": cb_rate,
            "quantity": qty,
            "workingType": "MARK_PRICE",
        },
        sig["dir"],
    )

    state["active_trade"] = {
        "symbol": sym,
        "direction": sig["dir"],
        "entry_price": sig["pr"],
        "open_ts": int(time.time()),
        "profit_locked": False,
        "locked_price": None,
        "trailing_tight": False,
        "lock_trigger_pct": rhythm["lock_trigger_pct"],
        "trail_tight_callback": round(rhythm["trail_tight_callback"], 4),
    }
    state.setdefault("last_entry_candle", {})[sym] = sig["candle_key"]
    save_state(state)

    notional = qty * sig["pr"]
    est_fee_usdt = notional * fee_roundtrip
    print(
        f"[ENTRY] {sig['setup']} {sym} ({sig['dir']}) | Entry: {sig['pr']} | "
        f"SL 15m: {sl_price:.{pp}f} (-{sl_dist*100:.2f}%) | "
        f"Trailing: {act_price:.{pp}f} (Callback {cb_rate*100:.2f}%) | "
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
            "entry_price": ep,
            "open_ts": int(time.time()),
            "profit_locked": False,
            "locked_price": None,
            "trailing_tight": False,
            "lock_trigger_pct": 0.014,
            "trail_tight_callback": 0.007,
        }
        state["active_trade"] = meta
        save_state(state)

    mv = ((mp - ep) / ep) if d == "LONG" else ((ep - mp) / ep)
    pp = contracts.get(sym, {}).get("pp", 4)
    cs = "SELL" if d == "LONG" else "BUY"
    lock_trigger = float(meta.get("lock_trigger_pct", 0.014))
    tight_cb = float(meta.get("trail_tight_callback", 0.007))

    if not meta.get("profit_locked") and mv >= lock_trigger:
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

    if not meta.get("trailing_tight") and mv >= (lock_trigger * 2.5):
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
                    "symbol": sym,
                    "side": cs,
                    "type": "TRAILING_STOP_MARKET",
                    "activationPrice": f"{mp:.{pp}f}",
                    "priceRate": tight_cb,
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
                    f"[TRAILING DIRAPATKAN] {sym} ({d}) | Profit: {mv*100:+.2f}% | RSI15: {rsi15:.1f} | Callback: {tight_cb*100:.2f}%"
                )
                return

    print(f"[KAWAL 15M] {sym} ({d}) Entry={ep} | Mark={mp} ({mv * 100:+.2f}%)")


def evaluate_closed_trade(prev_trade, eq_before, eq_now, state):
    sym = prev_trade.get("symbol")
    if not sym:
        return
    locked_info = state.get("locked_coin", {})
    if locked_info.get("symbol") != sym:
        return

    if eq_now < eq_before:
        locked_info["loss_streak"] = int(locked_info.get("loss_streak", 0)) + 1
        print(f"[EVALUASI] {sym} ditutup rugi (SL streak: {locked_info['loss_streak']}/{MAX_CONSECUTIVE_SL})")
    else:
        locked_info["loss_streak"] = 0
        print(f"[EVALUASI] {sym} ditutup profit (SL streak di-reset ke 0)")

    state["locked_coin"] = locked_info
    save_state(state)


def write_rep(av, eq, cnt, dd, locked_info, status_lines):
    sym_lock = locked_info.get("symbol", "Belum ada (Mencari koin liar aktif)")
    sl_streak = locked_info.get("loss_streak", 0)
    body_lines = "\n".join(status_lines) if status_lines else "- Menunggu siklus berikutnya"
    lines = [
        "==========================================",
        "  LAPORAN BOT FINAL 15M (1-CANDLE JEJAK)  ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Koin Terkunci   : {sym_lock} (SL Beruntun: {sl_streak}/{MAX_CONSECUTIVE_SL})",
        f"Saldo Tersedia  : {av:.4f} USDT",
        f"Ekuitas Saat Ini: {eq:.4f} USDT",
        f"Perubahan Harian: {dd:+.2f}%",
        f"Slot Aktif      : {cnt}/{MAX_SLOTS} (Max {int(MAX_MARGIN_CAP * 100)}% x {DEFAULT_LEVERAGE}x | Risk {int(RISK_BUDGET_PCT * 100)}%)",
        "Status 15m & Analisis Jejak:",
        body_lines,
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    print(f"=== BOT FINAL 15M JEJAK 1-CANDLE ({now_wib()}) ===")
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
        write_rep(
            av, eq, len(pos), dd, state.get("locked_coin", {}),
            [f"- Mengawal posisi aktif di {active_syms}"]
        )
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
        eq_before = float(state.get("last_equity", eq))
        evaluate_closed_trade(prev, eq_before, eq, state)
        save_state(state)
        print(f"[CLEANUP] Posisi {psym} ({prev.get('direction', '')}) selesai, sisa order dibersihkan.")

    state["last_equity"] = eq
    save_state(state)

    if dd <= -(DAILY_DRAWDOWN_LIMIT * 100):
        write_rep(av, eq, 0, dd, state.get("locked_coin", {}), ["- Batas rugi harian tercapai"])
        return

    if av < 1.0:
        print(f"[STOP] Saldo tersedia (${av:.2f}) terlalu kecil untuk futures.")
        write_rep(av, eq, 0, dd, state.get("locked_coin", {}), ["- Saldo di bawah $1"])
        return

    max_notional = av * MAX_MARGIN_CAP * DEFAULT_LEVERAGE
    locked_coin = state.get("locked_coin", {})
    exclude_syms = set()

    if locked_coin.get("symbol"):
        lsym = locked_coin["symbol"]
        if locked_coin.get("loss_streak", 0) >= MAX_CONSECUTIVE_SL:
            print(f"[UNLOCK] Melepas {lsym} karena terkena {MAX_CONSECUTIVE_SL}x SL beruntun.")
            exclude_syms.add(lsym)
            locked_coin = {}
            state.pop("locked_coin", None)
            save_state(state)
        elif lsym not in contracts:
            print(f"[UNLOCK] Melepas {lsym} karena kontrak tidak aktif.")
            locked_coin = {}
            state.pop("locked_coin", None)
            save_state(state)
        else:
            still_awake, sig, note = analyze_locked_coin(lsym, state)
            if not still_awake:
                print(f"[UNLOCK OTOMATIS] {lsym} -> {note}")
                exclude_syms.add(lsym)
                locked_coin = {}
                state.pop("locked_coin", None)
                save_state(state)
            else:
                print(f"[FOKUS 15M] {lsym} | {note}")
                if sig:
                    open_pos(sig, av, contracts, state)
                write_rep(av, eq, len(get_positions()), dd, locked_coin, [f"- {lsym}: {note}"])
                return

    pick = find_wildest_coin(contracts, max_notional, exclude_syms=exclude_syms)
    if not pick:
        msg = "Semua koin kandidat sedang DIAM/LAMBAT di 15m (belum ada koin liar > $1M yang aktif)."
        print(f"[HOLD] {msg}")
        write_rep(av, eq, 0, dd, {}, [f"- {msg}"])
        return

    new_sym, pct24, vol24, rhythm = pick
    locked_coin = {
        "symbol": new_sym,
        "locked_at": now_wib(),
        "loss_streak": 0,
    }
    state["locked_coin"] = locked_coin
    save_state(state)
    print(
        f"[LOCK KOIN BARU] {new_sym} (24j: {pct24:+.2f}%, Vol: ${vol24/1e6:.2f}M) | {rhythm['wake_status']}"
    )

    still_awake, sig, note = analyze_locked_coin(new_sym, state)
    if sig:
        open_pos(sig, av, contracts, state)
    else:
        print(f"[PANTAU AWAL] {new_sym}: {note}")

    write_rep(av, eq, len(get_positions()), dd, locked_coin, [f"- {new_sym}: {note}"])


if __name__ == "__main__":
    main()
