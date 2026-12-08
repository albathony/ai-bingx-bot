import os
import time
import json
import hmac
import hashlib
import urllib.parse
import requests
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

# ==============================================================================
# KONFIGURASI UTAMA (SESUAI KESEPAKATAN AKUN BINGX)
# ==============================================================================
API_KEY = os.getenv("BINGX_API_KEY", "").strip()
SECRET_KEY = os.getenv("BINGX_SECRET_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

BASE_URL = "https://open-api.bingx.com"
SYMBOLS = ["BTC-USDT", "1000PEPE-USDT"]
LEVERAGE_MAP = {
    "BTC-USDT": 5,
    "1000PEPE-USDT": 4
}
MARGIN_MODE = "ISOLATED"
RISK_PER_TRADE = 0.25          # 25% modal per koin
MAX_OPEN_POSITIONS = 2         # Maksimal 2 posisi terbuka bersamaan (BTC + PEPE)

# Biaya Transaksi & Ambang Minimal Profit Bersih
ROUND_TRIP_FEE_PCT = 0.0010    # 0.10% estimasi total fee masuk + keluar (taker)
MIN_NET_PROFIT_PCT = 0.0025    # 0.25% profit bersih minimal setelah fee

STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"
WIB = timezone(timedelta(hours=7))


# ==============================================================================
# UTILITAS WAKTU, NOTIFIKASI & PENYIMPANAN STATE
# ==============================================================================
def now_wib():
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def send_telegram(message):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML"
        }
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        print(f"[{now_wib()}] Telegram error: {e}")


def load_state():
    default_state = {
        "positions": {},
        "stats": {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "gross_profit_usdt": 0.0,
            "gross_loss_usdt": 0.0,
            "total_fees_usdt": 0.0,
            "net_pnl_usdt": 0.0,
            "peak_equity": 0.0,
            "max_drawdown_pct": 0.0
        },
        "history": []
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                for k, v in default_state.items():
                    if k not in data:
                        data[k] = v
                for k, v in default_state["stats"].items():
                    if k not in data["stats"]:
                        data["stats"][k] = v
                return data
        except Exception as e:
            print(f"[{now_wib()}] Gagal membaca state: {e}")
    return default_state


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"[{now_wib()}] Gagal menyimpan state: {e}")


def update_weekly_report(state, current_equity):
    stats = state["stats"]
    total = stats["total_trades"]
    wins = stats["wins"]
    losses = stats["losses"]
    win_rate = (wins / total * 100.0) if total > 0 else 0.0
    gross_profit = stats["gross_profit_usdt"]
    gross_loss = abs(stats["gross_loss_usdt"])
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.99 if gross_profit > 0 else 0.0)

    if current_equity > stats["peak_equity"]:
        stats["peak_equity"] = current_equity
    if stats["peak_equity"] > 0:
        dd = ((stats["peak_equity"] - current_equity) / stats["peak_equity"]) * 100.0
        if dd > stats["max_drawdown_pct"]:
            stats["max_drawdown_pct"] = round(dd, 2)

    lines = [
        "====================================================================",
        f"LAPORAN AUDIT BOT TRADING BINGX (UPDATE: {now_wib()})",
        "====================================================================",
        f"Ekuitas Saat Ini      : {current_equity:.4f} USDT",
        f"Puncak Ekuitas        : {stats['peak_equity']:.4f} USDT",
        f"Max Drawdown          : {stats['max_drawdown_pct']:.2f}%",
        f"Total Transaksi       : {total} (Menang: {wins} | Kalah: {losses})",
        f"Win Rate              : {win_rate:.2f}%",
        f"Profit Factor         : {profit_factor:.2f}",
        f"Total Estimasi Fee    : {stats['total_fees_usdt']:.4f} USDT",
        f"Net PnL Kumulatif     : {stats['net_pnl_usdt']:+.4f} USDT",
        "--------------------------------------------------------------------",
        "RIWAYAT 15 TRANSAKSI TERAKHIR:",
    ]

    for item in state["history"][-15:]:
        lines.append(
            f"- [{item.get('time', '-')}] {item.get('symbol', '-')} {item.get('side', '-')} | "
            f"Regime: {item.get('regime', '-')} | Entry: {item.get('entry', 0)} -> Exit: {item.get('exit', 0)} | "
            f"Net PnL: {item.get('net_pnl', 0):+.4f} USDT ({item.get('reason', '-')})"
        )
    lines.append("====================================================================\n")

    try:
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception as e:
        print(f"[{now_wib()}] Gagal menulis laporan mingguan: {e}")


