import os
import time
from datetime import datetime
import pytz
import ccxt
import pandas as pd
import numpy as np

API_KEY = os.environ.get("BINGX_API_KEY")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY")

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

def fetch_ohlcv_with_retry(symbol, retries=3):
    for attempt in range(retries):
        try:
            return exchange.fetch_ohlcv(symbol, timeframe=TIMEFRAME, limit=250)
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(3)
            else:
                raise e

def get_valid_symbols():
    for attempt in range(3):
        try:
            markets = exchange.load_markets()
            symbols = ["BTC/USDT:USDT"]
            for gold_cand in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if gold_cand in markets and markets[gold_cand].get('active', True):
                    symbols.append(gold_cand)
                    break
            return symbols
        except Exception:
            time.sleep(3)
    return ["BTC/USDT:USDT", "XAUT/USDT:USDT"]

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

def get_active_position_any(symbols):
    positions = exchange.fetch_positions(symbols)
    for pos in positions:
        contracts = float(pos.get('contracts', 0))
        if contracts > 0:
            return pos['symbol'], pos['side'], contracts, float(pos.get('entryPrice', 0))
    return None, None, 0, 0

def get_order_amount(symbol, price):
    balance = exchange.fetch_balance()
    usdt_free = float(balance['USDT']['free'])
    trade_usdt = usdt_free * MODAL_PERSEN * LEVERAGE
    if trade_usdt < 11:
        return 0
    return float(exchange.amount_to_precision(symbol, trade_usdt / price))

def place_hard_stop_loss(symbol, side, qty, entry_price):
    try:
        exchange.cancel_all_orders(symbol)
        time.sleep(1)
        if side == 'long':
            sl_price = float(exchange.price_to_precision(symbol, entry_price * (1 - HARD_SL_PERSEN)))
            exchange.create_order(symbol, 'STOP_MARKET', 'sell', qty, None, {'stopPrice': sl_price, 'positionSide': 'LONG'})
        elif side == 'short':
            sl_price = float(exchange.price_to_precision(symbol, entry_price * (1 + HARD_SL_PERSEN)))
            exchange.create_order(symbol, 'STOP_MARKET', 'buy', qty, None, {'stopPrice': sl_price, 'positionSide': 'SHORT'})
    except Exception as e:
        print(f"Info Hard SL {symbol}:", e)

def close_position_safely(symbol, side, contracts):
    try:
        exchange.cancel_all_orders(symbol)
        time.sleep(1)
        if side == 'long':
            exchange.create_market_sell_order(symbol, contracts, params={"positionSide": "LONG"})
        elif side == 'short':
            exchange.create_market_buy_order(symbol, contracts, params={"positionSide": "SHORT"})
    except Exception as e:
        print(f"Error tutup posisi {symbol}:", e)

def run_once():
    symbols = get_valid_symbols()
    for sym in symbols:
        try:
            exchange.set_leverage(LEVERAGE, sym, params={"side": "LONG"})
            exchange.set_leverage(LEVERAGE, sym, params={"side": "SHORT"})
            time.sleep(1)
        except Exception:
            pass

    active_sym, active_side, active_contracts, active_entry = get_active_position_any(symbols)
    active_session = in_active_session()
    time.sleep(1)

    for sym in symbols:
        try:
            ohlcv = fetch_ohlcv_with_retry(sym, retries=3)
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
            
            candle_range = c['high'] - c['low']
            candle_body = abs(c['close'] - c['open'])
            is_solid_candle = (candle_body / candle_range) >= 0.45 if candle_range > 0 else False
            
            is_bullish = c['close'] > c['open']
            is_bearish = c['close'] < c['open']
            is_vol_spike = vol > (avg_vol * ENTRY_VOL_MULT)
            is_strong_trend = adx > ADX_THRESHOLD
            
            status_pos = active_side if active_sym == sym else "None"
            print(f"[{datetime.now()}] {sym} | Harga: {price} | Vol: {vol:.1f} vs Avg: {avg_vol:.1f} | RSI: {rsi:.1f} | Posisi: {status_pos}")

            # 1. Keluar Posisi
            if active_sym == sym:
                recent_df = df.iloc[-40:]
                if active_side == 'long':
                    highest_since_entry = max(active_entry, recent_df['high'].max())
                    trail_stop = highest_since_entry - (atr * ATR_MULT)
                    vol_exit = is_bearish and (vol >= avg_vol * ENTRY_VOL_MULT * EXIT_VOL_MULT)
                    if vol_exit or (price < trail_stop):
                        close_position_safely(sym, 'long', active_contracts)
                        print(f"TUTUP LONG {sym} | Puncak: {highest_since_entry} | Trail: {trail_stop:.2f}")
                        return

                elif active_side == 'short':
                    lowest_since_entry = min(active_entry, recent_df['low'].min())
                    trail_stop = lowest_since_entry + (atr * ATR_MULT)
                    vol_exit = is_bullish and (vol >= avg_vol * ENTRY_VOL_MULT * EXIT_VOL_MULT)
                    if vol_exit or (price > trail_stop):
                        close_position_safely(sym, 'short', active_contracts)
                        print(f"TUTUP SHORT {sym} | Lembah: {lowest_since_entry} | Trail: {trail_stop:.2f}")
                        return

                # 3. Smart DCA
                if active_side == 'long' and active_session and (rsi < 30) and is_bullish and is_vol_spike:
                    qty = get_order_amount(sym, price)
                    if qty > 0:
                        exchange.create_market_buy_order(sym, qty, params={"positionSide": "LONG"})
                        place_hard_stop_loss(sym, 'long', active_contracts + qty, active_entry)
                        print(f"SMART DCA LONG {sym}")
                        return

                elif active_side == 'short' and active_session and (rsi > 70) and is_bearish and is_vol_spike:
                    qty = get_order_amount(sym, price)
                    if qty > 0:
                        exchange.create_market_sell_order(sym, qty, params={"positionSide": "SHORT"})
                        place_hard_stop_loss(sym, 'short', active_contracts + qty, active_entry)
                        print(f"SMART DCA SHORT {sym}")
                        return

            # 2. Masuk Posisi Utama
            elif active_sym is None and active_session and is_strong_trend and is_vol_spike and is_solid_candle:
                qty = get_order_amount(sym, price)
                if qty > 0:
                    if (price > ema200) and is_bullish and (rsi < 75):
                        exchange.create_market_buy_order(sym, qty, params={"positionSide": "LONG"})
                        place_hard_stop_loss(sym, 'long', qty, price)
                        print(f"BUKA LONG {sym}")
                        return
                    elif (price < ema200) and is_bearish and (rsi > 25):
                        exchange.create_market_sell_order(sym, qty, params={"positionSide": "SHORT"})
                        place_hard_stop_loss(sym, 'short', qty, price)
                        print(f"BUKA SHORT {sym}")
                        return

        except Exception as e:
            print(f"Error pada {sym}:", e)
        
        time.sleep(3)

if __name__ == "__main__":
    run_once()
