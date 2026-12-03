import os, time, json, ccxt
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types

ex = ccxt.bingx({'apiKey': os.environ.get("BINGX_API_KEY"), 'secret': os.environ.get("BINGX_SECRET_KEY"), 'enableRateLimit': True, 'options': {'defaultType': 'swap'}})
ai = genai.Client(api_key=os.environ.get("GEMINI_API_KEY")) if os.environ.get("GEMINI_API_KEY") else None
WIB = timezone(timedelta(hours=7))

# [Leverage, SL_Awal, Mulai_Trail, Pemicu_Pyramid, Mult_ATR, Min_ADX]
CFG = {
    "BTC/USDT:USDT":      [5, 0.025, 0.015, 0.018, 3.0, 22.0],
    "1000PEPE/USDT:USDT": [4, 0.040, 0.025, 0.030, 3.2, 24.0]
}

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M')}] {msg}"
    print(txt)
    open("laporan_mingguan.txt", "a", encoding="utf-8").write(txt + "\n")

def get_df(sym, tf):
    df = pd.DataFrame(ex.fetch_ohlcv(sym, tf, limit=100), columns=['ts','o','h','l','c','v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d>0,0).ewm(alpha=1/p).mean() / (-d.where(d<0,0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    tr = pd.concat([df['h']-df['l'], (df['h']-df['c'].shift()).abs(), (df['l']-df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr'] = tr.ewm(alpha=1/14).mean()
    up, dn = df['h'].diff(), -df['l'].diff()
    pdi = 100 * (pd.Series(np.where((up>dn)&(up>0), up, 0)).ewm(alpha=1/14).mean() / df['atr'])
    mdi = 100 * (pd.Series(np.where((dn>up)&(dn>0), dn, 0)).ewm(alpha=1/14).mean() / df['atr'])
    df['adx'] = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).ewm(alpha=1/14).mean().fillna(0)
    return df

def set_sl(sym, side, qty, pr):
    try: ex.cancel_all_orders(sym)
    except: pass
    sp = float(ex.price_to_precision(sym, pr))
    ex.create_order(sym, 'STOP_MARKET', 'sell' if side=='long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
    return sp

def run():
    pos_list = [p for p in ex.fetch_positions(list(CFG.keys())) if float(p.get('contracts', 0)) > 0]
    bal = ex.fetch_balance()['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (Termasuk melindungi order manual BTC Anda)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, hsl, tr_st, pyr_tr, atr_m, _ = CFG[sym]
        df = get_df(sym, "15m")
        live, atr = float(df.iloc[-1]['c']), float(df.iloc[-2]['atr'])
        pct = ((live - entry)/entry if side=='long' else (entry - live)/entry)
        
        # Tambah muatan (Pyramiding) jika profit tembus target & belum pernah pyramid
        if pct >= pyr_tr and (qty * entry) < (total * lev * 0.45) and (free * 0.25 * lev) >= 11:
            aqty = float(ex.amount_to_precision(sym, (free * 0.25 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if side=='long' else 'sell', aqty, None, {'positionSide': side.upper()})
            qty += aqty
            be = set_sl(sym, side, qty, entry * (1.004 if side=='long' else 0.996))
            log(f"PYRAMID {side.upper()} {sym} +{aqty} @ {live} | SL->BE:{be}")

        # Kawal tren besar (Trailing Stop lebar tanpa batas TP)
        if pct >= tr_st:
            tr = max(live - atr*atr_m, entry*1.005) if side=='long' else min(live + atr*atr_m, entry*0.995)
            set_sl(sym, side, qty, tr)
            log(f"TRAIL {side.upper()} {sym} | Profit:{pct*100:+.2f}% | SL:{tr}")
        return

    # 2. CARI TREN BARU (Jika tidak ada posisi sama sekali)
    for sym, (lev, hsl, _, _, _, adx_min) in CFG.items():
        try: ex.set_leverage(lev, sym, params={"side": "LONG"}); ex.set_leverage(lev, sym, params={"side": "SHORT"})
        except: pass
        df15, df1h = get_df(sym, "15m"), get_df(sym, "1h")
        adx, live = float(df15.iloc[-2]['adx']), float(df15.iloc[-1]['c'])
        print(f"[SCAN] {sym} | Hrg:{live} | ADX:{adx:.1f}")
        if adx < adx_min or not ai: continue

        prompt = f"Whale Quant Trader {sym}. 15m closed:{df15.iloc[:-1].tail(8)[['o','h','l','c','v','r6','r12','adx']].round(6).to_dict('records')} | 1h closed:{df1h.iloc[:-1].tail(3)[['c','v','r6','adx']].round(6).to_dict('records')}. Cari awal tren besar/reversal valid anti-whipsaw. Balas JSON: {{\"d\":\"LONG\"/\"SHORT\"/\"WAIT\",\"r\":\"alasan singkat\"}}"
        res = json.loads(ai.models.generate_content(model="gemini-2.5-flash", contents=prompt, config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1)).text)
        dec = res.get("d", "WAIT").upper()
        print(f" -> AI {sym}: {dec} ({res.get('r')})")

        if dec in ["LONG", "SHORT"] and (free * 0.35 * lev) >= 11:
            qty = float(ex.amount_to_precision(sym, (free * 0.35 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if dec=='LONG' else 'sell', qty, None, {'positionSide': dec})
            sl = set_sl(sym, dec.lower(), qty, live * (1 - hsl if dec=='LONG' else 1 + hsl))
            log(f"ENTRY {dec} {sym} Qty:{qty} @ {live} | SL:{sl} | {res.get('r')}")
            return

if __name__ == "__main__":
    run()
