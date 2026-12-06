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

CFG = {
    "BTC/USDT:USDT":      [5, 0.005, 0.015],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.022]
}

def aman_api(fn, *args, **kwargs):
    for jeda in (0.4, 2.0, 5.0):
        try:
            time.sleep(jeda)
            return fn(*args, **kwargs)
        except Exception as e:
            if "100410" in str(e) or "busy" in str(e).lower() or "timeout" in str(e).lower():
                continue
            raise e
    return fn(*args, **kwargs)

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def get_df(sym, tf):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=45)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    return df

def hitung_sr(df):
    sub = df.iloc[:-1].tail(40)
    return round(float(sub['l'].min()), 7), round(float(sub['h'].max()), 7)

def sapu_bersih_order(sym):
    try:
        aman_api(ex.cancel_all_orders, sym)
    except Exception:
        pass
    try:
        stop_orders = aman_api(ex.fetch_open_orders, sym, params={'stop': True})
        for o in stop_orders:
            try:
                aman_api(ex.cancel_order, o['id'], sym, params={'stop': True})
            except Exception:
                pass
    except Exception:
        pass

def get_active_sl(sym):
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
    except Exception:
        pass
    return 0.0

def set_single_sl(sym, side, qty, pr):
    sapu_bersih_order(sym)
    sp = float(ex.price_to_precision(sym, pr))
    aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
    return sp

def cek_riwayat_server(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=3)
        sudah = open("laporan_mingguan.txt", encoding="utf-8").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            if pnl != 0 and tid not in sudah:
                status = "PANEN SERVER" if pnl > 0 else "SL HIT SERVER"
                log(f"{status} [{sym}] ID:{tid} | PnL Bersih: {pnl:+.4f} USDT")
                sudah += tid
    except Exception:
        pass

def ambil_berita_terbaru():
    sumber = ["https://cointelegraph.com/rss", "https://www.coindesk.com/arc/outboundfeeds/rss/"]
    hasil = []
    for url in sumber:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:4] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil[:6]) if hasil else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO REAL-TIME: {berita}\n\n{prompt}"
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
            time.sleep(2)
    return {"act": "WAIT", "mode": "STANDBY", "entry": 0, "sl": 0, "r": "Server AI padat"}

