import os, time, ccxt
from datetime import datetime, timezone
import pandas as pd
import numpy as np

ex = ccxt.bingx({
    'apiKey': os.environ.get("BINGX_API_KEY"),
    'secret': os.environ.get("BINGX_SECRET_KEY"),
    'enableRateLimit': True,
    'options': {'defaultType': 'swap'}
})

LEV, SLOT_PCT = 2, 0.50
ADX_MIN, VOL_MULT = 25, 1.1
LOCK_PCT, FLOOR_PCT = 0.004, 0.0025
HSL_PCT, TRAIL_ATR, SHARP_ATR = 0.020, 1.2, 0.4

def fetch_ohlcv_safe(sym, tf, lim=250):
    for i in range(3):
        try:
            return ex.fetch_ohlcv(sym, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2:
                time.sleep(3)
            else:
                raise e

def get_gold_symbol():
    for _ in range(3):
        try:
            mk = ex.load_markets()
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in mk and mk[g].get('active', True):
                    return g
        except Exception:
            time.sleep(3)
    return "XAUT/USDT:USDT"

def calc_indicators(df):
    df['ema200'] = df['close'].ewm(span=200, adjust=False).mean()
    df['avol'] = df['volume'].rolling(20).mean()
    d = df['close'].diff()
    g = (d.where(d > 0, 0)).rolling(14).mean()
    l = (-d.where(d < 0, 0)).rolling(14).mean().replace(0, np.nan)
    df['rsi'] = (100 - (100 / (1 + (g / l)))).fillna(50)
    tr = pd.concat([
        df['high'] - df['low'],
        np.abs(df['high'] - df['close'].shift()),
        np.abs(df['low'] - df['close'].shift())
    ], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    up = df['high'] - df['high'].shift()
    dn = df['low'].shift() - df['low']
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi = 100 * (pd.Series(pdm).rolling(14).mean() / df['atr'])
    mdi = 100 * (pd.Series(mdm).rolling(14).mean() / df['atr'])
    di_sum = (pdi + mdi).replace(0, np.nan)
    df['adx'] = (100 * np.abs(pdi - mdi) / di_sum).rolling(14).mean().fillna(0)
    return df

def get_active_positions(syms):
    pos_map = {}
    for p in ex.fetch_positions(syms):
        c = float(p.get('contracts', 0))
        if c > 0:
            pos_map[p['symbol']] = (
                p['side'],
                c,
                float(p.get('entryPrice', 0)),
                int(p.get('timestamp') or p.get('updateTime') or 0)
            )
    return pos_map

def get_entry_ts(sym, fb):
    if fb > 0:
        return fb
    try:
        t = ex.fetch_my_trades(sym, limit=5)
        if t:
            return int(t[-1]['timestamp'])
    except Exception:
        pass
    return int((time.time() - 900) * 1000)

def place_stop(sym, side, qty, stop_price):
    for i in range(3):
        try:
            ex.cancel_all_orders(sym)
            time.sleep(1)
            sp = float(ex.price_to_precision(sym, stop_price))
            ex.create_order(
                sym, 'STOP_MARKET',
                'sell' if side == 'long' else 'buy',
                qty, None,
                {'stopPrice': sp, 'positionSide': side.upper()}
            )
            return
        except Exception as e:
            if i < 2:
                time.sleep(2)
            else:
                print(f"SL Err {sym}:", e)

def close_position(sym, side, qty):
    for i in range(3):
        try:
            ex.cancel_all_orders(sym)
            time.sleep(1)
            if side == 'long':
                ex.create_market_sell_order(sym, qty, params={"positionSide": "LONG"})
            else:
                ex.create_market_buy_order(sym, qty, params={"positionSide": "SHORT"})
            return
        except Exception as e:
            if i < 2:
                time.sleep(2)
            else:
                print(f"Close Err {sym}:", e)

def run_once():
    gold = get_gold_symbol()
    btc = "BTC/USDT:USDT"
    syms = [gold, btc]
    configs = [(gold, "15m", "1h"), (btc, "1h", "4h")]
    is_weekend = datetime.now(timezone.utc).weekday() >= 5  # Sabtu & Minggu UTC libur entry emas

    for s in syms:
        try:
            ex.set_leverage(LEV, s, params={"side": "LONG"})
            ex.set_leverage(LEV, s, params={"side": "SHORT"})
            time.sleep(0.5)
        except Exception:
            pass

    pos_map = get_active_positions(syms)
    free_usdt = float(ex.fetch_balance()['USDT']['free'])

    for sym, tf_exec, tf_macro in configs:
        try:
            df_m = pd.DataFrame(fetch_ohlcv_safe(sym, tf_macro, 80), columns=['ts', 'o', 'h', 'l', 'c', 'v'])
            time.sleep(0.5)
            macro_up = df_m['c'].iloc[-2] > df_m['c'].ewm(span=50, adjust=False).mean().iloc[-2]
            df = calc_indicators(pd.DataFrame(fetch_ohlcv_safe(sym, tf_exec, 250), columns=['ts', 'open', 'high', 'low', 'close', 'volume']))
            c = df.iloc[-2]
            pr, atr, rsi, adx = c['close'], c['atr'], c['rsi'], c['adx']
            body, rng = abs(c['close'] - c['open']), c['high'] - c['low']
            solid = (body / rng) >= 0.55 if rng > 0 else False
            bull, bear = c['close'] > c['open'], c['close'] < c['open']
            vol_ok = c['volume'] >= (c['avol'] * VOL_MULT)
            sharp = (body >= atr * 1.8) and solid
            status_pos = pos_map[sym] if sym in pos_map else "None"
            wk_tag = " [WEEKEND-LOCK]" if (sym == gold and is_weekend) else ""
            print(f"[{datetime.now()}] [INST] {sym}{wk_tag} ({tf_exec}/{tf_macro}) | Hrg:{pr} | Macro:{'UP' if macro_up else 'DN'} | ADX:{adx:.1f} | Pos:{status_pos}")

            if sym in pos_map:
                side, qty, entry, ts = pos_map[sym]
                tf_ms = 3600000 if tf_exec == "1h" else 900000
                se = df[df['ts'] >= (get_entry_ts(sym, ts) - tf_ms)]
                if se.empty:
                    se = df.iloc[-2:]
                if side == 'long':
                    hi = max(entry, se['high'].max())
                    gain_pct = (hi - entry) / entry
                    if gain_pct >= LOCK_PCT:
                        floor_p = entry + ((hi - entry) * 0.55) if gain_pct >= 0.010 else entry * (1 + FLOOR_PCT)
                        tr = max(hi - (atr * (SHARP_ATR if (bull and sharp) else TRAIL_ATR)), floor_p)
                        if pr < tr:
                            close_position(sym, 'long', qty)
                            print(f"PROFIT EXIT LONG {sym}")
                            return
                        if tr < pr * 0.999:
                            place_stop(sym, 'long', qty, tr)
                elif side == 'short':
                    lo = min(entry, se['low'].min())
                    gain_pct = (entry - lo) / entry
                    if gain_pct >= LOCK_PCT:
                        floor_p = entry - ((entry - lo) * 0.55) if gain_pct >= 0.010 else entry * (1 - FLOOR_PCT)
                        tr = min(lo + (atr * (SHARP_ATR if (bear and sharp) else TRAIL_ATR)), floor_p)
                        if pr > tr:
                            close_position(sym, 'short', qty)
                            print(f"PROFIT EXIT SHORT {sym}")
                            return
                        if tr > pr * 1.001:
                            place_stop(sym, 'short', qty, tr)
            elif not pos_map:
                if sym == gold and is_weekend:
                    continue
                if adx > ADX_MIN and vol_ok:
                    notional = free_usdt * SLOT_PCT * LEV
                    qty = 0 if notional < 11 else float(ex.amount_to_precision(sym, notional / pr))
                    if qty > 0:
                        if macro_up and pr > c['ema200'] and bull and rsi < 72:
                            ex.create_market_buy_order(sym, qty, params={"positionSide": "LONG"})
                            place_stop(sym, 'long', qty, pr * (1 - HSL_PCT))
                            print(f"ENTRY LONG {sym}")
                            return
                        elif (not macro_up) and pr < c['ema200'] and bear and rsi > 28:
                            ex.create_market_sell_order(sym, qty, params={"positionSide": "SHORT"})
                            place_stop(sym, 'short', qty, pr * (1 + HSL_PCT))
                            print(f"ENTRY SHORT {sym}")
                            return
        except Exception as e:
            print(f"Err {sym}:", e)
        time.sleep(2)

if __name__ == "__main__":
    run_once()
