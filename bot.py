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
RISK_BUDGET_PCT = 0.04          # Target maksimal rugi per trade = 4% dari saldo (~$0.20)
DEFAULT_LEVERAGE = 3            # Leverage 3x agar tahan ayunan candle koin liar
DAILY_DRAWDOWN_LIMIT = 0.25

# Syarat Likuiditas & Deteksi Liar Real-Time
MIN_24H_VOLUME_USDT = 1_000_000.0
MIN_24H_CHANGE_PCT = 6.0
MAX_SCAN_CANDIDATES = 12

# Batas Status "SEDANG LIAR" vs "TIDUR" (30 Menit Terakhir vs Sejak Awal Lonjakan)
MIN_LIVE_SWING_PCT = 0.0055     # Rata-rata ayunan High-Low per 5m (30m terakhir) wajib >= 0.55%
MIN_WAKE_RATIO = 0.65           # Ayunan 30m terakhir tidak boleh menyusut < 65% dari 2 jam lalu
MIN_LIVE_VOL_RATIO = 0.70       # Volume 30m terakhir wajib >= 70% rata-rata normalnya
MAX_CONSECUTIVE_SL = 2          # Lepas kunci jika terkena 2x SL beruntun di koin yang sama
MIN_ADX_5M = 20.0

# Batas Keamanan SL & Trailing Adaptif
MIN_SL_PCT = 0.012              # Minimal jarak SL 1.2%
MAX_SL_PCT = 0.038              # Maksimal jarak SL 3.8%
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


def fetch_klines(sym, interval, limit=260):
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
    df["vma"] = df["volume"].rolling(24, min_periods=5).mean()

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


def trace_surge_cycle(df):
    """
    Melacak titik mula lonjakan (ignition point) dari 240 candle 5m terakhir (~20 jam ke belakang)
    hingga detik ini, lalu memetakan fase siklus koin:
    - FASE_MELEDAK (Impulse / Breakout): harga terus mencetak puncak/dasar baru dengan volume deras
    - FASE_AYUNAN_LIAR (Volatile Chop / Re-Accumulation): pasca puncak, harga berayun lebar bolak-balik
    - FASE_DISTRIBUSI_LEMAH (Fading / Exhausted): jarak dari titik mula mulai menyusut & volume mereda
    """
    n = len(df)
    pr = float(df.iloc[-1]["close"])
    lookback = df.iloc[:-1].copy().reset_index(drop=True)
    lookback["rng_pct"] = (lookback["high"] - lookback["low"]) / lookback["close"]
    lookback["vol_base"] = lookback["volume"].rolling(12, min_periods=3).mean().bfill()
    lookback["vol_spike"] = lookback["volume"] / lookback["vol_base"].replace(0, np.nan)

    # Cari indeks candle pertama tempat ledakan volume (>= 2.2x) + candle lebar (>= 1.2%) dimulai
    ignition_idx = max(0, len(lookback) - 48)
    for idx in range(12, len(lookback) - 2):
        if lookback.loc[idx, "vol_spike"] >= 2.2 and lookback.loc[idx, "rng_pct"] >= 0.012:
            ignition_idx = idx
            break

    surge_df = lookback.iloc[ignition_idx:].copy()
    surge_candles = len(surge_df)
    surge_minutes = surge_candles * 5

    origin_price = float(surge_df.iloc[0]["open"])
    surge_high = float(surge_df["high"].max())
    surge_low = float(surge_df["low"].min())
    high_pos_rel = int(surge_df["high"].idxmax()) - ignition_idx
    low_pos_rel = int(surge_df["low"].idxmin()) - ignition_idx

    # Tentukan arah utama sejak mulai lonjakan (PUMP ke atas atau DUMP ke bawah)
    up_excursion = (surge_high - origin_price) / origin_price if origin_price > 0 else 0.0
    dn_excursion = (origin_price - surge_low) / origin_price if origin_price > 0 else 0.0

    if up_excursion >= dn_excursion:
        surge_dir = "PUMP"
        total_move_pct = up_excursion
        peak_price = surge_high
        candles_since_extreme = max(0, (surge_candles - 1) - high_pos_rel)
        retrace_from_extreme = (surge_high - pr) / (surge_high - origin_price) if surge_high > origin_price else 0.0
    else:
        surge_dir = "DUMP"
        total_move_pct = dn_excursion
        peak_price = surge_low
        candles_since_extreme = max(0, (surge_candles - 1) - low_pos_rel)
        retrace_from_extreme = (pr - surge_low) / (origin_price - surge_low) if origin_price > surge_low else 0.0

    retrace_from_extreme = max(0.0, min(1.5, retrace_from_extreme))

    # Bandingkan rata-rata ukuran candle sejak awal lonjakan vs 6 candle (30m) terakhir
    avg_surge_rng = float(surge_df["rng_pct"].mean())
    recent6_rng = float(surge_df.iloc[-6:]["rng_pct"].mean()) if len(surge_df) >= 6 else avg_surge_rng
    energy_retention = (recent6_rng / avg_surge_rng) if avg_surge_rng > 0 else 1.0

    # Klasifikasi Fase Siklus Lonjakan
    if candles_since_extreme <= 3 and energy_retention >= 0.85:
        surge_phase = "FASE_MELEDAK"
    elif energy_retention >= 0.70 and retrace_from_extreme <= 0.65:
        surge_phase = "FASE_AYUNAN_LIAR"
    else:
        surge_phase = "FASE_MELEMAH"

    return {
        "surge_dir": surge_dir,
        "surge_minutes": surge_minutes,
        "origin_price": origin_price,
        "peak_price": peak_price,
        "total_move_pct": total_move_pct,
        "candles_since_extreme": candles_since_extreme,
        "retrace_from_extreme": retrace_from_extreme,
        "energy_retention": energy_retention,
        "surge_phase": surge_phase,
    }