# ==============================================================================
# KLIEN API BINGX PERPETUAL FUTURES (V2)
# ==============================================================================
def sign_params(params):
    query_string = "&".join([f"{k}={v}" for k, v in sorted(params.items())])
    signature = hmac.new(
        SECRET_KEY.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"{query_string}&signature={signature}"


def bingx_request(method, path, params=None, signed=True):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        params["recvWindow"] = 5000
        query = sign_params(params)
    else:
        query = urllib.parse.urlencode(params)

    url = f"{BASE_URL}{path}?{query}" if query else f"{BASE_URL}{path}"
    try:
        if method == "GET":
            resp = requests.get(url, headers=headers, timeout=15)
        elif method == "POST":
            resp = requests.post(url, headers=headers, timeout=15)
        elif method == "DELETE":
            resp = requests.delete(url, headers=headers, timeout=15)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")
        return resp.json()
    except Exception as e:
        print(f"[{now_wib()}] API Error {path}: {e}")
        return {"code": -1, "msg": str(e)}


def get_account_balance():
    res = bingx_request("GET", "/openApi/swap/v2/user/balance")
    if res.get("code") == 0:
        bal = res.get("data", {}).get("balance", {})
        available = float(bal.get("availableMargin", 0.0))
        equity = float(bal.get("equity", available))
        return available, equity
    print(f"[{now_wib()}] Gagal ambil saldo: {res}")
    return 0.0, 0.0


def get_contract_specs():
    res = bingx_request("GET", "/openApi/swap/v2/quote/contracts", signed=False)
    specs = {}
    if res.get("code") == 0:
        for item in res.get("data", []):
            sym = item.get("symbol")
            if sym in SYMBOLS:
                specs[sym] = {
                    "quantityPrecision": int(item.get("quantityPrecision", 3)),
                    "pricePrecision": int(item.get("pricePrecision", 4)),
                    "tradeMinQuantity": float(item.get("tradeMinQuantity", 0.001)),
                    "size": float(item.get("size", 1.0))
                }
    return specs


def setup_margin_and_leverage(symbol, leverage):
    bingx_request("POST", "/openApi/swap/v2/trade/marginType", {
        "symbol": symbol,
        "marginType": MARGIN_MODE
    })
    for side in ["LONG", "SHORT"]:
        bingx_request("POST", "/openApi/swap/v2/trade/leverage", {
            "symbol": symbol,
            "side": side,
            "leverage": leverage
        })


def get_open_positions():
    res = bingx_request("GET", "/openApi/swap/v2/user/positions")
    active = {}
    if res.get("code") == 0:
        for pos in res.get("data", []):
            sym = pos.get("symbol")
            amt = float(pos.get("positionAmt", 0.0))
            if sym in SYMBOLS and abs(amt) > 0:
                pos_side = pos.get("positionSide", "LONG")
                if pos_side == "BOTH":
                    pos_side = "LONG" if amt > 0 else "SHORT"
                active[sym] = {
                    "symbol": sym,
                    "side": pos_side,
                    "qty": abs(amt),
                    "entryPrice": float(pos.get("avgPrice", 0.0)),
                    "unrealizedProfit": float(pos.get("unrealizedProfit", 0.0)),
                    "leverage": int(float(pos.get("leverage", LEVERAGE_MAP.get(sym, 4))))
                }
    return active


def get_klines(symbol, interval, limit=120):
    res = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
        signed=False
    )
    if res.get("code") != 0 or not res.get("data"):
        return pd.DataFrame()

    raw = res["data"]
    df = pd.DataFrame(raw)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["time"] = pd.to_numeric(df["time"], errors="coerce")
    df = df.sort_values("time").reset_index(drop=True)
    return df


def place_market_order(symbol, side, position_side, quantity):
    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": quantity
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params)


# ==============================================================================
# INDIKATOR TEKNIKAL & MESIN DETEKSI 6 WAJAH PASAR
# ==============================================================================
def compute_indicators(df):
    df = df.copy()
    high = df["high"]
    low = df["low"]
    close = df["close"]
    open_p = df["open"]

    # EMA 20 & EMA 50
    df["ema20"] = close.ewm(span=20, adjust=False).mean()
    df["ema50"] = close.ewm(span=50, adjust=False).mean()

    # True Range & ATR (14)
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    df["tr"] = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    df["atr"] = df["tr"].ewm(alpha=1 / 14, adjust=False).mean()

    # ADX (14)
    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / df["atr"].replace(0, np.nan)
    minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / 14, adjust=False).mean() / df["atr"].replace(0, np.nan)
    dx = (100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)).fillna(0)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df["plus_di"] = plus_di.fillna(0)
    df["minus_di"] = minus_di.fillna(0)

    # RSI (14)
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = (100 - (100 / (1 + rs))).fillna(50)

    # Anatomi Candle & Volume Relatif
    candle_range = (high - low).replace(0, np.nan)
    df["body_ratio"] = ((close - open_p).abs() / candle_range).fillna(0)
    df["candle_pct"] = ((close - open_p).abs() / open_p.replace(0, np.nan)).fillna(0)
    df["vol_ma20"] = df["volume"].rolling(20).mean().bfill()
    df["vol_ratio"] = (df["volume"] / df["vol_ma20"].replace(0, np.nan)).fillna(1.0)

    return df


