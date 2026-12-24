import os
import time
import ccxt
import pandas as pd
import numpy as np

# ==========================================================
# 1. KONFIGURASI UTAMA (FINAL v5 - FIX CCXT ORDER PARSER)
# ==========================================================
API_KEY = os.getenv("BINGX_API_KEY", "MASUKKAN_API_KEY_ANDA")
SECRET_KEY = os.getenv("BINGX_SECRET_KEY", "MASUKKAN_SECRET_KEY_ANDA")

LEVERAGE = 5                     # Leverage 5x
MARGIN_ALLOCATION = 0.20         # Alokasi 20% dari saldo per posisi
MAX_ACTIVE_SLOTS = 3             # Maksimal 3 koin/posisi aktif bersamaan
MIN_VOLUME_USDT = 1_000_000      # Minimal volume 24 jam > 1 Juta USDT

# Manajemen Risiko & Pengunci Profit Bersih +16% ROI
SL_ROI_PCT = 0.11                # Stop Loss -11% ROI (-2.2% gerak harga, tahan wick)
TP_GERGAJI_ROI_PCT = 0.165       # TP Tetap +16.5% ROI (bersih ~16% setelah fee)

# Strategi 1: Trailing baru aktif setelah profit besar, lantai bersih terkunci di +16% ROI
TRAILING_ACTIVATION_ROI = 0.195  # Aktif di +19.5% ROI (+3.9% gerak harga)
TRAILING_CALLBACK_RATE = 0.60    # Callback 0.60% gerak harga (= 3.0% ROI di lev 5x)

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
    """Membungkus create_order agar bug internal parser ccxt ('NoneType' has no attribute 'find') tidak menggagalkan transaksi."""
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
            # Order sudah diterima server BingX, hanya parser respons ccxt yang gagal membaca timestamp kosong
            return {"status": "submitted_with_parser_warning"}
        raise ae

