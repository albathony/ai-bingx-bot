import os, time, pytz, ccxt
from datetime import datetime
import pandas as pd
import numpy as np

ex = ccxt.bingx({'apiKey': os.environ.get("BINGX_API_KEY"), 'secret': os.environ.get("BINGX_SECRET_KEY"), 'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
TF, LEV, MOD, HMOD = "15m", 2, 0.50, 0.25
ADX_MIN, T_ATR, SHARP_ATR, LOCK, HSL = 25, 1.2, 0.4, 0.004, 0.025

def is_eu():
    h = datetime.now(pytz.timezone('Asia/Jakarta')).hour
    return (h >= 14) or (h < 2)

def ohlcv_r(s, tf=TF, lim=250):
    for i in range(3):
        try: return ex.fetch_ohlcv(s, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2: time.sleep(3)
            else: raise e

def get_syms():
    for _ in range(3):
        try:
            mk = ex.load_markets()
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in mk and mk[g].get('active', True): return ["BTC/USDT:USDT", g]
            return ["BTC/USDT:USDT"]
        except Exception: time.sleep(3)
    return ["BTC/USDT:USDT", "XAUT/USDT:USDT"]

def ind(df):
    df['ema'] = df['close'].ewm(span=200, adjust=False).mean()
    df['avol'] = df['volume'].rolling(20).mean()
    d = df['close'].diff()
    g, l = (d.where(d > 0, 0)).rolling(14).mean(), (-d.where(d < 0, 0)).rolling(14).mean()
    df['rsi'] = 100 - (100 / (1 + (g / l)))
    tr = pd.concat([df['high']-df['low'], np.abs(df['high']-df['close'].shift()), np.abs(df['low']-df['close'].shift())], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    up, dn = df['high']-df['high'].shift(), df['low'].shift()-df['low']
    pdm, mdm = np.where((up > dn) & (up > 0), up, 0.0), np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi, mdi = 100 * (pd.Series(pdm).rolling(14).mean() / df['atr']), 100 * (pd.Series(mdm).rolling(14).mean() / df['atr'])
    df['adx'] = (100 * np.abs(pdi - mdi) / (pdi + mdi)).rolling(14).mean()
    return df

def get_pos(syms):
    for p in ex.fetch_positions(syms):
        c = float(p.get('contracts', 0))
        if c > 0: return p['symbol'], p['side'], c, float(p.get('entryPrice', 0)), int(p.get('timestamp') or p.get('updateTime') or 0)
    return None, None, 0, 0, 0

def entry_ts(s, fb):
    if fb > 0: return fb
    try:
        t = ex.fetch_my_trades(s, limit=5)
        if t: return int(t[-1]['timestamp'])
    except Exception: pass
    return int((time.time() - 900) * 1000)

def calc_qty(s, pr, pct, free_u):
    u = free_u * pct * LEV
    return 0 if u < 11 else float(ex.amount_to_precision(s, u / pr))

def set_sl(s, side, qty, sp):
    for i in range(3):
        try:
            ex.cancel_all_orders(s); time.sleep(1)
            ex.create_order(s, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': float(ex.price_to_precision(s, sp)), 'positionSide': side.upper(), 'reduceOnly': True})
            return
        except Exception as e:
            if i < 2: time.sleep(2)
            else: print(f"SL {s}:", e)

def close_p(s, side, qty):
    for i in range(3):
        try:
            ex.cancel_all_orders(s); time.sleep(1)
            if side == 'long': ex.create_market_sell_order(s, qty, params={"positionSide": "LONG", "reduceOnly": True})
            else: ex.create_market_buy_order(s, qty, params={"positionSide": "SHORT", "reduceOnly": True})
            return
        except Exception as e:
            if i < 2: time.sleep(2)
            else: print(f"Close {s}:", e)

def run_once():
    syms = get_syms()
    for s in syms:
        try: ex.set_leverage(LEV, s, params={"side": "LONG"}); ex.set_leverage(LEV, s, params={"side": "SHORT"}); time.sleep(1)
        except Exception: pass
    asym, aside, aqty, aent, ats = get_pos(syms)
    free_u = float(ex.fetch_balance()['USDT']['free'])
    eu = is_eu(); time.sleep(1)
    for s in syms:
        try:
            df1h = pd.DataFrame(ohlcv_r(s, "1h", 80), columns=['ts','o','h','l','c','v']); time.sleep(1)
            t1h = "up" if df1h['c'].iloc[-2] > df1h['c'].ewm(span=50, adjust=False).mean().iloc[-2] else "down"
            df = ind(pd.DataFrame(ohlcv_r(s), columns=['ts','open','high','low','close','volume']))
            c, pv, pv2 = df.iloc[-2], df.iloc[-3], df.iloc[-4]
            pr, vol, av, atr, rsi = c['close'], c['volume'], c['avol'], c['atr'], c['rsi']
            body, rng = abs(c['close'] - c['open']), c['high'] - c['low']
            solid = (body / rng) >= 0.55 if rng > 0 else False
            bull, bear, vok = c['close'] > c['open'], c['close'] < c['open'], vol >= av
            pv_bull, pv_bear = pv['close'] > pv['open'], pv['close'] < pv['open']
            sharp = (body >= atr * 1.8) and solid
            gboom = any(k in s for k in ["XAUT","PAXG","GOLD"]) and vol >= av * 2.5 and body >= atr * 1.5 and solid
            print(f"[{datetime.now()}] [{'EU/US' if eu else 'ASIA'}] {s} | Hrg:{pr} | 1H:{t1h} | RSI:{rsi:.1f} | Pos:{aside if asym==s else 'None'}")
            if asym == s:
                se = df[df['ts'] >= (entry_ts(s, ats) - 900000)]
                if se.empty: se = df.iloc[-2:]
                if aside == 'long':
                    hi = max(aent, se['high'].max()); lk = ((hi - aent) / aent) >= LOCK
                    if lk:
                        tr = max(hi - (atr * (SHARP_ATR if (bull and sharp) else T_ATR)), aent * 1.0025)
                        if pr < tr: close_p(s, 'long', aqty); print(f"PROFIT LONG {s}"); return
                        if tr < pr * 0.999: set_sl(s, 'long', aqty, tr)
                    elif (not eu) and bear and pr >= aent * 1.003: close_p(s, 'long', aqty); print(f"PROFIT ASIA LONG {s}"); return
                    if eu and rsi < 30 and bull and vok and (aqty * pr) < (free_u * LEV * 0.8):
                        q = calc_qty(s, pr, MOD, free_u)
                        if q > 0:
                            ex.create_market_buy_order(s, q, params={"positionSide": "LONG"}); time.sleep(2)
                            _, _, nqty, nent, _ = get_pos([s])
                            set_sl(s, 'long', nqty or (aqty + q), (nent or aent) * (1 - HSL)); print(f"DCA LONG {s}"); return
                elif aside == 'short':
                    lo = min(aent, se['low'].min()); lk = ((aent - lo) / aent) >= LOCK
                    if lk:
                        tr = min(lo + (atr * (SHARP_ATR if (bear and sharp) else T_ATR)), aent * 0.9975)
                        if pr > tr: close_p(s, 'short', aqty); print(f"PROFIT SHORT {s}"); return
                        if tr > pr * 1.001: set_sl(s, 'short', aqty, tr)
                    elif (not eu) and bull and pr <= aent * 0.997: close_p(s, 'short', aqty); print(f"PROFIT ASIA SHORT {s}"); return
                    if eu and rsi > 70 and bear and vok and (aqty * pr) < (free_u * LEV * 0.8):
                        q = calc_qty(s, pr, MOD, free_u)
                        if q > 0:
                            ex.create_market_sell_order(s, q, params={"positionSide": "SHORT"}); time.sleep(2)
                            _, _, nqty, nent, _ = get_pos([s])
                            set_sl(s, 'short', nqty or (aqty + q), (nent or aent) * (1 + HSL)); print(f"DCA SHORT {s}"); return
            elif asym is None:
                if eu and c['adx'] > ADX_MIN and vok:
                    q = calc_qty(s, pr, MOD, free_u)
                    if q > 0 and t1h == "up" and pr > c['ema'] and bull and rsi < 75: ex.create_market_buy_order(s, q, params={"positionSide": "LONG"}); set_sl(s, 'long', q, pr * (1 - HSL)); print(f"BUKA LONG {s}"); return
                    if q > 0 and t1h == "down" and pr < c['ema'] and bear and rsi > 25: ex.create_market_sell_order(s, q, params={"positionSide": "SHORT"}); set_sl(s, 'short', q, pr * (1 + HSL)); print(f"BUKA SHORT {s}"); return
                if eu and gboom:
                    q = calc_qty(s, pr, HMOD, free_u)
                    if q > 0 and bull and rsi < 75: ex.create_market_buy_order(s, q, params={"positionSide": "LONG"}); set_sl(s, 'long', q, pr * (1 - HSL)); print(f"LONG VOL {s}"); return
                    if q > 0 and bear and rsi > 25: ex.create_market_sell_order(s, q, params={"positionSide": "SHORT"}); set_sl(s, 'short', q, pr * (1 + HSL)); print(f"SHORT VOL {s}"); return
                elif not eu and vok:
                    q = calc_qty(s, pr, HMOD, free_u)
                    if q > 0 and pv2['rsi'] < 28 and pv_bull and bull and pr > pv['close']: ex.create_market_buy_order(s, q, params={"positionSide": "LONG"}); set_sl(s, 'long', q, pr * (1 - HSL)); print(f"LONG ASIA 2C {s}"); return
                    if q > 0 and pv2['rsi'] > 72 and pv_bear and bear and pr < pv['close']: ex.create_market_sell_order(s, q, params={"positionSide": "SHORT"}); set_sl(s, 'short', q, pr * (1 + HSL)); print(f"SHORT ASIA 2C {s}"); return
        except Exception as e: print(f"Err {s}:", e)
        time.sleep(3)

if __name__ == "__main__":
    run_once()
