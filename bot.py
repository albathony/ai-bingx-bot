import os
from datetime import datetime
import pytz
import ccxt
import pandas as pd
import numpy as np

API_KEY = os.environ.get("BINGX_API_KEY")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY")

SYMBOL = "BTC/USDT:USDT"
TIMEFRAME = "15m"
LEVERAGE = 2
MODAL_PERSEN = 0.50
EMA_LEN = 200
VOL_LEN = 20
ENTRY_VOL_MULT = 2.0
EXIT_VOL_MULT = 1.0
ADX_THRESHOLD = 25
ATR_MULT = 2.5
HARD_SL_PERSEN = 0.025
USE_SESSION = True

exchange = ccxt.bingx({
    'apiKey': API_KEY,
    'secret': SECRET_KEY,
    'enableRateLimit': True,
    'options': {'defaultType': 'swap'}
})

def in_active_session():
    if not USE_SESSION:
        return True
    tz = pytz.timezone('Asia/Jakarta')
    now_hour = datetime.now(tz).hour
    return (now_hour >= 14) or (now_hour < 2)

def calculate_indicators(df):
    df['ema200'] = df['close'].ewm(span=EMA_LEN, adjust=False).mean()
    df['avg_vol'] = df['volume'].rolling(window=VOL_LEN).mean()
    
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / loss
    df['rsi'] = 100 - (100 / (1 + rs))
    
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
    if trade_usdt < 11:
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

def run_once():
    try:
        exchange.set_leverage(LEVERAGE, SYMBOL, params={"side": "LONG"})
        exchange.set_leverage(LEVERAGE, SYMBOL, params={"side": "SHORT"})
    except Exception:
        pass

    ohlcv = exchange.fetch_ohlcv(SYMBOL, timeframe=TIMEFRAME, limit=250)
    df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
    df = calculate_indicators(df)
    
    c = df.iloc[-2]
    price = c['close']
    vol = c['volume']
    avg_vol = c['avg_vol']
    ema200 = c['ema200']
    adx = c['adx']
    atr = c['atr']
    rsi = c['rsi']
    
    is_bullish = c['close'] > c['open']
    is_bearish = c['close'] < c['open']
    is_vol_spike = vol > (avg_vol * ENTRY_VOL_MULT)
    is_strong_trend = adx > ADX_THRESHOLD
    active_session = in_active_session()
    
    side, contracts, entry_price = get_position()
    print(f"[{datetime.now()}] Cek Pasar | Harga: {price} | Vol: {vol:.1f} vs Avg: {avg_vol:.1f} | Posisi: {side}")

    # 1. Keluar Posisi (Pro Chandelier High-Water Mark Trailing)
    if side is not None:
        recent_df = df.iloc[-40:]
        if side == 'long':
            highest_since_entry = max(entry_price, recent_df['high'].max())
            trail_stop = highest_since_entry - (atr * ATR_MULT)
            vol_exit = is_bearish and (vol >= avg_vol * ENTRY_VOL_MULT * EXIT_VOL_MULT)
            if vol_exit or (price < trail_stop):
                close_position_safely('long', contracts)
                print(f"TUTUP LONG | Puncak: {highest_since_entry} | Trail: {trail_stop:.1f}")
                return

        elif side == 'short':
            lowest_since_entry = min(entry_price, recent_df['low'].min())
            trail_stop = lowest_since_entry + (atr * ATR_MULT)
            vol_exit = is_bullish and (vol >= avg_vol * ENTRY_VOL_MULT * EXIT_VOL_MULT)
            if vol_exit or (price > trail_stop):
                close_position_safely('short', contracts)
                print(f"TUTUP SHORT | Lembah: {lowest_since_entry} | Trail: {trail_stop:.1f}")
                return

    # 2. Masuk Posisi Utama
    if side is None and active_session and is_strong_trend and is_vol_spike:
        qty = get_order_amount(price)
        if qty > 0:
            if (price > ema200) and is_bullish:
                exchange.create_market_buy_order(SYMBOL, qty, params={"positionSide": "LONG"})
                place_hard_stop_loss('long', qty, price)
                print("BUKA LONG")
            elif (price < ema200) and is_bearish:
                exchange.create_market_sell_order(SYMBOL, qty, params={"positionSide": "SHORT"})
                place_hard_stop_loss('short', qty, price)
                print("BUKA SHORT")

    # 3. Smart DCA
    elif side == 'long' and active_session and (rsi < 30) and is_bullish and is_vol_spike:
        qty = get_order_amount(price)
        if qty > 0:
            exchange.create_market_buy_order(SYMBOL, qty, params={"positionSide": "LONG"})
            place_hard_stop_loss('long', contracts + qty, entry_price)
            print("SMART DCA LONG")

    elif side == 'short' and active_session and (rsi > 70) and is_bearish and is_vol_spike:
        qty = get_order_amount(price)
        if qty > 0:
            exchange.create_market_sell_order(SYMBOL, qty, params={"positionSide": "SHORT"})
            place_hard_stop_loss('short', contracts + qty, entry_price)
            print("SMART DCA SHORT")

if __name__ == "__main__":
    run_once()