# ==========================================================
# 4. FUNGSI INDIKATOR TEKNIKAL
# ==========================================================
def add_indicators(df):
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()

    df["bb_mid"] = df["close"].rolling(20).mean()
    df["bb_std"] = df["close"].rolling(20).std()
    df["bb_upper"] = df["bb_mid"] + (2 * df["bb_std"])
    df["bb_lower"] = df["bb_mid"] - (2 * df["bb_std"])
    df["dc_high"] = df["high"].rolling(20).max()
    df["dc_low"] = df["low"].rolling(20).min()

    delta = df["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / loss.replace(0, np.nan)
    df["rsi"] = 100 - (100 / (1 + rs))

    high_low = df["high"] - df["low"]
    high_close = np.abs(df["high"] - df["close"].shift())
    low_close = np.abs(df["low"] - df["close"].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()

    up_move = df["high"] - df["high"].shift()
    down_move = df["low"].shift() - df["low"]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    plus_di = 100 * (pd.Series(plus_dm).rolling(14).mean() / atr)
    minus_di = 100 * (pd.Series(minus_dm).rolling(14).mean() / atr)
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

def get_df_cached(symbol, timeframe, limit=70):
    key = (symbol, timeframe)
    if key in OHLCV_CACHE:
        return OHLCV_CACHE[key]

    for attempt in range(2):
        try:
            time.sleep(0.55)
            ohlcv = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            if not ohlcv or len(ohlcv) < 55:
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

def get_active_symbols_and_cleanup():
    positions = exchange.fetch_positions()
    time.sleep(0.4)
    open_orders = exchange.fetch_open_orders()

    active_symbols = set()
    active_pos_map = {}

    for p in positions:
        contracts = abs(float(p.get("contracts") or 0))
        if contracts > 0:
            sym = p["symbol"]
            active_symbols.add(sym)
            active_pos_map[sym] = active_pos_map.get(sym, 0) + 1

    orders_by_symbol = {}
    for o in open_orders:
        sym = o["symbol"]
        orders_by_symbol.setdefault(sym, []).append(o)

    for sym, orders in orders_by_symbol.items():
        active_symbols.add(sym)
        limit_orders = [o for o in orders if o["type"] == "limit"]
        if len(limit_orders) == 1 and sym not in active_pos_map:
            print(f"[CLEANUP] Membatalkan sisa pending order gergaji pada {sym} (harga keluar garis).")
            try:
                exchange.cancel_all_orders(sym)
                active_symbols.discard(sym)
            except Exception as e:
                print(f"Gagal membatalkan order {sym}: {e}")

    return active_symbols

# ==========================================================
# 6. STRATEGI 1: SNIPER TREN + TRAILING LOCK BERSIH +16% ROI
# ==========================================================
def check_and_execute_strategy_1(symbol, margin_per_slot, wide_mode=False):
    df15 = get_df_cached(symbol, "15m", limit=70)
    if df15 is None or len(df15) < 55:
        return False

    c15 = df15.iloc[-2]
    if pd.isna(c15["adx"]) or pd.isna(c15["ema50"]):
        return False

    adx_min = 20 if wide_mode else 25
    trend_up = (c15["close"] > c15["ema20"] > c15["ema50"]) and (c15["adx"] >= adx_min)
    trend_down = (c15["close"] < c15["ema20"] < c15["ema50"]) and (c15["adx"] >= adx_min)

    if not trend_up and not trend_down:
        return False

    df5 = get_df_cached(symbol, "5m", limit=70)
    if df5 is None or len(df5) < 55:
        return False

    c5 = df5.iloc[-2]
    prev5 = df5.iloc[-3]
    if pd.isna(c5["rsi"]) or pd.isna(c5["vol_ma20"]):
        return False

    vol_mult = 1.25 if wide_mode else 1.50
    strong_volume = c5["volume"] > (c5["vol_ma20"] * vol_mult)

    pullback_long = (prev5["low"] <= prev5["ema20"] * 1.003) and (c5["close"] > c5["ema20"]) and (c5["close"] > c5["open"])
    breakout_long = (c5["close"] > df5["high"].iloc[-12:-2].max())
    rsi_ok_long = 46 <= c5["rsi"] <= (70 if wide_mode else 66)

    pullback_short = (prev5["high"] >= prev5["ema20"] * 0.997) and (c5["close"] < c5["ema20"]) and (c5["close"] < c5["open"])
    breakout_short = (c5["close"] < df5["low"].iloc[-12:-2].min())
    rsi_ok_short = (30 if wide_mode else 34) <= c5["rsi"] <= 54

    side = None
    if trend_up and strong_volume and rsi_ok_long and (pullback_long or (wide_mode and breakout_long)):
        side = "buy"
    elif trend_down and strong_volume and rsi_ok_short and (pullback_short or (wide_mode and breakout_short)):
        side = "sell"

    if not side:
        return False

    ticker = exchange.fetch_ticker(symbol)
    if not ticker or not ticker.get("last"):
        return False
    entry_price = float(ticker["last"])
    amount = safe_amount(symbol, (margin_per_slot * LEVERAGE) / entry_price)

    if not is_order_size_valid(symbol, amount, entry_price):
        return False

    pos_side = "LONG" if side == "buy" else "SHORT"
    close_side = "sell" if side == "buy" else "buy"

    exchange.set_leverage(LEVERAGE, symbol, params={"side": pos_side})
    time.sleep(0.3)

    sl_move = SL_ROI_PCT / LEVERAGE
    act_move = TRAILING_ACTIVATION_ROI / LEVERAGE

    if side == "buy":
        sl_price = safe_price(symbol, entry_price * (1 - sl_move))
        act_price = safe_price(symbol, entry_price * (1 + act_move))
    else:
        sl_price = safe_price(symbol, entry_price * (1 + sl_move))
        act_price = safe_price(symbol, entry_price * (1 - act_move))

    # 1. Buka Posisi + SL Awal (-11% ROI)
    safe_create_order(
        symbol=symbol,
        order_type="market",
        side=side,
        amount=amount,
        params={
            "positionSide": pos_side,
            "stopLoss": {"stopLossPrice": sl_price, "price": sl_price, "workingType": "MARK_PRICE"},
        },
    )
    time.sleep(0.5)

    # 2. Pasang Trailing Stop Server-Side (Aktif +19.5% ROI, Callback 3% ROI -> Lantai bersih +16% ROI)
    safe_create_order(
        symbol=symbol,
        order_type="TRAILING_STOP_MARKET",
        side=close_side,
        amount=amount,
        params={
            "positionSide": pos_side,
            "activationPrice": act_price,
            "callbackRate": TRAILING_CALLBACK_RATE,
            "workingType": "CONTRACT_PRICE",
        },
    )

    mode_label = "LEBAR" if wide_mode else "SELEKTIF"
    print(f"[STRATEGI 1 - {mode_label}] Entry {pos_side} {symbol} @ {entry_price} | SL: {sl_price} | Trailing Aktif: {act_price}")
    return True

# ==========================================================
# 7. STRATEGI 2: KOIN GERGAJI ATAP & LANTAI (2 ARAH)
# ==========================================================
def check_and_execute_strategy_2_gergaji(symbol, margin_per_slot):
    margin_per_side = margin_per_slot / 2
    df = get_df_cached(symbol, "15m", limit=70)
    if df is None or len(df) < 55:
        return False

    last = df.iloc[-2]
    if pd.isna(last["adx"]) or pd.isna(last["bb_upper"]) or last["adx"] >= 20:
        return False

    atap = (last["bb_upper"] + last["dc_high"]) / 2
    lantai = (last["bb_lower"] + last["dc_low"]) / 2
    if lantai <= 0 or atap <= lantai:
        return False

    lebar_lorong_pct = (atap - lantai) / lantai
    if not (0.048 <= lebar_lorong_pct <= 0.10):
        return False

    posisi_relatif = (last["close"] - lantai) / (atap - lantai)
    if not (0.30 <= posisi_relatif <= 0.70):
        return False

    sl_move = SL_ROI_PCT / LEVERAGE
    tp_move = TP_GERGAJI_ROI_PCT / LEVERAGE

    buy_entry = safe_price(symbol, lantai)
    buy_sl = safe_price(symbol, buy_entry * (1 - sl_move))
    buy_tp = safe_price(symbol, buy_entry * (1 + tp_move))
    buy_amt = safe_amount(symbol, (margin_per_side * LEVERAGE) / buy_entry)

    sell_entry = safe_price(symbol, atap)
    sell_sl = safe_price(symbol, sell_entry * (1 + sl_move))
    sell_tp = safe_price(symbol, sell_entry * (1 - tp_move))
    sell_amt = safe_amount(symbol, (margin_per_side * LEVERAGE) / sell_entry)

    if not is_order_size_valid(symbol, buy_amt, buy_entry) or not is_order_size_valid(symbol, sell_amt, sell_entry):
        return False

    exchange.set_leverage(LEVERAGE, symbol, params={"side": "LONG"})
    time.sleep(0.3)
    exchange.set_leverage(LEVERAGE, symbol, params={"side": "SHORT"})
    time.sleep(0.3)

    safe_create_order(
        symbol=symbol,
        order_type="limit",
        side="buy",
        amount=buy_amt,
        price=buy_entry,
        params={
            "positionSide": "LONG",
            "takeProfit": {"takeProfitPrice": buy_tp, "price": buy_tp, "workingType": "MARK_PRICE"},
            "stopLoss": {"stopLossPrice": buy_sl, "price": buy_sl, "workingType": "MARK_PRICE"},
        },
    )
    time.sleep(0.4)

    safe_create_order(
        symbol=symbol,
        order_type="limit",
        side="sell",
        amount=sell_amt,
        price=sell_entry,
        params={
            "positionSide": "SHORT",
            "takeProfit": {"takeProfitPrice": sell_tp, "price": sell_tp, "workingType": "MARK_PRICE"},
            "stopLoss": {"stopLossPrice": sell_sl, "price": sell_sl, "workingType": "MARK_PRICE"},
        },
    )

    print(f"[STRATEGI 2 - GERGAJI] Pasang 2 Arah {symbol} | Lantai Buy: {buy_entry} (TP {buy_tp}) | Atap Sell: {sell_entry} (TP {sell_tp})")
    return True

# ==========================================================
# 8. ORCHESTRATOR UTAMA
# ==========================================================
def run_bot():
    print("=== MEMULAI PEMINDAIAN BINGX FUTURES ===")
    exchange.load_markets()

    active_symbols = get_active_symbols_and_cleanup()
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
    print(f"Total koin KRIPTO > 1M USDT ditemukan: {len(symbols)} (Diurutkan dari terkecil/lincah)")

    entries_made = 0

    for sym in symbols[:50]:
        if entries_made >= slots_available or usdt_free < margin_per_slot:
            break
        if sym in active_symbols:
            continue
        try:
            if check_and_execute_strategy_1(sym, margin_per_slot, wide_mode=False):
                active_symbols.add(sym)
                entries_made += 1
                usdt_free -= margin_per_slot
        except Exception as e:
            print(f"Skip {sym} (Tahap 1): {e}")

    if entries_made == 0 and slots_available > 0:
        print("Tahap 1 sepi sinyal -> Memperlebar pemindaian Strategi 1...")
        for sym in symbols:
            if entries_made >= slots_available or usdt_free < margin_per_slot:
                break
            if sym in active_symbols:
                continue
            try:
                if check_and_execute_strategy_1(sym, margin_per_slot, wide_mode=True):
                    active_symbols.add(sym)
                    entries_made += 1
                    usdt_free -= margin_per_slot
            except Exception as e:
                print(f"Skip {sym} (Tahap 2): {e}")

    if entries_made == 0 and slots_available > 0:
        print("Pasar sideways -> Memindai Koin Gergaji (Strategi 2)...")
        for sym in symbols[:94]:
            if entries_made >= slots_available or usdt_free < margin_per_slot:
                break
            if sym in active_symbols:
                continue
            try:
                if check_and_execute_strategy_2_gergaji(sym, margin_per_slot):
                    active_symbols.add(sym)
                    entries_made += 1
                    usdt_free -= margin_per_slot
            except Exception as e:
                print(f"Skip {sym} (Tahap 3 Gergaji): {e}")

    print(f"=== SIKLUS SELESAI | Transaksi Baru Dibuka: {entries_made} ===")

if __name__ == "__main__":
    run_bot()