def build_ladder_levels(df_15m, df_1h):
    """
    Memetakan Tangga Harga Otomatis:
    - Level 10: Batas konsolidasi jangka pendek (16 candle 15m = 4 jam)
    - Level 15: Batas struktur 24 jam (96 candle 15m = 24 jam)
    - Level 20: Batas struktur makro (72 candle 1H = 3 hari)
    """
    closed_15m = df_15m.iloc[:-1]
    closed_1h = df_1h.iloc[:-1]

    low_10 = float(closed_15m["low"].tail(16).min())
    high_10 = float(closed_15m["high"].tail(16).max())

    low_15 = float(closed_15m["low"].tail(96).min())
    high_15 = float(closed_15m["high"].tail(96).max())

    low_20 = float(closed_1h["low"].tail(72).min())
    high_20 = float(closed_1h["high"].tail(72).max())

    return {
        "low_10": low_10,
        "high_10": high_10,
        "low_15": low_15,
        "high_15": high_15,
        "low_20": min(low_20, low_15),
        "high_20": max(high_20, high_15)
    }


def classify_market_regime(df_15m, df_5m, ladder):
    """
    Mendeteksi 6 Wajah Pasar Secara Otomatis:
    1. TREN_KUAT       : ADX >= 25 dengan dorongan volume/struktur searah
    2. TREN_MERAYAP    : 20 <= ADX < 25 dengan arah jelas
    3. DATAR_LEBAR     : ADX < 20 dan lebar kotak 10-15 > 0.60%
    4. DATAR_SEMPIT    : Lebar kotak terlalu sempit untuk menutup fee (< 0.55%)
    5. GEJOLAK_LIAR    : Candle terakhir atau sebelumnya > 2.5x ATR (news/liquidation spike)
    6. PEMBALIKAN_ARAH : Ekstrem RSI + penolakan tajam di batas struktur
    """
    c15 = df_15m.iloc[-2]       # Candle 15m terakhir yang sudah tutup
    prev15 = df_15m.iloc[-3]
    live15 = df_15m.iloc[-1]    # Candle 15m berjalan
    c5 = df_5m.iloc[-2]         # Candle 5m terakhir yang sudah tutup

    adx = float(c15["adx"])
    atr = float(c15["atr"])
    tr_last = float(c15["tr"])
    tr_live = float(live15["tr"])
    rsi = float(c15["rsi"])
    vol_ratio = float(c15["vol_ratio"])

    box_range_pct = (ladder["high_10"] - ladder["low_10"]) / max(float(c15["close"]), 1e-9)

    # 5. Cek Gejolak Liar (Spike > 2.5x ATR)
    if atr > 0 and (tr_last > 2.5 * atr or tr_live > 2.5 * atr):
        return "GEJOLAK_LIAR", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}

    # 6. Cek Pembalikan Arah Ekstrem
    is_bull_reversal = (rsi <= 26 and c15["close"] > c15["open"] and c5["close"] > c5["open"])
    is_bear_reversal = (rsi >= 74 and c15["close"] < c15["open"] and c5["close"] < c5["open"])
    if is_bull_reversal or is_bear_reversal:
        return "PEMBALIKAN_ARAH", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}

    # 4. Cek Datar Sempit (Kotak terlalu sempit untuk menutup fee)
    if adx < 20 and box_range_pct < 0.0055:
        return "DATAR_SEMPIT", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}

    # 3. Cek Datar Lebar (Sideways produktif)
    if adx < 20 and box_range_pct >= 0.0055:
        return "DATAR_LEBAR", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}

    # 1. Cek Tren Kuat
    if adx >= 25 and (vol_ratio >= 0.9 or abs(c15["ema20"] - c15["ema50"]) > atr):
        return "TREN_KUAT", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}

    # 2. Tren Merayap
    return "TREN_MERAYAP", {"adx": adx, "atr": atr, "rsi": rsi, "box_pct": box_range_pct, "vol_ratio": vol_ratio}


