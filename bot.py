import os
import time
import threading
from datetime import datetime
import pytz
import ccxt
import pandas as pd
import numpy as np
from flask import Flask

app = Flask(__name__)

@app.route('/')
def home():
    return "AI Pro BingX Bot is Awake & Running 24/7!"

# --- AMBIL KUNCI API DARI SERVER RENDER ---
API_KEY = os.environ.get("BINGX_API_KEY")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY")

# --- PENGATURAN PARAMETER PROFESIONAL ---
SYMBOL = "BTC/USDT:USDT"
TIMEFRAME = "15m"
LEVERAGE = 2
MODAL_PERSEN = 0.50      # Menggunakan 50% saldo tersedia per posisi
EMA_LEN = 200
VOL_LEN = 20
ENTRY_VOL_MULT = 2.0     # Masuk jika volume > 2x rata-rata
EXIT_VOL_MULT = 1.0      # Keluar jika volume balik arah >= volume masuk
ADX_THRESHOLD = 25       # Minimal kekuatan tren
ATR_MULT = 2.5           # Pengunci profit otomatis (Trailing Stop)
HARD_SL_PERSEN = 0.025   # Pengaman fisik di server BingX (-2.5%)
USE_SESSION = True       # Aktif jam ramai lembaga (14:00 - 02:00 WIB)

exchange = ccxt.bingx({
    'apiKey': API_KEY,
    'secret': SECRET_KEY,
    'enableRateLimit': True,
    'options': {'defaultType': 'swap'}
})

entry_volume = None
trail_stop = None
dca_used = False

def in_active_session():
    if not USE_SESSION:
        return True
    tz = pytz.timezone('Asia/Jakarta')
    now_hour = datetime.now(tz).hour
    return (now_hour >= 14) or (now_hour < 2)

def calculate_indicators(df):
    df['ema200'] = df['close'].ewm(span=EMA_LEN, adjust=False).mean()
    df['avg_vol'] = df['volume'].rolling(window=VOL_LEN).mean()
    
    # RSI 14
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / loss
    df['rsi'] = 100 - (100 / (1 + rs))
    
    # ATR & ADX 14
    high_low = df['high'] - df['low']
    high_close = np.abs(df['high'] - df['close'].shift())
    low_close = np.abs(df['low'] - df['close'].shift())
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    df['atr'] = tr.rolling(window=14).mean()
    
    up_move = df['high'] - df['high'].shift()
    down_move = df['low'].shift() - df['low']
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    plus_di = 100 * (pd.Series(plus_dm).rolling(window=14).mean() / df['atr'])
    minus_di = 100 * (pd.Series(minus_dm).rolling(window=14).mean() / df['atr'])
    dx = 100 * np.abs(plus_di - minus_di) / (plus_di + minus_di)
    df['adx'] = dx.rolling(window=14).mean()
    return df

def get_position():
    positions = exchange.fetch_positions([SYMBOL])
    for pos in positions:
        contracts = float(pos.get('contracts', 0))
        if contracts > 0:
            return pos['side'], contracts, float(pos.get('entryPrice', 0))
    return None, 0, 0

def get_order_amount(price):
    balance = exchange.fetch_balance()
    usdt_free = float(balance['USDT']['free'])
    trade_usdt = usdt_free * MODAL_PERSEN * LEVERAGE
    if trade_usdt < 11:  # Minimal order BingX > 10 USDT
        return 0
    return round(trade_usdt / price, 4)

def place_hard_stop_loss(side, qty, entry_price):
    try:
        exchange.cancel_all_orders(SYMBOL)
        if side == 'long':
            sl_price = round(entry_price * (1 - HARD_SL_PERSEN), 1)
            exchange.create_order(SYMBOL, 'STOP_MARKET', 'sell', qty, None, {'stopPrice': sl_price, 'positionSide': 'LONG'})
        elif side == 'short':
            sl_price = round(entry_price * (1 + HARD_SL_PERSEN), 1)
            exchange.create_order(SYMBOL, 'STOP_MARKET', 'buy', qty, None, {'stopPrice': sl_price, 'positionSide': 'SHORT'})
    except Exception as e:
        print("Info Hard SL:", e)

def close_position_safely(side, contracts):
    try:
        exchange.cancel_all_orders(SYMBOL)
        if side == 'long':
            exchange.create_market_sell_order(SYMBOL, contracts, params={"positionSide": "LONG"})
        elif side == 'short':
            exchange.create_market_buy_order(SYMBOL, contracts, params={"positionSide": "SHORT"})
    except Exception as e:
        print("Error tutup posisi:", e)

