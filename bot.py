import os, time, ccxt
from datetime import datetime
import pandas as pd
import numpy as np

ex = ccxt.bingx({'apiKey': os.environ.get("BINGX_API_KEY"), 'secret': os.environ.get("BINGX_SECRET_KEY"), 'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
TF, LEV, MOD = "15m", 2, 0.50
TP_PCT, SL_PCT = 0.0045, 0.0065  # TP +0.45% (+0.90% di 2x, jauh di atas fee 0.20%), SL -0.65%

def ohlcv_r(s, tf=TF, lim=100):
    for i in range(3):
        try: return ex.fetch_ohlcv(s, timeframe=tf, limit=lim)
        except Exception as e:
            if i < 2: time.sleep(2)
            else: raise e

def get_syms():
    for _ in range(3):
        try:
            mk = ex.load_markets()
            for g in ["XAUT/USDT:USDT", "PAXG/USDT:USDT", "GOLD/USDT:USDT"]:
                if g in mk and mk[g].get('active', True): return ["BTC/USDT:USDT", g]
            return ["BTC/USDT:USDT"]
        except Exception: time.sleep(2)
    return ["BTC/USDT:USDT", "XAUT/USDT:USDT"]

def has_pos(syms):
    for p in ex.fetch_positions(syms):
        if float(p.get('contracts', 0)) > 0: return True
    return False

def place_brackets(s, side, qty, entry):
    act = 'sell' if side == 'long' else 'buy'
    ps = side.upper()
    tp = float(ex.price_to_precision(s, entry * (1 + TP_PCT if side == 'long' else 1 - TP_PCT)))
    sl = float(ex.price_to_precision(s, entry * (1 - SL_PCT if side == 'long' else 1 + SL_PCT)))
    for i in range(3):
        try:
            ex.cancel_all_orders(s); time.sleep(1)
            ex.create_order(s, 'TAKE_PROFIT_MARKET', act, qty, None, {'stopPrice': tp, 'positionSide': ps})
            time.sleep(0.5)
            ex.create_order(s, 'STOP_MARKET', act, qty, None, {'stopPrice': sl, 'positionSide': ps})
            print(f"BRACKET {s} {ps} | TP: {tp} | SL: {sl}")
            return
        except Exception as e:
            if i < 2: time.sleep(2)
            else: print(f"Err Bracket {s}:", e)

def run_once():
    syms = get_syms()
    for s in syms:
        try: ex.set_leverage(LEV, s, params={"side": "LONG"}); ex.set_leverage(LEV, s, params={"side": "SHORT"}); time.sleep(0.5)
        except Exception: pass
    if has_pos(syms):
        print(f"[{datetime.now()}] Posisi aktif dikawal TP/SL server BingX."); return
    free_u = float(ex.fetch_balance()['USDT']['free'])
    for s in syms:
        try:
            df1h = pd.DataFrame(ohlcv_r(s, "1h", 60), columns=['ts','o','h','l','c','v']); time.sleep(0.5)
            t1h = "up" if df1h['c'].iloc[-2] > df1h['c'].ewm(span=50, adjust=False).mean().iloc[-2] else "down"
            df = pd.DataFrame(ohlcv_r(s), columns=['ts','open','high','low','close','volume'])
            d = df['close'].diff()
            g, l = (d.where(d > 0, 0)).rolling(14).mean(), (-d.where(d < 0, 0)).rolling(14).mean()
            df['rsi'] = 100 - (100 / (1 + (g / l)))
            df['avol'] = df['volume'].rolling(20).mean()
            c = df.iloc[-2]
            pr, vol, av, rsi = c['close'], c['volume'], c['avol'], c['rsi']
            bull, bear, vok = c['close'] > c['open'], c['close'] < c['open'], vol >= (av * 1.1)
            print(f"[{datetime.now()}] [SCALP] {s} | Hrg:{pr} | 1H:{t1h} | RSI:{rsi:.1f}")
            u = free_u * MOD * LEV
            qty = 0 if u < 11 else float(ex.amount_to_precision(s, u / pr))
            if qty > 0:
                if t1h == "up" and bull and (40 <= rsi <= 68) and vok:
                    ex.create_market_buy_order(s, qty, params={"positionSide": "LONG"}); time.sleep(1)
                    place_brackets(s, 'long', qty, pr); return
                elif t1h == "down" and bear and (32 <= rsi <= 60) and vok:
                    ex.create_market_sell_order(s, qty, params={"positionSide": "SHORT"}); time.sleep(1)
                    place_brackets(s, 'short', qty, pr); return
        except Exception as e: print(f"Err {s}:", e)
        time.sleep(2)

if __name__ == "__main__":
    run_once()
