import os, time, ccxt
from datetime import datetime, timezone, timedelta
import pandas as pd
import numpy as np

ex = ccxt.bingx({'apiKey': os.environ.get("BINGX_API_KEY"), 'secret': os.environ.get("BINGX_SECRET_KEY"), 'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
LEV, SLOT_PCT, ADX_MIN, VOL_MULT = 2, 0.50, 25, 1.1
LOCK_PCT, FLOOR_PCT, HSL_PCT, TRAIL_ATR = 0.005, 0.0015, 0.020, 1.8
WIB = timezone(timedelta(hours=7))

def catat_log(teks):
    baris = f"[{datetime.now(WIB).strftime('%Y-%m-%d %H:%M WIB (%a)')}] {teks}"
    print(baris)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f: f.write(baris + "\n")

def fetch_ohlcv_safe(sym, tf, lim=250):
    for i in range(3):
        try: return ex.fetch_ohlcv(sym, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2: time.sleep(3)
            else: raise e

def get_gold_symbol():
    for _ in range(3):
        try:
            mk = ex.load_markets()
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in mk and mk[g].get('active', True): return g
        except Exception: time.sleep(3)
    return "XAUT/USDT:USDT"

def calc_indicators(df):
    df['ema200'], df['avol'] = df['close'].ewm(span=200, adjust=False).mean(), df['volume'].rolling(20).mean()
    d = df['close'].diff()
    g, l = (d.where(d > 0, 0)).rolling(14).mean(), (-d.where(d < 0, 0)).rolling(14).mean().replace(0, np.nan)
    df['rsi'] = (100 - (100 / (1 + (g / l)))).fillna(50)
    tr = pd.concat([df['high']-df['low'], np.abs(df['high']-df['close'].shift()), np.abs(df['low']-df['close'].shift())], axis=1).max(axis=1)
    df['atr'] = tr.rolling(14).mean()
    up, dn = df['high']-df['high'].shift(), df['low'].shift()-df['low']
    pdm, mdm = np.where((up > dn) & (up > 0), up, 0.0), np.where((dn > up) & (dn > 0), dn, 0.0)
    pdi, mdi = 100 * (pd.Series(pdm).rolling(14).mean() / df['atr']), 100 * (pd.Series(mdm).rolling(14).mean() / df['atr'])
    df['adx'] = (100 * np.abs(pdi - mdi) / (pdi + mdi).replace(0, np.nan)).rolling(14).mean().fillna(0)
    return df

def get_active_positions(syms):
    pos_map = {}
    for p in ex.fetch_positions(syms):
        c = float(p.get('contracts', 0))
        if c > 0: pos_map[p['symbol']] = (p['side'], c, float(p.get('entryPrice', 0)), int(p.get('timestamp') or p.get('updateTime') or 0))
    return pos_map

def get_entry_ts(sym, fb):
    try:
        t = ex.fetch_my_trades(sym, limit=5)
        if t: return int(t[-1]['timestamp'])
    except Exception: pass
    return fb if fb > 0 else int(time.time() * 1000)

def log_last_closed_trade(sym, bal_usdt):
    try:
        trades = ex.fetch_my_trades(sym, limit=3)
        sudah = open("laporan_mingguan.txt").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            if pnl != 0 and tid not in sudah:
                catat_log(f"TUTUP SERVER [{sym}] | ID:{tid} | Arah:{t['side'].upper()} | Hrg:{t['price']} | PnL:{pnl:+.4f} USDT | Saldo:{bal_usdt:.2f} USDT")
                sudah += tid
    except Exception: pass

def clear_all_stops(sym):
    for p in [{}, {'type': 'STOP_MARKET'}, {'stop': True}]:
        try: ex.cancel_all_orders(sym, params=p)
        except Exception: pass
    try:
        for o in ex.fetch_open_orders(sym, params={'stop': True}):
            try: ex.cancel_order(o['id'], sym, params={'stop': True})
            except Exception: pass
    except Exception: pass

def place_stop(sym, side, qty, stop_price):
    for i in range(3):
        try:
            clear_all_stops(sym); time.sleep(1)
            sp = float(ex.price_to_precision(sym, stop_price))
            ex.create_order(sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
            return sp
        except Exception as e:
            if i < 2: time.sleep(2)
            else: print(f"SL Err {sym}:", e)
    return stop_price

def close_position(sym, side, qty):
    for i in range(3):
        try:
            clear_all_stops(sym); time.sleep(1)
            if side == 'long': ex.create_market_sell_order(sym, qty, params={"positionSide": "LONG"})
            else: ex.create_market_buy_order(sym, qty, params={"positionSide": "SHORT"})
            return
        except Exception as e:
            if i < 2: time.sleep(2)
            else: print(f"Close Err {sym}:", e)

def run_once():
    gold, btc = get_gold_symbol(), "BTC/USDT:USDT"
    syms, configs = [gold, btc], [(gold, "15m", "1h"), (btc, "1h", "4h")]
    is_weekend = datetime.now(timezone.utc).weekday() >= 5
    for s in syms:
        try: ex.set_leverage(LEV, s, params={"side": "LONG"}); ex.set_leverage(LEV, s, params={"side": "SHORT"}); time.sleep(0.5)
        except Exception: pass

    pos_map = get_active_positions(syms)
    free_usdt = float(ex.fetch_balance()['USDT']['free'])
    if not os.path.exists("laporan_mingguan.txt"): catat_log(f"MULAI PENCATATAN MINGGUAN | Saldo Awal: {free_usdt:.2f} USDT")

    for sym, tf_exec, tf_macro in configs:
        try:
            df_m = pd.DataFrame(fetch_ohlcv_safe(sym, tf_macro, 80), columns=['ts', 'o', 'h', 'l', 'c', 'v']); time.sleep(0.5)
            macro_up = df_m['c'].iloc[-2] > df_m['c'].ewm(span=50, adjust=False).mean().iloc[-2]
            df = calc_indicators(pd.DataFrame(fetch_ohlcv_safe(sym, tf_exec, 250), columns=['ts', 'open', 'high', 'low', 'close', 'volume']))
            c, live = df.iloc[-2], df.iloc[-1]
            pr, atr, rsi, adx = c['close'], c['atr'], c['rsi'], c['adx']
            live_pr = live['close']
            live_bull, live_bear = live['close'] > live['open'], live['close'] < live['open']
            bull, bear = c['close'] > c['open'], c['close'] < c['open']
            vol_ok = c['volume'] >= (c['avol'] * VOL_MULT)
            wk_tag = " [WEEKEND-LOCK]" if (sym == gold and is_weekend) else ""
            print(f"[INST] {sym}{wk_tag} ({tf_exec}/{tf_macro}) | Hrg:{live_pr} | Macro:{'UP' if macro_up else 'DN'} | ADX:{adx:.1f} | RSI:{rsi:.1f} | Live:{'UP' if live_bull else ('DN' if live_bear else 'FLAT')} | Pos:{pos_map[sym] if sym in pos_map else 'None'}")

            if sym in pos_map:
                side, qty, entry, ts = pos_map[sym]
                ets = get_entry_ts(sym, ts)
                se = df[df['ts'] >= ets]
                if side == 'long':
                    hi = max(entry, live_pr, se['high'].max() if not se.empty else entry)
                    gain_pct, cur_pct = (hi - entry) / entry, ((live_pr - entry) / entry) * 100
                    if gain_pct >= LOCK_PCT:
                        tr = max(hi - (atr * TRAIL_ATR), entry + ((hi - entry) * 0.50)) if gain_pct >= 0.010 else entry * (1 + FLOOR_PCT)
                        if live_pr < tr:
                            close_position(sym, 'long', qty); time.sleep(1)
                            catat_log(f"KELUAR PROFIT [{sym}] LONG | Entry:{entry} -> Exit:{live_pr} | Profit Hrg:{cur_pct:+.2f}% | Saldo:{float(ex.fetch_balance()['USDT']['free']):.2f} USDT"); return
                        if tr < live_pr * 0.999: place_stop(sym, 'long', qty, tr)
                elif side == 'short':
                    lo = min(entry, live_pr, se['low'].min() if not se.empty else entry)
                    gain_pct, cur_pct = (entry - lo) / entry, ((entry - live_pr) / entry) * 100
                    if gain_pct >= LOCK_PCT:
                        tr = min(lo + (atr * TRAIL_ATR), entry - ((entry - lo) * 0.50)) if gain_pct >= 0.010 else entry * (1 - FLOOR_PCT)
                        if live_pr > tr:
                            close_position(sym, 'short', qty); time.sleep(1)
                            catat_log(f"KELUAR PROFIT [{sym}] SHORT | Entry:{entry} -> Exit:{live_pr} | Profit Hrg:{cur_pct:+.2f}% | Saldo:{float(ex.fetch_balance()['USDT']['free']):.2f} USDT"); return
                        if tr > live_pr * 1.001: place_stop(sym, 'short', qty, tr)
            elif not pos_map:
                log_last_closed_trade(sym, free_usdt)
                if sym == gold and is_weekend: continue
                if adx > ADX_MIN and vol_ok:
                    notional = free_usdt * SLOT_PCT * LEV
                    qty = 0 if notional < 11 else float(ex.amount_to_precision(sym, notional / live_pr))
                    if qty > 0:
                        if macro_up and pr > c['ema200'] and bull and live_bull and rsi < 62:
                            ex.create_market_buy_order(sym, qty, params={"positionSide": "LONG"})
                            sp = place_stop(sym, 'long', qty, live_pr * (1 - HSL_PCT))
                            catat_log(f"MASUK [{sym}] LONG | Hrg:{live_pr} | Qty:{qty} | Modal:{free_usdt*SLOT_PCT:.2f} USDT (2x) | SL Awal:{sp}"); return
                        elif (not macro_up) and pr < c['ema200'] and bear and live_bear and rsi > 38:
                            ex.create_market_sell_order(sym, qty, params={"positionSide": "SHORT"})
                            sp = place_stop(sym, 'short', qty, live_pr * (1 + HSL_PCT))
                            catat_log(f"MASUK [{sym}] SHORT | Hrg:{live_pr} | Qty:{qty} | Modal:{free_usdt*SLOT_PCT:.2f} USDT (2x) | SL Awal:{sp}"); return
        except Exception as e: print(f"Err {sym}:", e)
        time.sleep(2)

if __name__ == "__main__":
    run_once()
