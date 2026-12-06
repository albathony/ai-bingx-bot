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

# [Leverage, Min_SL_Pct, Base_Max_SL_Pct]
CFG = {
    "BTC/USDT:USDT":      [5, 0.005, 0.015],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.025]
}

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def aman_api(fn, *args, **kwargs):
    for i in range(3):
        try:
            time.sleep(0.45)
            return fn(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "109420" in err or "not exist" in err:
                raise e
            if i == 2:
                raise e
            time.sleep(2.5 * (i + 1))

def baca_memori_log(n=5):
    if not os.path.exists("laporan_mingguan.txt"):
        return "Belum ada riwayat transaksi."
    lines = [l.strip() for l in open("laporan_mingguan.txt", encoding="utf-8").readlines() if l.strip()]
    return " || ".join(lines[-n:]) if lines else "Belum ada riwayat transaksi."

def get_df(sym, tf):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=45)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    tr = pd.concat([df['h'] - df['l'], (df['h'] - df['c'].shift()).abs(), (df['l'] - df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr_pct'] = tr.rolling(14).mean() / df['c']
    return df

def hitung_sr(df):
    s1 = round(float(df['l'].tail(40).min()), 7)
    r1 = round(float(df['h'].tail(40).max()), 7)
    return s1, r1

def sapu_bersih_order(sym):
    try:
        aman_api(ex.cancel_all_orders, sym)
    except Exception:
        pass
    try:
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            aman_api(ex.cancel_order, o['id'], sym, params={'stop': True})
    except Exception:
        pass

def cek_riwayat_tertutup(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=3)
        sudah = open("laporan_mingguan.txt", encoding="utf-8").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            if pnl != 0 and tid not in sudah:
                status = "PROFIT SERVER" if pnl > 0 else "SL HIT SERVER"
                log(f"{status} [{sym}] ID:{tid} | PnL Bersih: {pnl:+.4f} USDT")
                sudah += tid
    except Exception:
        pass

def ambil_berita_terbaru():
    hasil = []
    urls = ["https://cointelegraph.com/rss", "https://www.coindesk.com/arc/outboundfeeds/rss/"]
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:3] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            pass
    return " | ".join(hasil[:5]) if hasil else "Tidak ada berita baru diambil"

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
            time.sleep(2)
    return {"act": "WAIT", "skor": 0, "sl": 0, "r": "Server AI padat"}

def get_active_sl(sym):
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
    except Exception:
        pass
    return 0.0

def set_sl(sym, side, qty, pr):
    sapu_bersih_order(sym)
    sp = float(ex.price_to_precision(sym, pr))
    try:
        aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
        return sp
    except Exception as e:
        if "109420" in str(e) or "not exist" in str(e):
            print(f"[INFO] Posisi {sym} sudah tertutup otomatis sebelum SL baru terpasang.")
            return 0.0
        raise e

def run():
    pos_list = [p for p in aman_api(ex.fetch_positions, list(CFG.keys())) if float(p.get('contracts', 0)) > 0]
    memori = baca_memori_log(5)

    # 1. KELOLA POSISI AKTIF (TRAILING BOT MURNI + DETEKSI PUNCAK CANDLE)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, base_max_sl = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15, r1_15 = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)

        live = float(df5.iloc[-1]['c'])
        peak_price = float(df5.tail(2)['h'].max()) if side == 'long' else float(df5.tail(2)['l'].min())
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        peak_pnl_pct = ((peak_price - entry) / entry if side == 'long' else (entry - peak_price) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        atr_15m = float(df15.iloc[-1]['atr_pct'])
        dyn_max_sl = min(0.030, max(base_max_sl, atr_15m * 1.8))

        if cur_sl == 0:
            sl_wajib = entry * (1 - dyn_max_sl) if side == 'long' else entry * (1 + dyn_max_sl)
            cur_sl = set_sl(sym, side, qty, sl_wajib)
            if cur_sl == 0:
                return
            print(f"[INIT-SL] SL dipasang ke titik pembatalan struktur: {cur_sl}")

        if 0.25 <= max(pnl_pct, peak_pnl_pct) < 0.55 and pnl_pct >= 0.18:
            be_sl = entry * 1.0015 if side == 'long' else entry * 0.9985
            if (side == 'long' and be_sl > cur_sl) or (side == 'short' and (cur_sl == 0 or be_sl < cur_sl)):
                new_sl = set_sl(sym, side, qty, be_sl)
                if new_sl > 0:
                    cur_sl = new_sl
                    print(f"[BREAK-EVEN] {sym} ROI {roi_pct:+.2f}% -> SL diamankan ke {cur_sl}")
        elif pnl_pct >= 0.55:
            target_sl = max(entry * 1.0030, live * (1 - 0.0035)) if side == 'long' else min(entry * 0.9970, live * (1 + 0.0035))
            if (side == 'long' and target_sl > cur_sl) or (side == 'short' and (cur_sl == 0 or target_sl < cur_sl)):
                new_sl = set_sl(sym, side, qty, target_sl)
                if new_sl > 0:
                    cur_sl = new_sl
                    print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL dikawal ke {cur_sl}")

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). "
            f"MEMORI 5 LOG TERAKHIR: {memori}\n"
            f"PETA UTAMA 2h: {df2h.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (S1:{s1_1h}, R1:{r1_1h}): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')}\n"
            f"EKSEKUSI 15m (S1:{s1_15}, R1:{r1_15}): {df15.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}\n"
            f"POSISI AKTIF: {side.upper()} | Entry:{entry} | Live:{live} | Puncak 10m:{peak_price} ({peak_pnl_pct:+.2f}%) | PnL:{pnl_pct:+.2f}% (ROI:{roi_pct:+.2f}%) | SL Aktif:{cur_sl}.\n"
            f"TUGAS: Analisis struktur terlebih dahulu! "
            f"- 'CLOSE': HANYA jika profit bersih > +0.50% harga DAN harga menabrak Resistance/Support kuat disertai sumbu penolakan, ATAU struktur tren utama 1h/2h benar-benar batal. "
            f"- 'TRAIL': Geser SL mengunci profit mengikuti struktur swing terbaru. "
            f"- 'HOLD': Tahan posisi selama tren utama masih sehat dan SL mengamankan. "
            f"Balas JSON dengan kunci: analisis_struktur, act (HOLD/TRAIL/CLOSE), sl (angka_sl_baru_atau_0), r (alasan_singkat)"
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            cek_ulang = [x for x in aman_api(ex.fetch_positions, [sym]) if float(x.get('contracts', 0)) > 0]
            if not cek_ulang:
                print(f"[INFO] Posisi {sym} sudah tertutup server sebelum AI CLOSE.")
                return
            sapu_bersih_order(sym)
            try:
                aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
                log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
            except Exception as e:
                if "109420" not in str(e):
                    raise e
        elif n_sl > 0:
            if (side == 'long' and live * (1 - dyn_max_sl) <= n_sl <= live * (1 - min_sl * 0.5) and n_sl > cur_sl) or \
               (side == 'short' and live * (1 + min_sl * 0.5) <= n_sl <= live * (1 + dyn_max_sl) and (cur_sl == 0 or n_sl < cur_sl)):
                set_sl(sym, side, qty, n_sl)
        return

    # 2. ADU SKOR PELUANG (DUEL BTC VS 1000PEPE) & PERTAHANKAN LIMIT AKTIF 15 MENIT
    kandidat = []
    for sym, (lev, min_sl, base_max_sl) in CFG.items():
        cek_riwayat_tertutup(sym)

        ada_limit_aktif = False
        try:
            open_ords = aman_api(ex.fetch_open_orders, sym)
            for o in open_ords:
                if str(o.get('type', '')).lower() == 'limit':
                    umur_detik = (time.time() * 1000 - int(o.get('timestamp') or 0)) / 1000
                    if umur_detik < 900:
                        print(f"[WAIT-LIMIT] {sym} antrean Limit @ {o.get('price')} masih aktif ({int(umur_detik)}d / 900d).")
                        ada_limit_aktif = True
                    else:
                        sapu_bersih_order(sym)
        except Exception:
            pass

        if ada_limit_aktif:
            continue

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15, r1_15 = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)
        live = float(df5.iloc[-1]['c'])
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        dyn_max_sl = min(0.030, max(base_max_sl, atr_15m * 1.8))

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Fee BingX: 0.10% (Market) / 0.04% (Limit). "
            f"MEMORI 5 LOG TERAKHIR: {memori}\n"
            f"1. PETA UTAMA 2h: {df2h.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (S1:{s1_1h}, R1:{r1_1h}): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')}\n"
            f"2. KONFIRMASI 15m (S1:{s1_15}, R1:{r1_15}): {df15.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}\n"
            f"Harga Live: {live} | Volatilitas ATR 15m: {atr_15m*100:.2f}%.\n"
            f"ATURAN LOGIKA WAJIB:\n"
            f"- Analisis peta besar 2h & 1h dulu sebelum 15m/5m. Jangan sekadar mengekor 1 warna candle!\n"
            f"- Hukum Major Breakout: Jika 1h/2h baru menjebol batas atas, penurunan tipis setelahnya adalah profit taking (cari LONG di support, JANGAN SHORT!).\n"
            f"- Evaluasi anatomi 5 candle beruntun: Bedakan badan candle tebal + volume naik (lanjut tren) vs badan mengecil + sumbu panjang di Resistance/Support (balik arah).\n"
            f"- Pilih mode: 'TREND_HUNTER' (tren 1h/2h kuat) atau 'SNIPER_SCALPER' (ayunan 15m lebar di atas fee).\n"
            f"- Pilih tipe order: 'MARKET' jika breakout/pantulan baru pecah di area kunci, atau 'LIMIT' (isi entry_price diskon koreksi) jika harga sudah lari.\n"
            f"- Beri nilai 'skor' (1-100) seberapa matang, bersih, dan menguntungkan peluang {sym} ini dibanding aset lain. Jika kurang meyakinkan, isi skor < 70 atau act='WAIT'.\n"
            f"Balas JSON dengan kunci: analisis_struktur, mode (TREND_HUNTER/SNIPER_SCALPER), act (LONG/SHORT/WAIT), skor (1-100), order_type (MARKET/LIMIT), entry_price (angka), sl (angka), r (alasan_singkat)"
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        skor = int(dec.get("skor", 0))
        mode = dec.get("mode", "TREND_HUNTER").upper()
        otype = dec.get("order_type", "MARKET").upper()
        e_ai = float(dec.get("entry_price", live))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} [{mode}] -> {act} ({otype}) | Skor:{skor} | {rsn}")

        if act in ["LONG", "SHORT"] and sl_ai > 0 and skor >= 70:
            kandidat.append({
                "sym": sym, "lev": lev, "min_sl": min_sl, "dyn_max_sl": dyn_max_sl,
                "live": live, "act": act, "skor": skor, "mode": mode, "otype": otype,
                "e_ai": e_ai, "sl_ai": sl_ai, "rsn": rsn
            })

    if kandidat:
        best = max(kandidat, key=lambda x: x["skor"])
        sym, lev, min_sl, dyn_max_sl = best["sym"], best["lev"], best["min_sl"], best["dyn_max_sl"]
        live, act, otype, e_ai, sl_ai, rsn, mode, skor = best["live"], best["act"], best["otype"], best["e_ai"], best["sl_ai"], best["rsn"], best["mode"], best["skor"]

        sapu_bersih_order(sym)
        bal = aman_api(ex.fetch_balance)['USDT']
        free = float(bal['free'])
        notional = free * 0.35 * lev

        if notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            if act == "LONG":
                e_final = min(live * 0.9992, max(live * 0.985, e_ai)) if otype == "LIMIT" else live
                sl_final = max(e_final * (1 - dyn_max_sl), min(e_final * (1 - min_sl), sl_ai))
            else:
                e_final = max(live * 1.0008, min(live * 1.015, e_ai)) if otype == "LIMIT" else live
                sl_final = min(e_final * (1 + dyn_max_sl), max(e_final * (1 + min_sl), sl_ai))

            e_prec = float(ex.price_to_precision(sym, e_final))
            qty = float(ex.amount_to_precision(sym, notional / e_prec))
            side_ord = 'buy' if act == 'LONG' else 'sell'

            if otype == "LIMIT":
                aman_api(ex.create_order, sym, 'limit', side_ord, qty, e_prec, {'positionSide': act})
                log(f"AI LIMIT {act} [{mode}|Skor:{skor}] {sym} Qty:{qty} @ {e_prec} (Target SL:{round(sl_final, 7)}) | {rsn}")
            else:
                aman_api(ex.create_order, sym, 'market', side_ord, qty, None, {'positionSide': act})
                sl_set = set_sl(sym, act.lower(), qty, sl_final)
                log(f"AI ENTRY {act} [{mode}|Skor:{skor}] {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")

if __name__ == "__main__":
    run()
