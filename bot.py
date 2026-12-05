import os, time, json, re, ccxt, urllib.request
import xml.etree.ElementTree as ET
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types

ex = ccxt.bingx({
    'apiKey': os.environ.get("BINGX_API_KEY"),
    'secret': os.environ.get("BINGX_SECRET_KEY"),
    'enableRateLimit': True,
    'options': {'defaultType': 'swap'}
})
ai = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
WIB = timezone(timedelta(hours=7))

# [Leverage, Min_SL_Pct, Max_SL_Pct, Trailing_Callback_Rate_Pct]
CFG = {
    "BTC/USDT:USDT":      [5, 0.018, 0.035, 0.55],
    "1000PEPE/USDT:USDT": [4, 0.028, 0.045, 0.75]
}

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def get_df(sym, tf):
    df = pd.DataFrame(ex.fetch_ohlcv(sym, tf, limit=40), columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    return df

def ambil_berita_terbaru():
    try:
        req = urllib.request.Request("https://cointelegraph.com", headers={'User-Agent': 'Mozilla/5.0'})
        xml_data = urllib.request.urlopen(req, timeout=5).read()
        root = ET.fromstring(xml_data)
        judul = [item.find('title').text for item in root.findall('.//item')[:5]]
        return " | ".join(judul)
    except Exception:
        return "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO TERBARU: {berita}\n\n{prompt}"
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.6-flash"):
        try:
            res = ai.models.generate_content(
                model=model_name,
                contents=prompt_lengkap,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1)
            )
            match = re.search(r'\{.*\}', res.text.strip(), re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception:
            print(f"Model {model_name} sibuk, mencoba cadangan...")
            time.sleep(2)
    return {"act": "WAIT", "sl": 0, "r": "Server AI padat"}

def pasang_pelindung_realtime(sym, side, qty, entry_pr, sl_pr, trail_pct):
    """Memasang SL awal + Trailing Stop Real-Time langsung di server BingX (eksekusi 0.1 detik)."""
    try:
        ex.cancel_all_orders(sym)
    except Exception:
        pass
    close_side = 'sell' if side == 'long' else 'buy'
    pos_side = side.upper()
    sp = float(ex.price_to_precision(sym, sl_pr))
    # 1. Stop Loss Pelindung Awal
    ex.create_order(sym, 'STOP_MARKET', close_side, qty, None, {'stopPrice': sp, 'positionSide': pos_side})
    # 2. Trailing Stop Server BingX (aktif otomatis begitu untung +0.40% harga / +2% ROI 5x)
    act_pr = float(ex.price_to_precision(sym, entry_pr * (1.004 if side == 'long' else 0.996)))
    try:
        ex.create_order(
            sym, 'TRAILING_STOP_MARKET', close_side, qty, None,
            {'activationPrice': act_pr, 'priceRate': trail_pct, 'positionSide': pos_side}
        )
    except Exception as e:
        print(f"Info Trailing Server: {e}")
    return sp

def run():
    pos_list = [p for p in ex.fetch_positions(list(CFG.keys())) if float(p.get('contracts', 0)) > 0]
    bal = ex.fetch_balance()['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (Trailing Real-Time Server BingX + Kompas 1h & 2h)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, _, trail_pct = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100

        # Pastikan Trailing Stop Real-Time selalu terpasang di server BingX (termasuk untuk posisi saat ini)
        try:
            open_ords = ex.fetch_open_orders(sym)
            has_trail = any('TRAILING' in str(o.get('type', '')).upper() for o in open_ords)
            if not has_trail:
                sl_def = entry * (1 - min_sl) if side == 'long' else entry * (1 + min_sl)
                pasang_pelindung_realtime(sym, side, qty, entry, sl_def, trail_pct)
                print(f"[SYNC-TRAIL] Trailing Stop Real-Time {trail_pct}% dipasang ke server BingX untuk {sym}")
        except Exception:
            pass

        prompt = (
            f"Kamu Whale Trend Trader {sym} ({lev}x). Gunakan 1h & 2h sebagai kompas tren panjang! "
            f"Server BingX sudah mengawal Trailing Stop real-time {trail_pct}% otomatis. "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI {pnl_pct*lev:+.2f}%). "
            f"15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Putuskan: HOLD (biarkan Trailing Server BingX mengawal gelombang besar!), ADD (profit > +1.8% & momentum 1h/2h sangat kuat), atau CLOSE (HANYA jika struktur besar 2h jebol parah/bahaya berita mendadak). "
            f'Balas JSON: {{"act":"HOLD"/"ADD"/"CLOSE", "sl": 0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, rsn = dec.get("act", "HOLD").upper(), dec.get("r", "-")
        print(f"[AI-MANAGE] {sym} ({pnl_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            try: ex.cancel_all_orders(sym)
            except Exception: pass
            ex.create_order(sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI CLOSE {side.upper()} {sym} @ {live} ({pnl_pct:+.2f}%) | {rsn}")
        elif act == "ADD" and (qty * entry) < (total * lev * 0.45) and (free * 0.25 * lev) >= 11:
            aqty = float(ex.amount_to_precision(sym, (free * 0.25 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if side == 'long' else 'sell', aqty, None, {'positionSide': side.upper()})
            qty += aqty
            sl_set = pasang_pelindung_realtime(sym, side, qty, live, entry, trail_pct)
            log(f"AI ADD {side.upper()} {sym} +{aqty} @ {live} | Trail:{trail_pct}% | {rsn}")
        return

    # 2. CARI PELUANG TREN BESAR & INSTANT RE-ENTRY (TANPA COOLDOWN)
    for sym, (lev, min_sl, max_sl, trail_pct) in CFG.items():
        try:
            ex.set_leverage(lev, sym, params={"side": "LONG"})
            ex.set_leverage(lev, sym, params={"side": "SHORT"})
        except Exception:
            pass
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        r6_5m, r6_15m = float(df5.iloc[-1]['r6']), float(df15.iloc[-1]['r6'])
        r6_1h = float(df1h.iloc[-1]['r6'])

        if (30 <= r6_5m <= 70) and (32 <= r6_15m <= 68) and (32 <= r6_1h <= 68):
            print(f"[SKIP-CHOPPY] {sym} @ {live} | RSI6(5m):{r6_5m:.1f} | RSI6(1h):{r6_1h:.1f}")
            continue

        prompt = (
            f"Kamu Sniper Whale Trader {sym} ({lev}x). Analisa berita + Multi-Timeframe (5m, 15m, 1h, 2h). "
            f"Harga Live: {live}. "
            f"5m (6 candle): {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Pilih LONG atau SHORT jika tren besar 1h & 2h kuat (termasuk Re-Entry segera setelah Take Profit jika tren masih berlanjut!) dan BUKAN pasar gergaji sideways. Jika ragu, pilih WAIT. "
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, sl_ai, rsn = dec.get("act", "WAIT").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} -> {act} | {rsn}")

        if act in ["LONG", "SHORT"] and (free * 0.35 * lev) >= 11:
            if act == "LONG":
                sl_final = min(sl_ai, live * (1 - min_sl)) if sl_ai > 0 else live * (1 - min_sl)
                sl_final = max(sl_final, live * (1 - max_sl))
            else:
                sl_final = max(sl_ai, live * (1 + min_sl)) if sl_ai > 0 else live * (1 + min_sl)
                sl_final = min(sl_final, live * (1 + max_sl))

            qty = float(ex.amount_to_precision(sym, (free * 0.35 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sp = pasang_pelindung_realtime(sym, act.lower(), qty, live, sl_final, trail_pct)
            log(f"SNIPER {act} {sym} Qty:{qty} @ {live} | SL:{sp} | Trail:{trail_pct}% | {rsn}")
            return

if __name__ == "__main__":
    for percobaan in range(1, 6):
        try:
            run()
            break
        except Exception as e:
            print(f"Server sibuk (percobaan {percobaan}/5): {e}")
            if percobaan < 5:
                time.sleep(4)
            else:
                raise e

