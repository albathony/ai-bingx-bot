import os
import time
import ccxt
import pandas as pd
import numpy as np

# ==========================================================
# 1. KONFIGURASI UTAMA (FINAL v9 - HITUNG POTENSI DULU)
# ==========================================================
API_KEY = os.getenv("BINGX_API_KEY", "MASUKKAN_API_KEY_ANDA")
SECRET_KEY = os.getenv("BINGX_SECRET_KEY", "MASUKKAN_SECRET_KEY_ANDA")

LEVERAGE = 5                     # Leverage 5x
MARGIN_ALLOCATION = 0.20         # Alokasi 20% dari saldo per posisi
MAX_ACTIVE_SLOTS = 3             # Maksimal 3 koin/posisi aktif bersamaan
MIN_VOLUME_USDT = 1_000_000      # Minimal volume 24 jam > 1 Juta USDT

# Aturan Hitungan Risiko vs Potensi Profit (Risk-to-Reward)
MIN_SL_PRICE_PCT = 0.010         # Jarak SL minimal 1.0% gerak harga (-5% ROI di lev 5x)
MAX_SL_PRICE_PCT = 0.022         # Jarak SL maksimal 2.2% gerak harga (-11% ROI di lev 5x)
MIN_RR_RATIO = 1.60              # Wajib potensi ruang profit >= 1.6x jarak SL (jika kurang, LEWATI!)

# Trailing Stop Server-Side (Mengunci profit jika tercapai & mengikuti jika lari kencang)
TRAILING_PRICE_RATE = 0.005      # Callback 0.50% gerak harga (= 2.5% ROI di lev 5x)

EXCLUDED_PREFIXES = ("NCS", "NCFX", "NCSI", "NCCO", "NCM", "XAU", "XAG")

# ==========================================================
# 2. INISIALISASI EXCHANGE BINGX (HEDGE MODE + RATE LIMIT)
# ==========================================================
exchange = ccxt.bingx({
    "apiKey": API_KEY,
    "secret": SECRET_KEY,
    "enableRateLimit": True,
    "rateLimit": 450,
    "options": {
        "defaultType": "swap",
        "hedged": True,
    },
})

OHLCV_CACHE = {}

# ==========================================================
# 3. HELPER PEMBULATAN & EKSEKUSI ORDER AMAN
# ==========================================================
def safe_price(symbol, price):
    try:
        res = exchange.price_to_precision(symbol, price)
        return float(res) if res is not None else round(float(price), 6)
    except Exception:
        return round(float(price), 6)

def safe_amount(symbol, amount):
    try:
        res = exchange.amount_to_precision(symbol, amount)
        return float(res) if res is not None else 0.0
    except Exception:
        return 0.0

def is_order_size_valid(symbol, amount, price):
    if amount <= 0 or price <= 0:
        return False
    market = exchange.market(symbol) or {}
    limits = market.get("limits") or {}
    min_amt = float((limits.get("amount") or {}).get("min") or 0)
    min_cost = float((limits.get("cost") or {}).get("min") or 5.0)
    if min_amt > 0 and amount < min_amt:
        return False
    if (amount * price) < min_cost:
        return False
    return True

def safe_create_order(symbol, order_type, side, amount, price=None, params=None):
    try:
        return exchange.create_order(
            symbol=symbol,
            type=order_type,
            side=side,
            amount=amount,
            price=price,
            params=params or {},
        )
    except AttributeError as ae:
        if "'NoneType' object has no attribute 'find'" in str(ae):
            return {"status": "submitted_with_parser_warning"}
        raise ae

