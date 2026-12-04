import os, time, json, ccxt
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
SYMS = {"BTC/USDT:USDT": 5, "1000PEPE/USDT:USDT": 4}
def log(msg):
 txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
 print(txt)
 with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
 f.write(txt + "\n")
def get_df(sym, tf):
 df = pd.DataFrame(ex.fetch_ohlcv(sym, tf, limit=50), columns=['ts', 'o', 'h', 'l', 'c', 'v'])
 for p in (6, 12, 24):
 d = df['c'].diff()
 df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 
0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
 return df
def tanya_ai_dengan_berita(prompt):
 # Mengaktifkan Google Search Grounding agar AI membaca berita internet real-time
 res = ai.models.generate_content(
 model="gemini-2.5-flash",
 contents=prompt,
 config=types.GenerateContentConfig(
 tools=[types.Tool(google_search=types.GoogleSearch())],
 temperature=0.1
 )
 )
 teks = res.text.strip()
 if "```json" in teks:
 teks = teks.split("```json")[1].split("```")[0].strip()
 elif "```" in teks:
 teks = teks.split("```")[1].split("```")[0].strip()
 return json.loads(teks)
def set_sl(sym, side, qty, pr):
 try:
 ex.cancel_all_orders(sym)
 except Exception:
 pass
 sp = float(ex.price_to_precision(sym, pr))
 ex.create_order(
 sym, 'STOP_MARKET',
 'sell' if side == 'long' else 'buy',
 qty, None,
 {'stopPrice': sp, 'positionSide': side.upper()}
 )
 return sp
def run():
 pos_list = [p for p in ex.fetch_positions(list(SYMS.keys())) if float(p.get('contracts', 0)) > 0]
bal = ex.fetch_balance()['USDT']
 free, total = float(bal['free']), float(bal['total'])
 # 1. KENDALI PENUH AI SAAT POSISI AKTIF (Membaca Berita Real-Time + Chart Live)
 if pos_list:
 p = pos_list[0]
 sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
 lev = SYMS[sym]
 df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
 live = float(df5.iloc[-1]['c'])
 pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
 prompt = f"""
 Kamu manajer trading LIVE otonom {sym}. Cari berita kripto / makroekonomi AS terbaru hari ini di 
Google Search sebelum memutuskan!
 Posisi aktif: {side.upper()} | Entry: {entry} | Harga Live: {live} | PnL: {pnl_pct:+.2f}%.
 8 Candle 5m terakhir (live): {df5.tail(8)[['o', 'h', 'l', 'c', 'v', 'r6', 
'r12']].round(6).to_dict('records')}
 5 Candle 15m terakhir: {df15.tail(5)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12', 
'r24']].round(6).to_dict('records')}
 Putuskan tindakan LIVE sekarang:
 - "HOLD": Tren/sentimen berita masih mendukung posisi.
 - "ADD": Profit > 1.8%, volume tinggi, dan sentimen berita sangat mendukung kelanjutan tren.
 - "CLOSE": Muncul berita buruk/katalis negatif mendadak, tanda pembalikan arah, atau batas rugi 
tercapai.
 Balas HANYA JSON murni tanpa teks tambahan: {{"act":"HOLD"/"ADD"/"CLOSE", "sl": 
angka_sl_baru_atau_0, "r":"alasan teknikal & berita singkat"}}
 """
 dec = tanya_ai_dengan_berita(prompt)
 act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
 print(f"[AI-MANAGE] {sym} ({pnl_pct:+.2f}%) -> {act} | {rsn}")
 if act == "CLOSE":
 try:
 ex.cancel_all_orders(sym)
 except Exception:
 pass
 ex.create_order(sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, 
{'positionSide': side.upper()})
 log(f"AI CLOSE {side.upper()} {sym} @ {live} ({pnl_pct:+.2f}%) | {rsn}")
 elif act == "ADD" and (qty * entry) < (total * lev * 0.45) and (free * 0.25 * lev) >= 11:
 aqty = float(ex.amount_to_precision(sym, (free * 0.25 * lev) / live))
 ex.create_order(sym, 'market', 'buy' if side == 'long' else 'sell', aqty, None, 
{'positionSide': side.upper()})
 qty += aqty
 sl_set = set_sl(sym, side, qty, n_sl if n_sl > 0 else entry)
 log(f"AI ADD {side.upper()} {sym} +{aqty} @ {live} | SL:{sl_set} | {rsn}")
 elif n_sl > 0:
 set_sl(sym, side, qty, n_sl)
 return
 # 2. KENDALI PENUH AI MENCARI PELUANG ENTRY LIVE + BERITA REAL-TIME
 for sym, lev in SYMS.items():
 try:
 ex.set_leverage(lev, sym, params={"side": "LONG"})
 ex.set_leverage(lev, sym, params={"side": "SHORT"})
 except Exception:
 pass
 df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
 live = float(df5.iloc[-1]['c'])
 r6_5m = float(df5.iloc[-1]['r6'])
 # Filter hemat kuota: hanya panggil AI + Google Search saat RSI 5m menunjukkan momentum (<40 atau 
>60)
 if 40 <= r6_5m <= 60:
 print(f"[SKIP-NETRAL] {sym} @ {live} | RSI6(5m):{r6_5m:.1f}")
 continue
 prompt = f"""
 Kamu manajer trading LIVE otonom {sym}. Cari berita kripto / makroekonomi AS terbaru hari ini di 
Google Search terlebih dahulu!
 Harga Live (tengah candle): {live}.
 8 Candle 5m terakhir: {df5.tail(8)[['o', 'h', 'l', 'c', 'v', 'r6', 
'r12']].round(6).to_dict('records')}
5 Candle 15m terakhir: {df15.tail(5)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12', 
'r24']].round(6).to_dict('records')}
 Gabungkan berita terkini + teknikal! Pilih "LONG" atau "SHORT" HANYA jika katalis berita & 
teknikal searah dengan rasio Risk:Reward >= 1:2.5 (hindari whipsaw). Jika ragu, pilih "WAIT".
 Wajib tentukan Stop Loss darurat (sl) maksimal 3.5% dari harga live.
 Balas HANYA JSON murni tanpa teks tambahan: {{"act":"LONG"/"SHORT"/"WAIT", "sl": angka_sl, 
"r":"alasan teknikal & berita singkat"}}
 """
 dec = tanya_ai_dengan_berita(prompt)
 act, sl_ai, rsn = dec.get("act", "WAIT").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
 print(f"[AI-SCAN] {sym} @ {live} -> {act} | {rsn}")
 if act in ["LONG", "SHORT"] and sl_ai > 0 and (free * 0.35 * lev) >= 11:
 qty = float(ex.amount_to_precision(sym, (free * 0.35 * lev) / live))
 ex.create_order(sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': 
act})
 sl_final = set_sl(sym, act.lower(), qty, sl_ai)
 log(f"AI ENTRY {act} {sym} Qty:{qty} @ {live} | SL:{sl_final} | {rsn}")
 return
if __name__ == "__main__":
 run()