def check_momentum_strength(df_15m, df_5m, side):
    """
    Mengukur apakah tenaga dorongan masih kuat (untuk keputusan lanjut 15 -> 20
    atau deteksi pembalikan deras di 60% perjalanan).
    """
    c15 = df_15m.iloc[-2]
    c5 = df_5m.iloc[-2]
    live5 = df_5m.iloc[-1]

    if side == "LONG":
        aligned_15 = c15["close"] > c15["open"] and c15["body_ratio"] >= 0.35
        aligned_5 = c5["close"] >= c5["open"] and live5["close"] >= c5["close"]
        vol_ok = c15["vol_ratio"] >= 0.95 or c5["vol_ratio"] >= 1.05
        return aligned_15 and aligned_5 and vol_ok
    else:
        aligned_15 = c15["close"] < c15["open"] and c15["body_ratio"] >= 0.35
        aligned_5 = c5["close"] <= c5["open"] and live5["close"] <= c5["close"]
        vol_ok = c15["vol_ratio"] >= 0.95 or c5["vol_ratio"] >= 1.05
        return aligned_15 and aligned_5 and vol_ok


def check_reversal_danger(df_15m, df_5m, side):
    """
    Mendeteksi apakah harga berbalik deras saat posisi sudah menempuh >= 60% jalan.
    """
    c15 = df_15m.iloc[-2]
    c5 = df_5m.iloc[-2]
    prev5 = df_5m.iloc[-3]

    if side == "LONG":
        two_red_5m = (c5["close"] < c5["open"]) and (prev5["close"] < prev5["open"])
        strong_drop = (c5["body_ratio"] >= 0.50 and c5["vol_ratio"] >= 1.15) or (c15["close"] < c15["ema20"])
        return two_red_5m and strong_drop
    else:
        two_green_5m = (c5["close"] > c5["open"]) and (prev5["close"] > prev5["open"])
        strong_rise = (c5["body_ratio"] >= 0.50 and c5["vol_ratio"] >= 1.15) or (c15["close"] > c15["ema20"])
        return two_green_5m and strong_rise


# ==============================================================================
# EVALUASI SINYAL MASUK & GERBANG PROFIT > FEE
# ==============================================================================
def evaluate_entry_signal(symbol, df_15m, df_5m):
    ladder = build_ladder_levels(df_15m, df_15m)  # fallback aman, akan ditimpa df_1h di pemanggil
    return None


