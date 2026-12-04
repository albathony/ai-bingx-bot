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

def tanya_ai_dengan_berita(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO TERBARU SAAT INI: {berita}\n\n{prompt}"
    res = ai.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt_lengkap,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1
        )
    )
    teks = res.text.strip()
    match = re.search(r'\{.*\}', teks, re.DOTALL)
    if match:
        return json.loads(match.group(0))
    return {"act": "WAIT", "sl": 0, "r": "Format JSON tidak terbaca"}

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

    # 1. KENDALI PENUH AI SAAT POSISI AKTIF (Berita RSS + Chart Live + Anti-Fee)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev = SYMS[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100

        prompt = (
            f"Kamu manajer trading LIVE otonom {sym} (Leverage {lev}x). Analisa berita terbaru di atas beserta grafik! "
            f"ATURAN FEE BINGX: Total taker fee buka+tutup adalah 0.10% dari harga (setara {0.10*lev:.2f}% ROI margin). "
            f"Posisi aktif: {side.upper()} | Entry: {entry} | Harga Live: {live} | PnL Harga Kotor: {pnl_pct:+.2f}% (PnL Bersih setelah fee: {pnl_pct - 0.10:+.2f}%). "
            f"8 Candle 5m terakhir: {df5.tail(8)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12']].round(6).to_dict('records')} | "
            f"5 Candle 15m terakhir: {df15.tail(5)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12', 'r24']].round(6).to_dict('records')}. "
            f"Putuskan tindakan LIVE: HOLD (biarkan profit lari di atas +0.50% harga atau tunggu pemulihan), ADD (profit kotor > 1.8% & volume kuat), atau CLOSE (potong rugi/cut loss karena bahaya/berita buruk, ATAU ambil untung HANYA jika PnL harga kotor minimal >= +0.45% agar tidak buntung di fee). "
            f'Balas HANYA JSON murni: {{"act":"HOLD"/"ADD"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai_dengan_berita(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-MANAGE] {sym} ({pnl_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            try:
                ex.cancel_all_orders(sym)
            except Exception:
                pass
            ex.create_order(sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI CLOSE {side.upper()} {sym} @ {live} ({pnl_pct:+.2f}%) | {rsn}")
        elif act == "ADD" and (qty * entry) < (total * lev * 0.45) and (free * 0.25 * lev) >= 11:
            aqty = float(ex.amount_to_precision(sym, (free * 0.25 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if side == 'long' else 'sell', aqty, None, {'positionSide': side.upper()})
            qty += aqty
            sl_set = set_sl(sym, side, qty, n_sl if n_sl > 0 else entry)
            log(f"AI ADD {side.upper()} {sym} +{aqty} @ {live} | SL:{sl_set} | {rsn}")
        elif n_sl > 0:
            set_sl(sym, side, qty, n_sl)
        return

    # 2. KENDALI PENUH AI MENCARI PELUANG ENTRY LIVE + BERITA RSS + ANTI-FEE
    for sym, lev in SYMS.items():
        try:
            ex.set_leverage(lev, sym, params={"side": "LONG"})
            ex.set_leverage(lev, sym, params={"side": "SHORT"})
        except Exception:
            pass
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        live = float(df5.iloc[-1]['c'])
        r6_5m = float(df5.iloc[-1]['r6'])

        if 40 <= r6_5m <= 60:
            print(f"[SKIP-NETRAL] {sym} @ {live} | RSI6(5m):{r6_5m:.1f}")
            continue

        prompt = (
            f"Kamu manajer trading LIVE otonom {sym} (Leverage {lev}x). Analisa berita terbaru di atas beserta grafik! "
            f"ATURAN FEE BINGX: Total fee buka+tutup adalah 0.10% dari harga, sehingga target profit minimal harus > +0.50% agar menang jauh di atas biaya komisi. "
            f"Harga Live: {live}. "
            f"8 Candle 5m terakhir: {df5.tail(8)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12']].round(6).to_dict('records')} | "
            f"5 Candle 15m terakhir: {df15.tail(5)[['o', 'h', 'l', 'c', 'v', 'r6', 'r12', 'r24']].round(6).to_dict('records')}. "
            f"Gabungkan berita terkini + teknikal! Pilih LONG atau SHORT HANYA jika katalis berita & teknikal searah dengan potensi profit bersih minimal > +0.50% dan Risk:Reward >= 1:2.5. Jika ragu, pilih WAIT. "
            f"Wajib tentukan Stop Loss (sl) maksimal 3.5% dari harga live. "
            f'Balas HANYA JSON murni: {{"act":"LONG"/"SHORT"/"WAIT", "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai_dengan_berita(prompt)
        act, sl_ai, rsn = dec.get("act", "WAIT").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} -> {act} | {rsn}")

        if act in ["LONG", "SHORT"] and sl_ai > 0 and (free * 0.35 * lev) >= 11:
            qty = float(ex.amount_to_precision(sym, (free * 0.35 * lev) / live))
            ex.create_order(sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sl_final = set_sl(sym, act.lower(), qty, sl_ai)
            log(f"AI ENTRY {act} {sym} Qty:{qty} @ {live} | SL:{sl_final} | {rsn}")
            return

if __name__ == "__main__":
    run()