def learn_coin_rhythm(df):
    """
    Menggabungkan pembelajaran ritme 30m real-time dengan jejak penuh sejak mula lonjakan:
    - Status SEDANG LIAR vs TIDUR
    - Fase Lonjakan (FASE_MELEDAK / FASE_AYUNAN_LIAR / FASE_MELEMAH)
    - Kebiasaan ekor (wick), durasi gelombang, & SL/Trailing adaptif
    """
    surge = trace_surge_cycle(df)
    recent6 = df.iloc[-7:-1].copy()   # 6 candle 5m terakhir = 30 menit real-time
    prev24 = df.iloc[-31:-7].copy()   # 24 candle 5m sebelumnya = 2 jam pembanding
    c_close = df.iloc[-2]
    c_live = df.iloc[-1]

    pr = float(c_live["close"])
    atr = float(c_close["atr"])
    atr_pct = (atr / pr) if pr > 0 else 0.0

    # 1. Detektor Liar Real-Time (30 Menit Terakhir)
    swing_recent6 = float(((recent6["high"] - recent6["low"]) / recent6["close"]).mean())
    swing_prev24 = float(((prev24["high"] - prev24["low"]) / prev24["close"]).mean())
    wake_ratio = (swing_recent6 / swing_prev24) if swing_prev24 > 0 else 1.0

    pr_15m_ago = float(df.iloc[-4]["close"])
    burst_15m_pct = abs(pr - pr_15m_ago) / pr_15m_ago if pr_15m_ago > 0 else 0.0

    # 2. Ritme Volume Real-Time
    recent_vol = float(recent6["volume"].mean())
    base_vol = float(df.iloc[-67:-7]["volume"].mean())
    rhythm_vol_ratio = (recent_vol / base_vol) if base_vol > 0 else 1.0

    # 3. Ritme Ekor (Wick Rhythm) sejak fase aktif terkini (36 candle)
    recent_hist = df.iloc[-38:-2]
    upper_wicks_pct = (recent_hist["high"] - recent_hist[["open", "close"]].max(axis=1)) / recent_hist["close"]
    lower_wicks_pct = (recent_hist[["open", "close"]].min(axis=1) - recent_hist["low"]) / recent_hist["close"]
    typical_upper_wick = float(np.percentile(upper_wicks_pct, 80))
    typical_lower_wick = float(np.percentile(lower_wicks_pct, 80))

    # 4. Ritme Durasi Gelombang
    dirs = np.where(recent_hist["close"] > recent_hist["open"], 1, np.where(recent_hist["close"] < recent_hist["open"], -1, 0))
    streaks = []
    cur_len = 0
    cur_dir = 0
    for d_val in dirs:
        if d_val == 0:
            continue
        if d_val == cur_dir:
            cur_len += 1
        else:
            if cur_len > 0:
                streaks.append(cur_len)
            cur_dir = d_val
            cur_len = 1
    if cur_len > 0:
        streaks.append(cur_len)

    avg_wave_candles = float(np.percentile(streaks, 75)) if streaks else 4.0
    avg_wave_candles = max(3.0, min(8.0, avg_wave_candles))

    live_streak = 0
    last_dir = dirs[-1] if len(dirs) > 0 else 0
    if last_dir != 0:
        for d_val in reversed(dirs):
            if d_val == last_dir:
                live_streak += 1
            else:
                break

    win24 = df.iloc[-26:-2]
    swing_high = float(win24["high"].max())
    swing_low = float(win24["low"].min())
    range_pos = ((pr - swing_low) / (swing_high - swing_low)) if swing_high > swing_low else 0.5

    # Penilaian Status: SEDANG LIAR vs TIDUR (mempertimbangkan energi sejak mula lonjakan)
    is_awake = (
        swing_recent6 >= MIN_LIVE_SWING_PCT
        and wake_ratio >= MIN_WAKE_RATIO
        and rhythm_vol_ratio >= MIN_LIVE_VOL_RATIO
        and surge["energy_retention"] >= 0.55
    )

    if not is_awake:
        if swing_recent6 < MIN_LIVE_SWING_PCT:
            wake_status = f"TIDUR (ayunan 30m cuma {swing_recent6*100:.2f}%)"
        elif surge["energy_retention"] < 0.55:
            wake_status = f"TIDUR PASCA LONJAKAN (energi tersisa {surge['energy_retention']*100:.0f}% dari awal)"
        elif wake_ratio < MIN_WAKE_RATIO:
            wake_status = f"MULAI TIDUR (ayunan menyusut {wake_ratio*100:.0f}%)"
        else:
            wake_status = f"TIDUR (volume 30m turun {rhythm_vol_ratio*100:.0f}%)"
    else:
        wake_status = (
            f"SEDANG LIAR [{surge['surge_phase']}] | Lonjakan {surge['surge_dir']} "
            f"{surge['total_move_pct']*100:.1f}% ({surge['surge_minutes']}m lalu, retrace {surge['retrace_from_extreme']*100:.0f}%)"
        )

    active_vol_pct = max(swing_recent6, atr_pct * 0.85)
    sl_long_pct = max(MIN_SL_PCT, min(MAX_SL_PCT, max(1.8 * active_vol_pct, typical_lower_wick * 1.45)))
    sl_short_pct = max(MIN_SL_PCT, min(MAX_SL_PCT, max(1.8 * active_vol_pct, typical_upper_wick * 1.45)))

    lock_trigger_pct = max(0.010, min(0.022, active_vol_pct * 1.6))
    trail_act_pct = lock_trigger_pct + 0.003
    trail_callback = max(0.008, min(0.018, max(active_vol_pct * 1.25, max(typical_upper_wick, typical_lower_wick) * 1.15)))
    trail_tight_callback = max(0.005, trail_callback * 0.55)

    return {
        "is_awake": is_awake,
        "wake_status": wake_status,
        "surge": surge,
        "swing_recent6": swing_recent6,
        "wake_ratio": wake_ratio,
        "burst_15m_pct": burst_15m_pct,
        "atr_pct": atr_pct,
        "typical_upper_wick": typical_upper_wick,
        "typical_lower_wick": typical_lower_wick,
        "avg_wave_candles": avg_wave_candles,
        "live_streak": live_streak,
        "rhythm_vol_ratio": rhythm_vol_ratio,
        "swing_high": swing_high,
        "swing_low": swing_low,
        "range_pos": range_pos,
        "sl_long_pct": sl_long_pct,
        "sl_short_pct": sl_short_pct,
        "lock_trigger_pct": lock_trigger_pct,
        "trail_act_pct": trail_act_pct,
        "trail_callback": trail_callback,
        "trail_tight_callback": trail_tight_callback,
    }