def generate_trade_plan(symbol, df_15m, df_5m, df_1h):
    ladder = build_ladder_levels(df_15m, df_1h)
    regime, metrics = classify_market_regime(df_15m, df_5m, ladder)

    price = float(df_5m.iloc[-1]["close"])
    c15 = df_15m.iloc[-2]
    prev15 = df_15m.iloc[-3]
    c5 = df_5m.iloc[-2]
    atr = metrics["atr"]

    # 1. Blokir jika Gejolak Liar (tunggu jarum reda) atau Datar Sempit (rugi fee)
    if regime in ["GEJOLAK_LIAR", "DATAR_SEMPIT"]:
        return None, f"Regime={regime} (ADX={metrics['adx']:.1f}, Kotak={metrics['box_pct']*100:.2f}%) -> Tahan masuk"

    # 2. Filter Anti-Pucuk (dilarang mengejar 1 candle terakhir yang sudah terbang terlalu jauh)
    max_single_candle = 0.0065 if symbol == "BTC-USDT" else 0.0130
    if float(c15["candle_pct"]) > max_single_candle:
        return None, f"Anti-Pucuk aktif: candle terakhir sudah bergerak {c15['candle_pct']*100:.2f}%"

    side = None
    entry_anchor = price
    target_15 = None
    target_20 = None
    stop_loss = None
    allow_extend_20 = False

    # 3. Logika Masuk Berdasarkan Wajah Pasar
    if regime in ["TREN_KUAT", "TREN_MERAYAP"]:
        allow_extend_20 = (regime == "TREN_KUAT")

        # Dorongan LONG searah EMA20 & struktur
        bull_push = (
            price > float(c15["ema20"])
            and float(c15["plus_di"]) > float(c15["minus_di"])
            and (float(c15["close"]) > float(prev15["high"]) or (float(c15["close"]) > float(c15["open"]) and float(c15["body_ratio"]) >= 0.30))
            and float(c5["close"]) >= float(c5["open"])
        )
        # Dorongan SHORT searah EMA20 & struktur
        bear_push = (
            price < float(c15["ema20"])
            and float(c15["minus_di"]) > float(c15["plus_di"])
            and (float(c15["close"]) < float(prev15["low"]) or (float(c15["close"]) < float(c15["open"]) and float(c15["body_ratio"]) >= 0.30))
            and float(c5["close"]) <= float(c5["open"])
        )

        if bull_push:
            side = "LONG"
            entry_anchor = max(ladder["low_10"], price - 0.8 * atr)
            target_15 = ladder["high_15"] if ladder["high_15"] > price * 1.0035 else price + 2.2 * atr
            target_20 = max(ladder["high_20"], target_15 + 1.5 * atr)
            stop_loss = min(ladder["low_10"] - 0.25 * atr, price - 1.3 * atr)
        elif bear_push:
            side = "SHORT"
            entry_anchor = min(ladder["high_10"], price + 0.8 * atr)
            target_15 = ladder["low_15"] if ladder["low_15"] < price * 0.9965 else price - 2.2 * atr
            target_20 = min(ladder["low_20"], target_15 - 1.5 * atr)
            stop_loss = max(ladder["high_10"] + 0.25 * atr, price + 1.3 * atr)

    elif regime == "DATAR_LEBAR":
        # Pantulan dari lantai (low_10) atau atap (high_10), tutup 100% di sisi seberang kotak
        allow_extend_20 = False
        box_height = ladder["high_10"] - ladder["low_10"]
        pos_in_box = (price - ladder["low_10"]) / max(box_height, 1e-9)

        # Beli di area 30% terbawah kotak saat mulai memantul hijau
        if pos_in_box <= 0.30 and float(c5["close"]) > float(c5["open"]) and float(c15["rsi"]) < 48:
            side = "LONG"
            entry_anchor = ladder["low_10"]
            target_15 = ladder["low_10"] + 0.88 * box_height
            target_20 = target_15
            stop_loss = ladder["low_10"] - 0.45 * atr

        # Jual di area 30% teratas kotak saat mulai menolak merah
        elif pos_in_box >= 0.70 and float(c5["close"]) < float(c5["open"]) and float(c15["rsi"]) > 52:
            side = "SHORT"
            entry_anchor = ladder["high_10"]
            target_15 = ladder["high_10"] - 0.88 * box_height
            target_20 = target_15
            stop_loss = ladder["high_10"] + 0.45 * atr

    elif regime == "PEMBALIKAN_ARAH":
        allow_extend_20 = False
        if float(c15["rsi"]) <= 26 and float(c5["close"]) > float(c5["open"]):
            side = "LONG"
            entry_anchor = ladder["low_10"]
            target_15 = float(c15["ema20"]) if float(c15["ema20"]) > price * 1.004 else price + 1.8 * atr
            target_20 = ladder["high_15"]
            stop_loss = min(float(c15["low"]), price - 1.1 * atr)
        elif float(c15["rsi"]) >= 74 and float(c5["close"]) < float(c5["open"]):
            side = "SHORT"
            entry_anchor = ladder["high_10"]
            target_15 = float(c15["ema20"]) if float(c15["ema20"]) < price * 0.996 else price - 1.8 * atr
            target_20 = ladder["low_15"]
            stop_loss = max(float(c15["high"]), price + 1.1 * atr)

    if not side:
        return None, f"Regime={regime} (ADX={metrics['adx']:.1f}) -> Belum ada pemicu pantulan/dorongan"

    # 4. Gerbang Matematika: Wajib Profit Bersih > Biaya Fee & Jarak Untung >= Jarak Rugi
    if side == "LONG":
        gross_reward_pct = (target_15 - price) / price
        risk_pct = (price - stop_loss) / price
    else:
        gross_reward_pct = (price - target_15) / price
        risk_pct = (stop_loss - price) / price

    net_reward_pct = gross_reward_pct - ROUND_TRIP_FEE_PCT

    if net_reward_pct < MIN_NET_PROFIT_PCT:
        return None, (
            f"Ditolak Kalkulator Fee ({regime} {side}): Gross={gross_reward_pct*100:.2f}%, "
            f"Net setelah fee={net_reward_pct*100:.2f}% < {MIN_NET_PROFIT_PCT*100:.2f}%"
        )

    if risk_pct <= 0 or gross_reward_pct < risk_pct:
        return None, (
            f"Ditolak Rasio ({regime} {side}): Target={gross_reward_pct*100:.2f}% < "
            f"Jarak SL={risk_pct*100:.2f}%"
        )

    plan = {
        "symbol": symbol,
        "side": side,
        "regime": regime,
        "entry": price,
        "entry_anchor": entry_anchor,
        "target_15": target_15,
        "target_20": target_20,
        "stop_loss": stop_loss,
        "allow_extend_20": allow_extend_20,
        "extended_to_20": False,
        "atr": atr,
        "gross_reward_pct": gross_reward_pct,
        "net_reward_pct": net_reward_pct,
        "risk_pct": risk_pct
    }
    return plan, f"SIAP EKSEKUSI {regime} {side} | Net Profit Est={net_reward_pct*100:.2f}% | Risk={risk_pct*100:.2f}%"


