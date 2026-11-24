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
ASIA_MODAL_PERSEN = 0.25   # Modal separuh (25%) untuk keamanan sesi Asia
EMA_LEN = 200
VOL_LEN = 20
ENTRY_VOL_MULT = 1.0
ADX_THRESHOLD = 25
ATR_MULT = 2.5
TIGHT_ATR_MULT = 1.2
ASIA_ATR_MULT = 0.8        # Kunci profit ketat (0.8x ATR) di sesi Asia
PROFIT_LOCK_PCT = 0.004
HARD_SL_PERSEN = 0.025

exchange = ccxt.bingx({
    'apiKey': API_KEY,
    'secret': SECRET_KEY,
    'enableRateLimit': True,
    'options': {'defaultType': 'swap'}
})

def is_eu_us_session():
    now_hour = datetime.now(pytz.timezone('Asia/Jakarta')).hour
    return (now_hour >= 14) or (now_hour < 2)

def fetch_ohlcv_retry(symbol, tf=TIMEFRAME, lim=250):
    for i in range(3):
        try:
            return exchange.fetch_ohlcv(symbol, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2:
                time.sleep(3)
            else:
                raise e

def get_1h_trend(symbol):
    ohlcv_1h = fetch_ohlcv_retry(symbol, tf="1h", lim=80)
    df1h = pd.DataFrame(ohlcv_1h, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    ema50_1h = df1h['c'].ewm(span=50, adjust=False).mean().iloc[-2]
    close_1h = df1h['c'].iloc[-2]
    return "up" if close_1h > ema50_1h else "down"

def get_symbols():
    for _ in range(3):
        try:
            markets = exchange.load_markets()
            syms = ["BTC/USDT:USDT"]
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in markets and markets[g].get('active', True):
                    syms.append(g)
                    break
            return syms
        except Exception:
            time.sleep(3)
    return ["BTC/USDT:USDT", "XAUT/USDT:USDT"]

def calc_ind(df):
    df['ema200'] = df['close'].ewm(span=EMA_LEN, adjust=False).mean()
    df['avg_vol'] = df['volume'].rolling(window=VOL_LEN).mean()
    delta = df['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    df['rsi'] = 100 - (100 / (1 + (gain / loss)))
    hl = df['high'] - df['low']
    hc = np.abs(df['high'] - df['close'].shift())
    lc = np.abs(df['low'] - df['close'].shift())
    df['atr'] = pd.concat([hl, hc, lc], axis=1).max(axis=1).rolling(window=14).mean()
    up = df['high'] - df['high'].shift()
    dn = df['low'].shift() - df['low']
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi = 100 * (pd.Series(pdm).rolling(window=14).mean() / df['atr'])
    mdi = 100 * (pd.Series(mdm).rolling(window=14).mean() / df['atr'])
    df['adx'] = (100 * np.abs(pdi - mdi) / (pdi + mdi)).rolling(window=14).mean()
    return df

def get_pos(syms):
    for p in exchange.fetch_positions(syms):
        c = float(p.get('contracts', 0))
        if c > 0:
            ts = p.get('timestamp') or p.get('updateTime') or 0
            return p['symbol'], p['side'], c, float(p.get('entryPrice', 0)), int(ts)
    return None, None, 0, 0, 0

def get_entry_ts(sym, fallback_ts):
    if fallback_ts > 0:
        return fallback_ts
    try:
        trades = exchange.fetch_my_trades(sym, limit=5)
        if trades:
            return int(trades[-1]['timestamp'])
    except Exception:
        pass
    return int((time.time() - 900) * 1000)

def get_qty(sym, price, pct):
    free = float(exchange.fetch_balance()['USDT']['free'])
    usdt = free * pct * LEVERAGE
    return 0 if usdt < 11 else float(exchange.amount_to_precision(sym, usdt / price))

def set_sl(sym, side, qty, entry):
    try:
        exchange.cancel_all_orders(sym)
        time.sleep(1)
        mult = (1 - HARD_SL_PERSEN) if side == 'long' else (1 + HARD_SL_PERSEN)
        sl = float(exchange.price_to_precision(sym, entry * mult))
        act = 'sell' if side == 'long' else 'buy'
        pside = 'LONG' if side == 'long' else 'SHORT'
        exchange.create_order(sym, 'STOP_MARKET', act, qty, None, {'stopPrice': sl, 'positionSide': pside})
    except Exception as e:
        print(f"Info SL {sym}:", e)

def close_pos(sym, side, qty):
    try:
        exchange.cancel_all_orders(sym)
        time.sleep(1)
        if side == 'long':
            exchange.create_market_sell_order(sym, qty, params={"positionSide": "LONG"})
        else:
            exchange.create_market_buy_order(sym, qty, params={"positionSide": "SHORT"})
    except Exception as e:
        print(f"Err close {sym}:", e)

def run_once():
    syms = get_symbols()
    for s in syms:
        try:
            exchange.set_leverage(LEVERAGE, s, params={"side": "LONG"})
            exchange.set_leverage(LEVERAGE, s, params={"side": "SHORT"})
            time.sleep(1)
        except Exception:
            pass

    act_sym, act_side, act_qty, act_entry, act_ts = get_pos(syms)
    eu_us = is_eu_us_session()
    sess_name = "EU/US" if eu_us else "ASIA"
    time.sleep(1)

    for s in syms:
        try:
            ohlcv = fetch_ohlcv_retry(s)
            time.sleep(1)
            trend_1h = get_1h_trend(s)
            df = calc_ind(pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume']))
            c = df.iloc[-2]
            prev = df.iloc[-3]
            price, vol, avg_vol = c['close'], c['volume'], c['avg_vol']
            ema200, adx, atr, rsi = c['ema200'], c['adx'], c['atr'], c['rsi']
            bull, bear = c['close'] > c['open'], c['close'] < c['open']
            vol_ok = vol >= (avg_vol * ENTRY_VOL_MULT)
            trend = adx > ADX_THRESHOLD
            st = act_side if act_sym == s else "None"
            print(f"[{datetime.now()}] [{sess_name}] {s} | Hrg: {price} | 1H: {trend_1h} | RSI: {rsi:.1f} | Pos: {st}")

            if act_sym == s:
                entry_time = get_entry_ts(s, act_ts)
                since_entry = df[df['timestamp'] >= (entry_time - 900000)]
                if since_entry.empty:
                    since_entry = df.iloc[-2:]

                base_mult = ATR_MULT if eu_us else ASIA_ATR_MULT
                if act_side == 'long':
                    hi = max(act_entry, since_entry['high'].max())
                    m = TIGHT_ATR_MULT if (eu_us and ((hi - act_entry) / act_entry) >= PROFIT_LOCK_PCT) else base_mult
                    tr = hi - (atr * m)
                    if price < tr:
                        close_pos(s, 'long', act_qty)
                        print(f"TUTUP LONG {s} | Puncak: {hi} | Trail({m}x): {tr:.2f}")
                        return
                elif act_side == 'short':
                    lo = min(act_entry, since_entry['low'].min())
                    m = TIGHT_ATR_MULT if (eu_us and ((act_entry - lo) / act_entry) >= PROFIT_LOCK_PCT) else base_mult
                    tr = lo + (atr * m)
                    if price > tr:
                        close_pos(s, 'short', act_qty)
                        print(f"TUTUP SHORT {s} | Lembah: {lo} | Trail({m}x): {tr:.2f}")
                        return

                if act_side == 'long' and eu_us and rsi < 30 and bull and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                        set_sl(s, 'long', act_qty + q, act_entry)
                        print(f"SMART DCA LONG {s}")
                        return
                elif act_side == 'short' and eu_us and rsi > 70 and bear and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                        set_sl(s, 'short', act_qty + q, act_entry)
                        print(f"SMART DCA SHORT {s}")
                        return

            elif act_sym is None:
                # MODE 1: Sesi Eropa & Amerika (14.00 - 02.00 WIB) -> Ikut Tren 1H + 15m
                if eu_us and trend and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        if trend_1h == "up" and price > ema200 and bull and rsi < 75:
                            exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                            set_sl(s, 'long', q, price)
                            print(f"BUKA LONG {s} (EU/US Trend)")
                            return
                        elif trend_1h == "down" and price < ema200 and bear and rsi > 25:
                            exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                            set_sl(s, 'short', q, price)
                            print(f"BUKA SHORT {s} (EU/US Trend)")
                            return

                # MODE 2: Sesi Asia (02.00 - 14.00 WIB) -> Pantulan Area Jenuh (Mean-Reversion)
                elif not eu_us and vol_ok:
                    q = get_qty(s, price, ASIA_MODAL_PERSEN)
                    if q > 0:
                        if prev['rsi'] < 28 and bull:
                            exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                            set_sl(s, 'long', q, price)
                            print(f"BUKA LONG {s} (ASIA Pantulan Jenuh Jual)")
                            return
                        elif prev['rsi'] > 72 and bear:
                            exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                            set_sl(s, 'short', q, price)
                            print(f"BUKA SHORT {s} (ASIA Pantulan Jenuh Beli)")
                            return
        except Exception as e:
            print(f"Err {s}:", e)
        time.sleep(3)

if __name__ == "__main__":
    run_once()