def run_ai_bot():
    global entry_volume, trail_stop, dca_used
    try:
        exchange.set_leverage(LEVERAGE, SYMBOL, params={"side": "LONG"})
        exchange.set_leverage(LEVERAGE, SYMBOL, params={"side": "SHORT"})
    except Exception as e:
        print("Info Leverage:", e)

    while True:
        try:
            ohlcv = exchange.fetch_ohlcv(SYMBOL, timeframe=TIMEFRAME, limit=250)
            df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            df = calculate_indicators(df)
            
            curr = df.iloc[-1]
            prev = df.iloc[-2]
            
            price = curr['close']
            vol = curr['volume']
            avg_vol = prev['avg_vol']
            ema200 = curr['ema200']
            adx = curr['adx']
            atr = curr['atr']
            rsi = curr['rsi']
            
            is_bullish = curr['close'] > curr['open']
            is_bearish = curr['close'] < curr['open']
            is_vol_spike = vol > (avg_vol * ENTRY_VOL_MULT)
            is_strong_trend = adx > ADX_THRESHOLD
            active_session = in_active_session()
            
            side, contracts, entry_price = get_position()

            # Pemulihan otomatis jika server Render baru restart saat ada posisi terbuka
            if side is not None and trail_stop is None:
                entry_volume = avg_vol * ENTRY_VOL_MULT
                trail_stop = (price - atr * ATR_MULT) if side == 'long' else (price + atr * ATR_MULT)

            # --- 1. LOGIKA KELUAR POSISI ---
            if side == 'long':
                new_stop = curr['high'] - (atr * ATR_MULT)
                trail_stop = max(trail_stop, new_stop)
                vol_exit = is_bearish and (vol >= entry_volume * EXIT_VOL_MULT)
                
                if vol_exit or (price < trail_stop):
                    close_position_safely('long', contracts)
                    print(f"[{datetime.now()}] TUTUP LONG di {price}")
                    entry_volume = None
                    trail_stop = None
                    dca_used = False

            elif side == 'short':
                new_stop = curr['low'] + (atr * ATR_MULT)
                trail_stop = min(trail_stop, new_stop)
                vol_exit = is_bullish and (vol >= entry_volume * EXIT_VOL_MULT)
                
                if vol_exit or (price > trail_stop):
                    close_position_safely('short', contracts)
                    print(f"[{datetime.now()}] TUTUP SHORT di {price}")
                    entry_volume = None
                    trail_stop = None
                    dca_used = False

            # --- 2. LOGIKA MASUK POSISI UTAMA ---
            if side is None and active_session and is_strong_trend and is_vol_spike:
                qty = get_order_amount(price)
                if qty > 0:
                    if (price > ema200) and is_bullish:
                        exchange.create_market_buy_order(SYMBOL, qty, params={"positionSide": "LONG"})
                        place_hard_stop_loss('long', qty, price)
                        entry_volume = vol
                        trail_stop = price - (atr * ATR_MULT)
                        dca_used = False
                        print(f"[{datetime.now()}] BUKA LONG di {price}")
                    elif (price < ema200) and is_bearish:
                        exchange.create_market_sell_order(SYMBOL, qty, params={"positionSide": "SHORT"})
                        place_hard_stop_loss('short', qty, price)
                        entry_volume = vol
                        trail_stop = price + (atr * ATR_MULT)
                        dca_used = False
                        print(f"[{datetime.now()}] BUKA SHORT di {price}")

            # --- 3. LOGIKA SMART DCA ---
            if side == 'long' and not dca_used and active_session and (rsi < 30) and is_bullish and is_vol_spike:
                qty = get_order_amount(price)
                if qty > 0:
                    exchange.create_market_buy_order(SYMBOL, qty, params={"positionSide": "LONG"})
                    place_hard_stop_loss('long', contracts + qty, entry_price)
                    entry_volume = max(entry_volume or 0, vol)
                    dca_used = True
                    print(f"[{datetime.now()}] SMART DCA LONG di {price}")

            elif side == 'short' and not dca_used and active_session and (rsi > 70) and is_bearish and is_vol_spike:
                qty = get_order_amount(price)
                if qty > 0:
                    exchange.create_market_sell_order(SYMBOL, qty, params={"positionSide": "SHORT"})
                    place_hard_stop_loss('short', contracts + qty, entry_price)
                    entry_volume = max(entry_volume or 0, vol)
                    dca_used = True
                    print(f"[{datetime.now()}] SMART DCA SHORT di {price}")

        except Exception as e:
            print("Error loop:", e)
        
        time.sleep(10)

if __name__ == "__main__":
    t = threading.Thread(target=run_ai_bot)
    t.daemon = True
    t.start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