# ==============================================================================
# MANAJEMEN POSISI AKTIF (STOP LOSS, PENGAMAN 60%, DAN LANJUT 15 -> 20)
# ==============================================================================
def close_position_and_record(symbol, pos_live, tracked, price, reason, state, specs):
    side = pos_live["side"]
    qty = pos_live["qty"]
    entry = pos_live["entryPrice"] if pos_live["entryPrice"] > 0 else tracked.get("entry", price)
    close_order_side = "SELL" if side == "LONG" else "BUY"

    res = place_market_order(symbol, close_order_side, side, qty)
    if res.get("code") != 0:
        print(f"[{now_wib()}] Gagal tutup posisi {symbol}: {res}")
        return False

    if side == "LONG":
        gross_pnl = (price - entry) * qty
    else:
        gross_pnl = (entry - price) * qty

    notional_entry = entry * qty
    notional_exit = price * qty
    est_fee = (notional_entry + notional_exit) * (ROUND_TRIP_FEE_PCT / 2.0)
    net_pnl = gross_pnl - est_fee

    stats = state["stats"]
    stats["total_trades"] += 1
    stats["total_fees_usdt"] += est_fee
    stats["net_pnl_usdt"] += net_pnl
    if net_pnl >= 0:
        stats["wins"] += 1
        stats["gross_profit_usdt"] += net_pnl
    else:
        stats["losses"] += 1
        stats["gross_loss_usdt"] += abs(net_pnl)

    state["history"].append({
        "time": now_wib(),
        "symbol": symbol,
        "side": side,
        "regime": tracked.get("regime", "-"),
        "entry": round(entry, 6),
        "exit": round(price, 6),
        "net_pnl": round(net_pnl, 4),
        "reason": reason
    })
    state["positions"].pop(symbol, None)

    msg = (
        f"<b>TUTUP POSISI {symbol} ({side})</b>\n"
        f"Alasan: {reason}\n"
        f"Entry: <code>{entry:.6f}</code> -> Exit: <code>{price:.6f}</code>\n"
        f"Net PnL (setelah fee): <b>{net_pnl:+.4f} USDT</b>"
    )
    print(f"[{now_wib()}] {msg.replace('<b>', '').replace('</b>', '').replace('<code>', '').replace('</code>', '')}")
    send_telegram(msg)
    return True


