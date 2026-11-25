import os, time, pytz, ccxt
from datetime import datetime
import pandas as pd
import numpy as np

API_KEY = os.environ.get("BINGX_API_KEY")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY")

TIMEFRAME, LEVERAGE = "15m", 2
MODAL_PERSEN, HALF_MODAL = 0.50, 0.25
EMA_LEN, VOL_LEN = 200, 20
ENTRY_VOL_MULT, VOL_BOOM_MULT, VOL_ATR_BODY = 1.0, 2.5, 1.5
ADX_THRESHOLD, ATR_MULT, TIGHT_ATR, FAST_ATR = 25, 2.5, 1.2, 0.8
PROFIT_LOCK_PCT, HARD_SL_PERSEN = 0.004, 0.025

exchange = ccxt.bingx({
    'apiKey': API_KEY, 'secret': SECRET_KEY,
    'enableRateLimit': True, 'options': {'defaultType': 'swap'}
})

def is_eu_us():
    h = datetime.now(pytz.timezone('Asia/Jakarta')).hour
    return (h >= 14) or (h < 2)

def fetch_retry(sym, tf=TIMEFRAME, lim=250):
    for i in range(3):
        try:
            return exchange.fetch_ohlcv(sym, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2: time.sleep(3)
            else: raise e

def get_1h_trend(sym):
    df1h = pd.DataFrame(fetch_retry(sym, "1h", 80), columns=['ts','o','h','l','c','v'])
    ema50 = df1h['c'].ewm(span=50, adjust=False).mean().iloc[-2]
    return "up" if df1h['c'].iloc[-2] > ema50 else "down"

def get_symbols():
    for _ in range(3):
        try:
            mk = exchange.load_markets()
            syms = ["BTC/USDT:USDT"]
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in mk and mk[g].get('active', True):
                    syms.append(g); break
            return syms
        except Exception: time.sleep(3)
    return ["BTC/USDT:USDT", "XAUT/USDT:USDT"]

def calc_ind(df):
    df['ema200'] = df['close'].ewm(span=EMA_LEN, adjust=False).mean()
    df['avg_vol'] = df['volume'].rolling(VOL_LEN).mean()
    d = df['close'].diff()
    g = (d.where(d > 0, 0)).rolling(14).mean()
    l = (-d.where(d < 0, 0)).rolling(14).mean()
    df['rsi'] = 100 - (100 / (1 + (g / l)))
    tr = pd.concat([df['high']-df['low'], np.abs(df['high']-df['close'].shift()), np.abs(df['low']-df['close'].shift())], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    up, dn = df['high']-df['high'].shift(), df['low'].shift()-df['low']
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi = 100 * (pd.Series(pdm).rolling(14).mean() / df['atr'])
    mdi = 100 * (pd.Series(mdm).rolling(14).mean() / df['atr'])
    df['adx'] = (100 * np.abs(pdi - mdi) / (pdi + mdi)).rolling(14).mean()
    return df

def get_pos(syms):
    for p in exchange.fetch_positions(syms):
        c = float(p.get('contracts', 0))
        if c > 0:
            ts = p.get('timestamp') or p.get('updateTime') or 0
            return p['symbol'], p['side'], c, float(p.get('entryPrice', 0)), int(ts)
    return None, None, 0, 0, 0

def get_entry_ts(sym, fb):
    if fb > 0: return fb
    try:
        t = exchange.fetch_my_trades(sym, limit=5)
        if t: return int(t[-1]['timestamp'])
    except Exception: pass
    return int((time.time() - 900) * 1000)

def get_qty(sym, price, pct):
    free = float(exchange.fetch_balance()['USDT']['free'])
    usdt = free * pct * LEVERAGE
    return 0 if usdt < 11 else float(exchange.amount_to_precision(sym, usdt / price))

def set_sl(sym, side, qty, entry):
    try:
        exchange.cancel_all_orders(sym); time.sleep(1)
        sl = float(exchange.price_to_precision(sym, entry * (1 - HARD_SL_PERSEN if side == 'long' else 1 + HARD_SL_PERSEN)))
        exchange.create_order(sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sl, 'positionSide': side.upper()})
    except Exception as e: print(f"SL {sym}:", e)

def close_pos(sym, side, qty):
    try:
        exchange.cancel_all_orders(sym); time.sleep(1)
        if side == 'long': exchange.create_market_sell_order(sym, qty, params={"positionSide": "LONG"})
        else: exchange.create_market_buy_order(sym, qty, params={"positionSide": "SHORT"})
    except Exception as e: print(f"Close {sym}:", e)

def run_once():
    syms = get_symbols()
    for s in syms:
        try:
            exchange.set_leverage(LEVERAGE, s, params={"side": "LONG"})
            exchange.set_leverage(LEVERAGE, s, params={"side": "SHORT"}); time.sleep(1)
        except Exception: pass

    act_sym, act_side, act_qty, act_entry, act_ts = get_pos(syms)
    eu_us = is_eu_us()
    sess = "EU/US" if eu_us else "ASIA"
    time.sleep(1)

    for s in syms:
        try:
            ohlcv = fetch_retry(s); time.sleep(1)
            t1h = get_1h_trend(s)
            df = calc_ind(pd.DataFrame(ohlcv, columns=['timestamp','open','high','low','close','volume']))
            c, prev = df.iloc[-2], df.iloc[-3]
            price, vol, avg_vol = c['close'], c['volume'], c['avg_vol']
            ema200, adx, atr, rsi = c['ema200'], c['adx'], c['atr'], c['rsi']
            body, rng = abs(c['close'] - c['open']), c['high'] - c['low']
            solid = (body / rng) >= 0.55 if rng > 0 else False
            bull, bear = c['close'] > c['open'], c['close'] < c['open']
            vol_ok = vol >= (avg_vol * ENTRY_VOL_MULT)
            is_gold = any(k in s for k in ["XAUT", "PAXG", "GOLD"])
            gold_boom = is_gold and (vol >= avg_vol * VOL_BOOM_MULT) and (body >= atr * VOL_ATR_BODY) and solid
            st = act_side if act_sym == s else "None"
            print(f"[{datetime.now()}] [{sess}] {s} | Hrg: {price} | 1H: {t1h} | RSI: {rsi:.1f} | Pos: {st}")

            if act_sym == s:
                se = df[df['timestamp'] >= (get_entry_ts(s, act_ts) - 900000)]
                if se.empty: se = df.iloc[-2:]
                bm = ATR_MULT if eu_us else FAST_ATR
                if act_side == 'long':
                    hi = max(act_entry, se['high'].max())
                    lk = eu_us and ((hi - act_entry) / act_entry) >= PROFIT_LOCK_PCT
                    tr = max(hi - (atr * (TIGHT_ATR if lk else bm)), act_entry * 1.0015) if lk else hi - (atr * bm)
                    # Sesi Asia: biarkan naik selama candle hijau, tutup cepat saat muncul candle merah & sudah profit bersih (> +0.2%)
                    asia_rev = (not eu_us) and bear and (price >= act_entry * 1.002)
                    if price < tr or asia_rev:
                        close_pos(s, 'long', act_qty); print(f"TUTUP LONG {s} | Hrg: {price} | Trail: {tr:.2f}"); return
                elif act_side == 'short':
                    lo = min(act_entry, se['low'].min())
                    lk = eu_us and ((act_entry - lo) / act_entry) >= PROFIT_LOCK_PCT
                    tr = min(lo + (atr * (TIGHT_ATR if lk else bm)), act_entry * 0.9985) if lk else lo + (atr * bm)
                    asia_rev = (not eu_us) and bull and (price <= act_entry * 0.998)
                    if price > tr or asia_rev:
                        close_pos(s, 'short', act_qty); print(f"TUTUP SHORT {s} | Hrg: {price} | Trail: {tr:.2f}"); return

                if act_side == 'long' and eu_us and rsi < 30 and bull and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                        set_sl(s, 'long', act_qty + q, act_entry); print(f"DCA LONG {s}"); return
                elif act_side == 'short' and eu_us and rsi > 70 and bear and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                        set_sl(s, 'short', act_qty + q, act_entry); print(f"DCA SHORT {s}"); return

            elif act_sym is None:
                if eu_us and adx > ADX_THRESHOLD and vol_ok:
                    q = get_qty(s, price, MODAL_PERSEN)
                    if q > 0:
                        if t1h == "up" and price > ema200 and bull and rsi < 75:
                            exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                            set_sl(s, 'long', q, price); print(f"BUKA LONG {s} (TREND)"); return
                        elif t1h == "down" and price < ema200 and bear and rsi > 25:
                            exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                            set_sl(s, 'short', q, price); print(f"BUKA SHORT {s} (TREND)"); return

                if eu_us and gold_boom:
                    q = get_qty(s, price, HALF_MODAL)
                    if q > 0:
                        if bull and rsi < 75:
                            exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                            set_sl(s, 'long', q, price); print(f"BUKA LONG {s} (GOLD VOLATILE)"); return
                        elif bear and rsi > 25:
                            exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                            set_sl(s, 'short', q, price); print(f"BUKA SHORT {s} (GOLD VOLATILE)"); return

                elif not eu_us and vol_ok:
                    q = get_qty(s, price, HALF_MODAL)
                    if q > 0:
                        if prev['rsi'] < 28 and bull:
                            exchange.create_market_buy_order(s, q, params={"positionSide": "LONG"})
                            set_sl(s, 'long', q, price); print(f"BUKA LONG {s} (ASIA)"); return
                        elif prev['rsi'] > 72 and bear:
                            exchange.create_market_sell_order(s, q, params={"positionSide": "SHORT"})
                            set_sl(s, 'short', q, price); print(f"BUKA SHORT {s} (ASIA)"); return
        except Exception as e: print(f"Err {s}:", e)
        time.sleep(3)

if __name__ == "__main__":
    run_once()