def run():
    all_pos = aman_api(ex.fetch_positions, list(CFG.keys()))
    pos_list = [p for p in all_pos if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free = float(bal['free'])

    # 1. KELOLA POSISI AKTIF (LOGIKA KELUAR AI + TRAILING BOT TUNGGAL)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, max_sl = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s15, r15 = hitung_sr(df15)
        s1h, r1h = hitung_sr(df1h)
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        # Pengaman wajib awal jika SL belum terpasang atau terlalu jauh
        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_single_sl(sym, side, qty, sl_wajib)

        # Break-Even & Trailing Otomatis di atas biaya fee BingX (0.10%)
        if pnl_pct >= 0.25:
            if side == 'long':
                trail_sl = max(entry * 1.0015, live * (1 - 0.0035)) if pnl_pct >= 0.55 else entry * 1.0015
                if trail_sl > cur_sl:
                    cur_sl = set_single_sl(sym, side, qty, trail_sl)
            else:
                trail_sl = min(entry * 0.9985, live * (1 + 0.0035)) if pnl_pct >= 0.55 else entry * 0.9985
                if cur_sl == 0 or trail_sl < cur_sl:
                    cur_sl = set_single_sl(sym, side, qty, trail_sl)

        prompt = (
            f"Kamu Institutional Price Action Trader untuk {sym} ({lev}x). "
            f"FEE BINGX: 0.10% pulang-pergi (Market) atau 0.04% (Limit). "
            f"Posisi Aktif: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL Aktif: {cur_sl}. "
            f"PETA STRUKTUR: Support 15m={s15}, Resistance 15m={r15} | Support 1h={s1h}, Resistance 1h={r1h}. "
            f"5m (8 candle): {df5.tail(8)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')} | "
            f"15m (6 candle): {df15.tail(6)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(7).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')}. "
            f"TUGAS LOGIKA KELUAR & PENGAMANAN PROFIT: "
            f"1. Evaluasi apakah tren besar (1h/2h) masih kuat untuk menahan profit besar (TREND_HUNTER), atau harga sudah menyentuh atap Resistance/lantai Support dan muncul sumbu penolakan (rejection) sehingga harus segera panen di puncak/dasar. "
            f"2. Pilih 'CLOSE' jika: (a) Untung bersih di atas fee DAN muncul sinyal pembalikan/penolakan kuat di area Resistance/Support, ATAU (b) Struktur tren patah total / berita buruk ekstrem sebelum menyentuh SL. "
            f"3. Pilih 'TRAIL_SL' jika tren masih lanjut dan kamu ingin menggeser SL ke titik struktural baru (misal di bawah swing low 5m/15m terbaru) untuk mengunci profit lebih ketat. "
            f"4. Pilih 'HOLD' jika struktur sehat dan SL aktif sudah optimal. "
            f'Balas JSON: {{"act":"HOLD"/"TRAIL_SL"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan logis singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            sapu_bersih_order(sym)
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif act == "TRAIL_SL" and n_sl > 0:
            if (side == 'long' and n_sl > cur_sl and n_sl < live) or (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live):
                sl_set = set_single_sl(sym, side, qty, n_sl)
                log(f"AI TRAIL SL {side.upper()} {sym} -> {sl_set} | {rsn}")
        return

    # 2. POSISI KOSONG: AUDIT SERVER, BERSIHKAN ORDER LAMA & CARI ENTRY SABAR BERBASIS LOGIKA
    for sym, (lev, min_sl, max_sl) in CFG.items():
        cek_riwayat_server(sym)
        sapu_bersih_order(sym)

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s15, r15 = hitung_sr(df15)
        s1h, r1h = hitung_sr(df1h)
        live = float(df5.iloc[-1]['c'])

        prompt = (
            f"Kamu Institutional Price Action Trader untuk {sym} ({lev}x). "
            f"ATURAN FEE BINGX: 0.10% pulang-pergi (Market) atau 0.04% (Limit). Jangan masuk jika ruang ke Resistance/Support terlalu sempit untuk menutup fee! "
            f"Harga Live: {live}. "
            f"PETA STRUKTUR: Support 15m={s15}, Resistance 15m={r15} | Support 1h={s1h}, Resistance 1h={r1h}. "
            f"5m (8 candle): {df5.tail(8)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')} | "
            f"15m (6 candle): {df15.tail(6)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(7).to_dict('records')} | "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(7).to_dict('records')}. "
            f"PRINSIP LOGIKA SABAR (ANTI-FOMO & MULTI-MODE): "
            f"1. JANGAN PANIK MENGEJAR PUCUK: Jika candle 5m/15m baru saja terbang tinggi menjauhi support/badan candle sebelumnya, JANGAN masuk di harga pucuk! Gunakan akal sehat: tentukan harga jemputan koreksi (entry_price) yang realistis di area retest/pullback berdasarkan struktur candle (Limit Order), ATAU pilih WAIT jika Risk:Reward buruk. "
            f"2. MODE OTOMATIS: Pilih 'TREND_HUNTER' jika arah 1h & 2h kuat searah (incar tren panjang), atau 'SNIPER_SCALPER' jika 1h/2h datar namun ayunan 5m/15m cukup lebar di atas fee. "
            f"3. Tentukan 'entry_price' ideal (isi sama dengan harga live jika momentum baru mulai dari area support/resistance, atau isi harga diskon pullback di bawah/atas live untuk Limit Order) dan 'sl' (titik batal struktur tepat di balik Support/Resistance terdekat, dalam batas wajar {min_sl*100:.2f}% - {max_sl*100:.2f}%). "
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "mode":"TREND_HUNTER"/"SNIPER_SCALPER"/"STANDBY", "entry": angka_entry_ideal, "sl": angka_sl, "r":"alasan logis singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "STANDBY").upper()
        entry_ai = float(dec.get("entry", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} [{mode}] @ {live} -> {act} (Entry:{entry_ai}, SL:{sl_ai}) | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            if act == "LONG":
                use_limit = (0 < entry_ai < live * 0.9992)
                harga_masuk = float(ex.price_to_precision(sym, entry_ai)) if use_limit else live
                sl_final = max(harga_masuk * (1 - max_sl), min(harga_masuk * (1 - min_sl), sl_ai))
                qty = float(ex.amount_to_precision(sym, notional / harga_masuk))
                if use_limit:
                    aman_api(ex.create_order, sym, 'limit', 'buy', qty, harga_masuk, {'positionSide': 'LONG'})
                    sl_set = set_single_sl(sym, 'long', qty, sl_final)
                    log(f"AI LIMIT LONG [{mode}] {sym} Qty:{qty} @ {harga_masuk} (Live:{live}) | SL:{sl_set} | {rsn}")
                else:
                    aman_api(ex.create_order, sym, 'market', 'buy', qty, None, {'positionSide': 'LONG'})
                    sl_set = set_single_sl(sym, 'long', qty, sl_final)
                    log(f"AI MARKET LONG [{mode}] {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            else:
                use_limit = (entry_ai > live * 1.0008)
                harga_masuk = float(ex.price_to_precision(sym, entry_ai)) if use_limit else live
                sl_final = min(harga_masuk * (1 + max_sl), max(harga_masuk * (1 + min_sl), sl_ai))
                qty = float(ex.amount_to_precision(sym, notional / harga_masuk))
                if use_limit:
                    aman_api(ex.create_order, sym, 'limit', 'sell', qty, harga_masuk, {'positionSide': 'SHORT'})
                    sl_set = set_single_sl(sym, 'short', qty, sl_final)
                    log(f"AI LIMIT SHORT [{mode}] {sym} Qty:{qty} @ {harga_masuk} (Live:{live}) | SL:{sl_set} | {rsn}")
                else:
                    aman_api(ex.create_order, sym, 'market', 'sell', qty, None, {'positionSide': 'SHORT'})
                    sl_set = set_single_sl(sym, 'short', qty, sl_final)
                    log(f"AI MARKET SHORT [{mode}] {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
