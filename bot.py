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

def tanya_ai_dengan_berita(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO TERBARU SAAT INI: {berita}\n\n{prompt}"
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.6-flash"):
        try:
            res = ai.models.generate_content(
                model=model_name,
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
        except Exception as e:
            print(f"Model {model_name} sibuk ({e}), mencoba cadangan...")
            time.sleep(2)
    return {"act": "WAIT", "sl": 0, "r": "Semua server AI sedang padat sementara"}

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

    # 1. KENDALI PENUH AI SAAT POSISI AKTIF (Kompas 1h & 2h + Eksekusi 5m & 15m + Anti-Fee)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev = SYMS[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100

        prompt = (
            f"Kamu Whale Quant Trader otonom {sym} (Leverage {lev}x). Gunakan 1h & 2h sebagai kompas tren besar agar TIDAK panik oleh koreksi kecil 5m! "
            f"ATURAN FEE BINGX: Total fee buka+tutup 0.10% harga (setara {0.10*lev:.2f}% ROI margin). "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Kotor: {pnl_pct:+.2f}% (Bersih: {pnl_pct - 0.10:+.2f}%). "
            f"5m (6 candle): {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Putuskan: HOLD (tren besar 1h/2h masih sehat, biarkan profit lari jauh!), ADD (profit kotor > 1.8% & tren 1h/2h sangat kuat), atau CLOSE (tren besar 1h/2h patah / bahaya berita / cut loss, ATAU ambil untung besar HANYA jika PnL kotor >= +0.60% & tren mulai jenuh). "
            f'Balas JSON murni: {{"act":"HOLD"/"ADD"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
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

    # 2. KENDALI PENUH AI MENCARI TREN BESAR (Multi-Timeframe 5m, 15m, 1h, 2h)
    for sym, lev in SYMS.items():
        try:
            ex.set_leverage(lev, sym, params={"side": "LONG"})
            ex.set_leverage(lev, sym, params={"side": "SHORT"})
        except Exception:
            pass
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        r6_5m = float(df5.iloc[-1]['r6'])
        r6_1h = float(df1h.iloc[-1]['r6'])

        if (40 <= r6_5m <= 60) and (35 <= r6_1h <= 62):
            print(f"[SKIP-NETRAL] {sym} @ {live} | RSI6(5m):{r6_5m:.1f} | RSI6(1h):{r6_1h:.1f}")
            continue

        prompt = (
            f"Kamu Whale Quant Trader otonom {sym} (Leverage {lev}x). Analisa berita terbaru + Multi-Timeframe (5m, 15m, 1h, 2h)! "
            f"ATURAN FEE BINGX: Total fee 0.10% harga. Cari gelombang tren besar dari 1h & 2h, lalu pakai 5m & 15m untuk timing entry presisi! "
            f"Harga Live: {live}. "
            f"5m (6 candle): {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Pilih LONG atau SHORT HANYA jika arah 1h & 2h mendukung potensi tren besar (> +0.80% harga, Risk:Reward >= 1:3) dan bebas whipsaw. Jika ragu, pilih WAIT. "
            f"Wajib tentukan Stop Loss (sl) maksimal 3.5% dari harga live. "
            f'Balas JSON murni: {{"act":"LONG"/"SHORT"/"WAIT", "sl": angka_sl, "r":"alasan singkat"}}'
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