def find_wildest_coin(contracts, max_notional, exclude_syms=None):
    """Mencari 1 koin yang SEDANG LIAR REAL-TIME & punya energi lonjakan hidup"""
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
        df = fetch_klines(sym, "5m", 250)
        if df is None or len(df) < 80:
            continue
        df = add_ind(df)
        rhythm = learn_coin_rhythm(df)

        if not rhythm["is_awake"]:
            continue

        surge = rhythm["surge"]
        phase_bonus = 25.0 if surge["surge_phase"] == "FASE_MELEDAK" else (15.0 if surge["surge_phase"] == "FASE_AYUNAN_LIAR" else 0.0)
        live_score = (
            (rhythm["swing_recent6"] * 2500.0)
            + (rhythm["burst_15m_pct"] * 1200.0)
            + (surge["energy_retention"] * 20.0)
            + phase_bonus
            + (math.log10(max(vol, 1.0)) * 4.0)
        )
        if live_score > best_live_score:
            best_live_score = live_score
            best_pick = (sym, pct, vol, rhythm)
        time.sleep(0.05)

    return best_pick


def analyze_locked_coin(sym, state):
    """Membedah status bangun/tidur & jejak lonjakan 1 koin terkunci secara real-time"""
    df = fetch_klines(sym, "5m", 250)
    if df is None or len(df) < 80:
        return True, None, "data candle sementara kurang"

    df = add_ind(df)
    rhythm = learn_coin_rhythm(df)

    if not rhythm["is_awake"]:
        return False, None, rhythm["wake_status"]

    c_prev = df.iloc[-3]
    c_close = df.iloc[-2]
    c_live = df.iloc[-1]

    candle_key = str(c_close["time"])
    if state.get("last_entry_candle", {}).get(sym) == candle_key:
        return True, None, f"{rhythm['wake_status']} | tunggu candle 5m berikutnya"

    pr = float(c_live["close"])
    adx = float(c_close["adx"])
    pdi = float(c_close["pdi"])
    mdi = float(c_close["mdi"])
    rsi = float(c_close["rsi"])
    vol = float(c_close["volume"])
    vma = float(c_close["vma"])
    surge = rhythm["surge"]

    rhythm_info = (
        f"{rhythm['wake_status']} | Ayunan30m {rhythm['swing_recent6']*100:.2f}% | "
        f"Ekor(A/B) {rhythm['typical_upper_wick']*100:.2f}%/{rhythm['typical_lower_wick']*100:.2f}% | "
        f"Gelombang {rhythm['live_streak']}/{rhythm['avg_wave_candles']:.0f}c"
    )

    if adx < MIN_ADX_5M:
        return True, None, f"istirahat sideways (ADX {adx:.1f}) | {rhythm_info}"

    op1, hi1, lo1, cl1 = (
        float(c_close["open"]), float(c_close["high"]),
        float(c_close["low"]), float(c_close["close"])
    )
    rng1 = hi1 - lo1
    if rng1 <= 0 or vma <= 0:
        return True, None, f"candle datar | {rhythm_info}"

    body_ratio = abs(cl1 - op1) / rng1
    upper_wick_ratio = (hi1 - max(op1, cl1)) / rng1
    lower_wick_ratio = (min(op1, cl1) - lo1) / rng1
    vol_ratio = vol / vma

    if body_ratio < 0.42 or vol_ratio < 1.10:
        return True, None, f"tunggu candle solid (body {body_ratio*100:.0f}%, vol {vol_ratio:.1f}x) | {rhythm_info}"

    e9_now, e21_now, e50_now = float(c_close["e9"]), float(c_close["e21"]), float(c_close["e50"])
    e9_prev, e21_prev = float(c_prev["e9"]), float(c_prev["e21"])

    wave_exhausted = rhythm["live_streak"] >= rhythm["avg_wave_candles"]

    # Filter konteks lonjakan: jangan beli pucuk jika koin PUMP baru saja meledak >35% tanpa koreksi
    overextended_pump = (
        surge["surge_dir"] == "PUMP"
        and surge["total_move_pct"] >= 0.35
        and surge["retrace_from_extreme"] < 0.12
        and wave_exhausted
    )
    overextended_dump = (
        surge["surge_dir"] == "DUMP"
        and surge["total_move_pct"] >= 0.35
        and surge["retrace_from_extreme"] < 0.12
        and wave_exhausted
    )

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
        and (48.0 <= rsi <= 70.0)
    )
    not_chasing_top = not (wave_exhausted and rhythm["range_pos"] > 0.88) and not overextended_pump

    if bull_candle and bull_trend and not_chasing_top:
        sl_dist = rhythm["sl_long_pct"]
        return True, {
            "sym": sym,
            "setup": f"WILD-LONG({surge['surge_phase']})",
            "dir": "LONG",
            "side": "BUY",
            "pr": pr,
            "sl_dist": sl_dist,
            "rhythm": rhythm,
            "adx": adx,
            "rsi": rsi,
            "candle_key": candle_key,
        }, f"SINYAL LONG | SL Ritme {sl_dist*100:.2f}% | {rhythm_info}"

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
        and (30.0 <= rsi <= 52.0)
    )
    not_chasing_bottom = not (wave_exhausted and rhythm["range_pos"] < 0.12) and not overextended_dump

    if bear_candle and bear_trend and not_chasing_bottom:
        sl_dist = rhythm["sl_short_pct"]
        return True, {
            "sym": sym,
            "setup": f"WILD-SHORT({surge['surge_phase']})",
            "dir": "SHORT",
            "side": "SELL",
            "pr": pr,
            "sl_dist": sl_dist,
            "rhythm": rhythm,
            "adx": adx,
            "rsi": rsi,
            "candle_key": candle_key,
        }, f"SINYAL SHORT | SL Ritme {sl_dist*100:.2f}% | {rhythm_info}"

    return True, None, f"mengamati ritme ({rhythm_info})"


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
        f"SL Ritme: {sl_price:.{pp}f} (-{sl_dist*100:.2f}%) | "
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
            "lock_trigger_pct": 0.012,
            "trail_tight_callback": 0.006,
        }
        state["active_trade"] = meta
        save_state(state)

    mv = ((mp - ep) / ep) if d == "LONG" else ((ep - mp) / ep)
    pp = contracts.get(sym, {}).get("pp", 4)
    cs = "SELL" if d == "LONG" else "BUY"
    lock_trigger = float(meta.get("lock_trigger_pct", 0.012))
    tight_cb = float(meta.get("trail_tight_callback", 0.006))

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
                    f"[TRAILING DIRAPATKAN] {sym} ({d}) | Profit: {mv*100:+.2f}% | RSI5: {rsi5:.1f} | Callback: {tight_cb*100:.2f}%"
                )
                return

    print(f"[KAWAL RITME] {sym} ({d}) Entry={ep} | Mark={mp} ({mv * 100:+.2f}%)")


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
    sym_lock = locked_info.get("symbol", "Belum ada (Mencari koin liar real-time)")
    sl_streak = locked_info.get("loss_streak", 0)
    body_lines = "\n".join(status_lines) if status_lines else "- Menunggu siklus berikutnya"
    lines = [
        "==========================================",
        "  LAPORAN BOT JEJAK LONJAKAN & RITME      ",
        "==========================================",
        f"UPDATE TERAKHIR : {now_wib()}",
        f"Koin Terkunci   : {sym_lock} (SL Beruntun: {sl_streak}/{MAX_CONSECUTIVE_SL})",
        f"Saldo Tersedia  : {av:.4f} USDT",
        f"Ekuitas Saat Ini: {eq:.4f} USDT",
        f"Perubahan Harian: {dd:+.2f}%",
        f"Slot Aktif      : {cnt}/{MAX_SLOTS} (Max {int(MAX_MARGIN_CAP * 100)}% x {DEFAULT_LEVERAGE}x | Risk {int(RISK_BUDGET_PCT * 100)}%)",
        "Status Real-Time & Jejak Lonjakan:",
        body_lines,
        "==========================================",
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    print(f"=== BOT JEJAK LONJAKAN & RITME ({now_wib()}) ===")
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
                print(f"[FOKUS 1 KOIN] {lsym} | {note}")
                if sig:
                    open_pos(sig, av, contracts, state)
                write_rep(av, eq, len(get_positions()), dd, locked_coin, [f"- {lsym}: {note}"])
                return

    pick = find_wildest_coin(contracts, max_notional, exclude_syms=exclude_syms)
    if not pick:
        msg = "Semua koin kandidat sedang TIDUR (belum ada koin liar > $1M yang aktif 30m terakhir)."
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