def manage_active_position(symbol, pos_live, df_15m, df_5m, state, specs):
    price = float(df_5m.iloc[-1]["close"])
    atr = float(df_15m.iloc[-2]["atr"])
    side = pos_live["side"]
    entry = pos_live["entryPrice"]

    tracked = state["positions"].get(symbol)
    if not tracked:
        # Jika posisi dibuka manual atau state baru, buat pelacakan default berbasis ATR
        if side == "LONG":
            tracked = {
                "symbol": symbol,
                "side": side,
                "regime": "SYNC_LIVE",
                "entry": entry,
                "target_15": entry + 2.0 * atr,
                "target_20": entry + 3.5 * atr,
                "stop_loss": entry - 1.3 * atr,
                "allow_extend_20": True,
                "extended_to_20": False,
                "atr": atr
            }
        else:
            tracked = {
                "symbol": symbol,
                "side": side,
                "regime": "SYNC_LIVE",
                "entry": entry,
                "target_15": entry - 2.0 * atr,
                "target_20": entry - 3.5 * atr,
                "stop_loss": entry + 1.3 * atr,
                "allow_extend_20": True,
                "extended_to_20": False,
                "atr": atr
            }
        state["positions"][symbol] = tracked

    sl = float(tracked["stop_loss"])
    t15 = float(tracked["target_15"])
    t20 = float(tracked["target_20"])
    extended = bool(tracked.get("extended_to_20", False))

    # 1. Cek Stop Loss / Trailing Stop
    if (side == "LONG" and price <= sl) or (side == "SHORT" and price >= sl):
        reason = "Trailing Stop Profit Tercapai" if extended else "Stop Loss Tersentuh"
        close_position_and_record(symbol, pos_live, tracked, price, reason, state, specs)
        return

    # 2. Cek Target Akhir (Angka 20 jika mode lanjut aktif)
    if extended:
        if (side == "LONG" and price >= t20) or (side == "SHORT" and price <= t20):
            close_position_and_record(symbol, pos_live, tracked, price, "Target Utama Angka 20 Tercapai (100%)", state, specs)
            return

        # Jika sudah mode lanjut ke 20, perketat SL ke area Angka 15 begitu tenaga mulai melandai
        if not check_momentum_strength(df_15m, df_5m, side):
            if side == "LONG":
                tight_sl = max(sl, t15 - 0.15 * atr)
                if tight_sl > sl:
                    tracked["stop_loss"] = tight_sl
                    print(f"[{now_wib()}] {symbol}: Tenaga mulai melandai menuju 20, SL dikunci rapat ke {tight_sl:.6f}")
            else:
                tight_sl = min(sl, t15 + 0.15 * atr)
                if tight_sl < sl:
                    tracked["stop_loss"] = tight_sl
                    print(f"[{now_wib()}] {symbol}: Tenaga mulai melandai menuju 20, SL dikunci rapat ke {tight_sl:.6f}")
        return

    # 3. Cek Sentuhan Tujuan Pertama (Angka 15)
    reached_15 = (side == "LONG" and price >= t15) or (side == "SHORT" and price <= t15)
    if reached_15:
        strong_now = check_momentum_strength(df_15m, df_5m, side)
        if tracked.get("allow_extend_20", False) and strong_now:
            # Lanjut ke Angka 20 dengan pengaman longgar sementara (0.7x ATR) agar tidak kena koreksi kecil
            tracked["extended_to_20"] = True
            if side == "LONG":
                tracked["stop_loss"] = max(sl, price - 0.7 * atr)
            else:
                tracked["stop_loss"] = min(sl, price + 0.7 * atr)
            msg = (
                f"<b>LANJUT TARGET 15 -> 20 ({symbol} {side})</b>\n"
                f"Harga menyentuh <code>{price:.6f}</code> dengan tenaga masih kuat.\n"
                f"Target baru: <code>{t20:.6f}</code> | Pengaman awal: <code>{tracked['stop_loss']:.6f}</code>"
            )
            print(f"[{now_wib()}] {symbol}: Lanjut target ke Angka 20 ({t20:.6f}), SL sementara {tracked['stop_loss']:.6f}")
            send_telegram(msg)
        else:
            close_position_and_record(symbol, pos_live, tracked, price, "Target Angka 15 Tercapai (Tutup 100%)", state, specs)
        return

    # 4. Pengaman Tengah Jalan (60% Perjalanan Menuju Angka 15)
    total_dist = abs(t15 - entry)
    if total_dist > 0:
        progressed = (price - entry) if side == "LONG" else (entry - price)
        progress_ratio = progressed / total_dist

        if progress_ratio >= 0.60:
            # Geser minimal ke titik impas + fee (Break-Even Plus) agar tidak pernah berbalik rugi
            if side == "LONG":
                be_plus = entry * (1 + ROUND_TRIP_FEE_PCT + 0.0005)
                if be_plus > sl:
                    tracked["stop_loss"] = be_plus
                    print(f"[{now_wib()}] {symbol}: Perjalanan {progress_ratio*100:.0f}%, SL digeser ke Break-Even+ {be_plus:.6f}")
            else:
                be_plus = entry * (1 - ROUND_TRIP_FEE_PCT - 0.0005)
                if be_plus < sl:
                    tracked["stop_loss"] = be_plus
                    print(f"[{now_wib()}] {symbol}: Perjalanan {progress_ratio*100:.0f}%, SL digeser ke Break-Even+ {be_plus:.6f}")

            # Jika di >= 60% jalan tenaga berbalik deras mau pulang ke Angka 10, tutup lebih awal
            if check_reversal_danger(df_15m, df_5m, side):
                close_position_and_record(
                    symbol, pos_live, tracked, price,
                    f"Pengaman 60% Jalan: Tenaga Berbalik Deras ({progress_ratio*100:.0f}%)",
                    state, specs
                )