# ==========================================================
# 4. FUNGSI INDIKATOR TEKNIKAL
# ==========================================================
def add_indicators(df):
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    high_low = df["high"] - df["low"]
    high_close = np.abs(df["high"] - df["close"].shift())
    low_close = np.abs(df["low"] - df["close"].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df["atr"] = tr.rolling(14).mean()

    up_move = df["high"] - df["high"].shift()
    down_move = df["low"].shift() - df["low"]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    plus_di = 100 * (pd.Series(plus_dm).rolling(14).mean() / df["atr"])
    minus_di = 100 * (pd.Series(minus_dm).rolling(14).mean() / df["atr"])
    dx = (np.abs(plus_di - minus_di) / (plus_di + minus_di).replace(0, np.nan)) * 100
    df["adx"] = dx.rolling(14).mean()

    df["vol_ma20"] = df["volume"].rolling(20).mean()
    return df

# ==========================================================
# 5. PEMINDAI KOIN & PENGAMBIL DATA DENGAN CACHE
# ==========================================================
def get_sorted_symbols():
    tickers = exchange.fetch_tickers()
    valid_coins = []

    for symbol, data in tickers.items():
        if not symbol.endswith(":USDT"):
            continue
        base_coin = symbol.split("/")[0].upper()
        if base_coin.startswith(EXCLUDED_PREFIXES):
            continue
        vol = float(data.get("quoteVolume") or 0)
        if vol >= MIN_VOLUME_USDT:
            valid_coins.append((symbol, vol))

    valid_coins.sort(key=lambda x: x[1])
    return [c[0] for c in valid_coins]

def get_df_cached(symbol, timeframe, limit=80):
    key = (symbol, timeframe)
    if key in OHLCV_CACHE:
        return OHLCV_CACHE[key]

    for attempt in range(2):
        try:
            time.sleep(0.45)
            ohlcv = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            if not ohlcv or len(ohlcv) < 60:
                OHLCV_CACHE[key] = None
                return None
            df = add_indicators(pd.DataFrame(ohlcv, columns=["ts", "open", "high", "low", "close", "volume"]))
            OHLCV_CACHE[key] = df
            return df
        except Exception as e:
            err_msg = str(e)
            if "100410" in err_msg or "Too many requests" in err_msg:
                time.sleep(5)
            else:
                OHLCV_CACHE[key] = None
                return None
    OHLCV_CACHE[key] = None
    return None

def get_active_symbols():
    positions = exchange.fetch_positions()
    time.sleep(0.3)
    open_orders = exchange.fetch_open_orders()

    active_symbols = set()
    for p in positions:
        if abs(float(p.get("contracts") or 0)) > 0:
            active_symbols.add(p["symbol"])
    for o in open_orders:
        active_symbols.add(o["symbol"])
    return active_symbols

# ==========================================================
# 6. MESIN HITUNG POTENSI SEBELUM ENTRY (SIKAT ATAU LEWATI!)
# ==========================================================
def evaluate_and_execute(symbol, margin_per_slot):
    # A. Hitung Kekuatan Tren 15m (Wajib ADX >= 25 agar tidak masuk di pasar bolak-balik)
    df15 = get_df_cached(symbol, "15m", limit=80)
    if df15 is None or len(df15) < 60:
        return False

    c15 = df15.iloc[-2]
    if pd.isna(c15["adx"]) or pd.isna(c15["ema50"]) or pd.isna(c15["atr"]):
        return False

    if c15["adx"] < 25:
        return False  # Pasar lemah / sideways -> LEWATI

    trend_up_15 = c15["close"] > c15["ema20"] > c15["ema50"]
    trend_down_15 = c15["close"] < c15["ema20"] < c15["ema50"]
    if not trend_up_15 and not trend_down_15:
        return False

    # B. Wajib Selaras dengan Tren Besar 1 Jam (1H)
    df1h = get_df_cached(symbol, "1h", limit=65)
    if df1h is None or len(df1h) < 55:
        return False
    c1h = df1h.iloc[-2]
    if pd.isna(c1h["ema50"]):
        return False

    if trend_up_15 and not (c1h["close"] > c1h["ema20"] > c1h["ema50"]):
        return False
    if trend_down_15 and not (c1h["close"] < c1h["ema20"] < c1h["ema50"]):
        return False

    # C. Hitung Kualitas Candle & Pantulan di 5 Menit (5m)
    df5 = get_df_cached(symbol, "5m", limit=80)
    if df5 is None or len(df5) < 60:
        return False

    c5 = df5.iloc[-2]
    prev5 = df5.iloc[-3]
    if pd.isna(c5["rsi"]) or pd.isna(c5["vol_ma20"]):
        return False

    # Filter Anti-Ekor Panjang (Choppy Wick Filter): Badan candle harus >= 45% dari total tinggi candle
    candle_range = c5["high"] - c5["low"]
    candle_body = abs(c5["close"] - c5["open"])
    if candle_range <= 0 or (candle_body / candle_range) < 0.45:
        return False  # Candle berekor panjang / ragu-ragu -> LEWATI

    # Volume harus di atas rata-rata
    if c5["volume"] < (c5["vol_ma20"] * 1.25):
        return False

    # Jarak harga saat ini ke EMA 20 tidak boleh sudah lari jauh (wajib dekat area pantulan <= 0.8%)
    if abs(c5["close"] - c5["ema20"]) / c5["close"] > 0.008:
        return False

    side = None
    if trend_up_15 and (46 <= c5["rsi"] <= 62):
        if (prev5["low"] <= prev5["ema20"] * 1.003) and (c5["close"] > c5["ema20"]) and (c5["close"] > c5["open"]):
            side = "buy"
    elif trend_down_15 and (38 <= c5["rsi"] <= 54):
        if (prev5["high"] >= prev5["ema20"] * 0.997) and (c5["close"] < c5["ema20"]) and (c5["close"] < c5["open"]):
            side = "sell"

    if not side:
        return False

    # D. HITUNG MATEMATIKA RISIKO (SL ALAMI) VS RUANG POTENSI PROFIT (CLEARANCE)
    ticker = exchange.fetch_ticker(symbol)
    if not ticker or not ticker.get("last"):
        return False
    entry_price = float(ticker["last"])

    # Hitung Swing Low/High 12 candle terakhir (1 jam terakhir di 5m) sebagai batas SL alami
    swing_low = df5["low"].iloc[-14:-1].min()
    swing_high = df5["high"].iloc[-14:-1].max()

    # Hitung Tembok Resistensi/Support 60 candle terakhir (5 jam terakhir di 5m)
    wall_high = df5["high"].iloc[-60:-2].max()
    wall_low = df5["low"].iloc[-60:-2].min()

    if side == "buy":
        raw_sl_pct = (entry_price - (swing_low * 0.998)) / entry_price
        potential_profit_pct = (wall_high - entry_price) / entry_price
    else:
        raw_sl_pct = ((swing_high * 1.002) - entry_price) / entry_price
        potential_profit_pct = (entry_price - wall_low) / entry_price

    # 1. Cek apakah jarak SL alami masuk akal (antara 1.0% s/d 2.2% gerak harga = -5% s/d -11% ROI)
    if not (MIN_SL_PRICE_PCT <= raw_sl_pct <= MAX_SL_PRICE_PCT):
        print(f"[LEWATI {symbol}] Jarak SL alami ({raw_sl_pct*100:.2f}%) di luar batas aman 1.0%-2.2%.")
        return False

    # 2. Cek apakah ruang potensi profit minimal 1.6x dari jarak SL (Risk-to-Reward >= 1 : 1.6)
    rr_ratio = potential_profit_pct / raw_sl_pct
    if rr_ratio < MIN_RR_RATIO:
        print(f"[LEWATI {symbol}] Ruang profit mentok tembok (R:R hanya 1:{rr_ratio:.2f}, wajib >= 1:{MIN_RR_RATIO}).")
        return False

    # LOLOS SEMUA HITUNGAN! -> SIKAT!
    amount = safe_amount(symbol, (margin_per_slot * LEVERAGE) / entry_price)
    if not is_order_size_valid(symbol, amount, entry_price):
        return False

    pos_side = "LONG" if side == "buy" else "SHORT"
    close_side = "sell" if side == "buy" else "buy"

    exchange.set_leverage(LEVERAGE, symbol, params={"side": pos_side})
    time.sleep(0.3)

    # Target aktivasi trailing dipasang di 1.5x jarak SL (minimal +2.0% gerak harga = +10% ROI)
    target_act_pct = max(0.020, raw_sl_pct * 1.50)

    if side == "buy":
        sl_price = safe_price(symbol, entry_price * (1 - raw_sl_pct))
        act_price = safe_price(symbol, entry_price * (1 + target_act_pct))
    else:
        sl_price = safe_price(symbol, entry_price * (1 + raw_sl_pct))
        act_price = safe_price(symbol, entry_price * (1 - target_act_pct))

    safe_create_order(
        symbol=symbol,
        order_type="market",
        side=side,
        amount=amount,
        params={
            "positionSide": pos_side,
            "stopLoss": {
                "stopPrice": sl_price,
                "workingType": "MARK_PRICE",
            },
        },
    )
    time.sleep(0.5)

    safe_create_order(
        symbol=symbol,
        order_type="TRAILING_STOP_MARKET",
        side=close_side,
        amount=amount,
        params={
            "positionSide": pos_side,
            "activationPrice": act_price,
            "priceRate": TRAILING_PRICE_RATE,
            "workingType": "CONTRACT_PRICE",
        },
    )

    sl_roi = raw_sl_pct * LEVERAGE * 100
    tp_roi = (target_act_pct - TRAILING_PRICE_RATE) * LEVERAGE * 100
    print(f"[SIKAT {pos_side}] {symbol} @ {entry_price} | SL: {sl_price} (-{sl_roi:.1f}% ROI) | Kunci Trailing: {act_price} (Lantai +{tp_roi:.1f}% ROI) | R:R 1:{rr_ratio:.1f}")
    return True

# ==========================================================
# 7. ORCHESTRATOR UTAMA
# ==========================================================
def run_bot():
    print("=== MEMULAI PEMINDAIAN & HITUNG POTENSI BINGX ===")
    exchange.load_markets()

    active_symbols = get_active_symbols()
    slots_available = MAX_ACTIVE_SLOTS - len(active_symbols)

    print(f"Slot Terpakai: {len(active_symbols)}/{MAX_ACTIVE_SLOTS} | Koin Aktif: {list(active_symbols)}")
    if slots_available <= 0:
        print("Seluruh 3 slot sudah terisi. Menunggu posisi selesai.")
        return

    balance = exchange.fetch_balance()
    usdt_total = float(balance["USDT"]["total"])
    usdt_free = float(balance["USDT"]["free"])

    margin_per_slot = usdt_total * MARGIN_ALLOCATION

    if usdt_free < margin_per_slot or (margin_per_slot * LEVERAGE) < 5.0:
        print(f"Saldo bebas ({usdt_free:.2f} USDT) atau nilai posisi per slot belum memenuhi minimal order (~5 USDT).")
        return

    symbols = get_sorted_symbols()
    print(f"Total koin KRIPTO > 1M USDT dipindai: {len(symbols)} (Diurutkan dari terkecil/lincah)")

    entries_made = 0
    for sym in symbols:
        if entries_made >= slots_available or usdt_free < margin_per_slot:
            break
        if sym in active_symbols:
            continue
        try:
            if evaluate_and_execute(sym, margin_per_slot):
                active_symbols.add(sym)
                entries_made += 1
                usdt_free -= margin_per_slot
        except Exception as e:
            print(f"Skip {sym}: {e}")

    print(f"=== SIKLUS SELESAI | Transaksi Layak Dieksekusi: {entries_made} ===")

if __name__ == "__main__":
    run_bot()