# ==============================================================================
# EKSEKUSI UTAMA (CRON-JOB SETIAP 5 MENIT)
# ==============================================================================
def run():
    print(f"=== MEMULAI PUTARAN BOT TRADING ({now_wib()}) ===")
    if not API_KEY or not SECRET_KEY:
        print("ERROR: BINGX_API_KEY atau BINGX_SECRET_KEY belum diatur di environment/secrets.")
        return

    state = load_state()
    available_usdt, equity_usdt = get_account_balance()
    print(f"[{now_wib()}] Saldo Tersedia: {available_usdt:.4f} USDT | Ekuitas: {equity_usdt:.4f} USDT")

    specs = get_contract_specs()
    open_positions = get_open_positions()

    # Bersihkan state lokal jika ada posisi yang sudah tertutup manual di aplikasi BingX
    for sym in list(state["positions"].keys()):
        if sym not in open_positions:
            print(f"[{now_wib()}] Sinkronisasi: {sym} sudah tidak aktif di BingX, menghapus dari pelacakan lokal.")
            state["positions"].pop(sym, None)

    for symbol in SYMBOLS:
        lev = LEVERAGE_MAP[symbol]
        setup_margin_and_leverage(symbol, lev)

        df_5m = get_klines(symbol, "5m", limit=100)
        df_15m = get_klines(symbol, "15m", limit=120)
        df_1h = get_klines(symbol, "1h", limit=100)

        if df_5m.empty or df_15m.empty or df_1h.empty:
            print(f"[{now_wib()}] {symbol}: Data candle tidak lengkap, melewati putaran ini.")
            continue

        df_5m = compute_indicators(df_5m)
        df_15m = compute_indicators(df_15m)
        df_1h = compute_indicators(df_1h)

        # Jika posisi sudah terbuka di koin ini, kelola manajemen keluarnya
        if symbol in open_positions:
            print(f"[{now_wib()}] {symbol}: Mengelola posisi aktif {open_positions[symbol]['side']}...")
            manage_active_position(symbol, open_positions[symbol], df_15m, df_5m, state, specs)
            continue

        # Jika belum ada posisi, cek apakah masih di bawah batas maksimal posisi terbuka
        if len(open_positions) >= MAX_OPEN_POSITIONS:
            print(f"[{now_wib()}] {symbol}: Batas maksimal {MAX_OPEN_POSITIONS} posisi terbuka tercapai.")
            continue

        plan, status_msg = generate_trade_plan(symbol, df_15m, df_5m, df_1h)
        print(f"[{now_wib()}] {symbol}: {status_msg}")

        if plan:
            # Hitung ukuran posisi berdasarkan 25% dari ekuitas saat ini
            margin_alloc = min(equity_usdt * RISK_PER_TRADE, available_usdt * 0.95)
            if margin_alloc < 1.5:
                print(f"[{now_wib()}] {symbol}: Margin alokasi ({margin_alloc:.2f} USDT) terlalu kecil untuk eksekusi.")
                continue

            notional_value = margin_alloc * lev
            raw_qty = notional_value / plan["entry"]

            sym_spec = specs.get(symbol, {"quantityPrecision": 3, "tradeMinQuantity": 0.001})
            qty_prec = sym_spec["quantityPrecision"]
            min_qty = sym_spec["tradeMinQuantity"]
            qty = round(raw_qty, qty_prec)

            if qty < min_qty:
                print(f"[{now_wib()}] {symbol}: Qty ({qty}) di bawah minimum kontrak ({min_qty}).")
                continue

            order_side = "BUY" if plan["side"] == "LONG" else "SELL"
            res = place_market_order(symbol, order_side, plan["side"], qty)

            if res.get("code") == 0:
                state["positions"][symbol] = plan
                open_positions[symbol] = {"side": plan["side"], "qty": qty, "entryPrice": plan["entry"]}
                available_usdt -= margin_alloc

                msg = (
                    f"<b>BUKA POSISI {symbol} ({plan['side']} {lev}x ISOLATED)</b>\n"
                    f"Wajah Pasar: <b>{plan['regime']}</b>\n"
                    f"Harga Masuk: <code>{plan['entry']:.6f}</code> | Qty: <code>{qty}</code>\n"
                    f"Target 15: <code>{plan['target_15']:.6f}</code> | Target 20: <code>{plan['target_20']:.6f}</code>\n"
                    f"Stop Loss: <code>{plan['stop_loss']:.6f}</code>\n"
                    f"Est. Net Profit (setelah fee): <b>+{plan['net_reward_pct']*100:.2f}%</b>"
                )
                print(f"[{now_wib()}] {msg.replace('<b>', '').replace('</b>', '').replace('<code>', '').replace('</code>', '')}")
                send_telegram(msg)
            else:
                print(f"[{now_wib()}] {symbol}: Gagal buka order BingX -> {res}")

    _, latest_equity = get_account_balance()
    if latest_equity <= 0:
        latest_equity = equity_usdt
    update_weekly_report(state, latest_equity)
    save_state(state)
    print(f"=== SELESAI PUTARAN BOT TRADING ({now_wib()}) ===")


if __name__ == "__main__":
    run()
