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

# [Leverage, Min_SL_Pct, Max_SL_Pct]
CFG = {
    "BTC/USDT:USDT":      [5, 0.008, 0.025],
    "1000PEPE/USDT:USDT": [4, 0.012, 0.035]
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

def get_df(sym, tf):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=50)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    df['ema20'] = df['c'].ewm(span=20, adjust=False).mean()
    df['ema50'] = df['c'].ewm(span=50, adjust=False).mean()
    for p in (12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    return df

def cari_swing(df):
    swing_low = round(float(df['l'].tail(12).min()), 7)
    swing_high = round(float(df['h'].tail(12).max()), 7)
    return swing_low, swing_high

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
                status = "PROFIT TREN SELESAI" if pnl > 0 else "TREN PATAH (SL)"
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
    return " | ".join(hasil[:5]) if hasil else "Tidak ada berita baru"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO TERKINI: {berita}\n\n{prompt}"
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
            print(f"[INFO] Posisi {sym} sudah tertutup otomatis.")
            return 0.0
        raise e

def run():
    pos_list = [p for p in aman_api(ex.fetch_positions, list(CFG.keys())) if float(p.get('contracts', 0)) > 0]

    # 1. TAHAN POSISI & KAWAL GELOMBANG TREN SAMPAI PATAH (LALU SIAP BALIK ARAH)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        for k in CFG.keys():
            if k != sym:
                sapu_bersih_order(k)

        lev, min_sl, max_sl = CFG[sym]
        df15, df1h, df2h = get_df(sym, "15m"), get_df(sym, "1h"), get_df(sym, "2h")
        sw_low_15, sw_high_15 = cari_swing(df15)
        sw_low_1h, sw_high_1h = cari_swing(df1h)

        live = float(df15.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        if cur_sl == 0:
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_sl(sym, side, qty, sl_wajib)
            if cur_sl == 0:
                return
            print(f"[INIT-SL] Batas patah tren awal dipasang: {cur_sl}")

        if pnl_pct >= 0.80:
            if side == 'long':
                new_swing_sl = max(entry * 1.0020, sw_low_1h * 0.998)
                if new_swing_sl > cur_sl and new_swing_sl < live * 0.995:
                    res_sl = set_sl(sym, side, qty, new_swing_sl)
                    if res_sl > 0:
                        cur_sl = res_sl
                        print(f"[SWING-TRAIL] {sym} ROI {roi_pct:+.2f}% -> SL dikawal di bawah lembah 1h: {cur_sl}")
            else:
                new_swing_sl = min(entry * 0.9980, sw_high_1h * 1.002)
                if (cur_sl == 0 or new_swing_sl < cur_sl) and new_swing_sl > live * 1.005:
                    res_sl = set_sl(sym, side, qty, new_swing_sl)
                    if res_sl > 0:
                        cur_sl = res_sl
                        print(f"[SWING-TRAIL] {sym} ROI {roi_pct:+.2f}% -> SL dikawal di atas puncak 1h: {cur_sl}")

        prompt = (
            f"Kamu Trend Reversal & Continuation Trader untuk {sym} ({lev}x). ATURAN MUTLAK: TAHAN TREN SAMPAI PATAH!\n"
            f"TREN BESAR 2h: {df2h.tail(5)[['o','h','l','c','ema20','ema50','r12']].round(6).to_dict('records')}\n"
            f"TREN UTAMA 1h (Lembah:{sw_low_1h}, Puncak:{sw_high_1h}): {df1h.tail(5)[['o','h','l','c','ema20','ema50','r12']].round(6).to_dict('records')}\n"
            f"STRUKTUR 15m (Lembah:{sw_low_15}, Puncak:{sw_high_15}): {df15.tail(5)[['o','h','l','c','ema20','r12']].round(6).to_dict('records')}\n"
            f"POSISI AKTIF: {side.upper()} | Entry:{entry} | Live:{live} | PnL:{pnl_pct:+.2f}% (ROI:{roi_pct:+.2f}%) | SL Aktif:{cur_sl}.\n"
            f"INSTRUKSI:\n"
            f"- JANGAN menutup posisi karena koreksi 1-2 candle! Biarkan gelombang bekerja sampai struktur patah.\n"
            f"- 'HOLD': Wajib dipilih selama struktur Higher Low (Long) atau Lower High (Short) di 1h/2h belum patah.\n"
            f"- 'REVERSE': Jika struktur tren lama benar-benar PATAH (candle 15m/1h menembus dan menutup di luar lembah/puncak kunci dan memotong EMA20 berlawanan arah), tutup posisi lama dan LANGSUNG BALIK ARAH!\n"
            f"Balas JSON: act (HOLD/REVERSE), sl_baru (angka_sl_jika_reverse_atau_0), r (alasan_singkat)"
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl_baru", 0)), dec.get("r", "-")
        print(f"[TREND-GUARD] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "REVERSE":
            cek_ulang = [x for x in aman_api(ex.fetch_positions, [sym]) if float(x.get('contracts', 0)) > 0]
            if not cek_ulang:
                return
            sapu_bersih_order(sym)
            try:
                aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
                log(f"TREN PATAH TUTUP {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")

                new_side = 'SHORT' if side == 'long' else 'LONG'
                bal = aman_api(ex.fetch_balance)['USDT']
                free = float(bal['free'])
                notional = free * 0.35 * lev
                if notional >= 11:
                    new_qty = float(ex.amount_to_precision(sym, notional / live))
                    if new_side == "LONG":
                        sl_final = max(live * (1 - max_sl), min(live * (1 - min_sl), n_sl if n_sl > 0 else sw_low_1h * 0.998))
                    else:
                        sl_final = min(live * (1 + max_sl), max(live * (1 + min_sl), n_sl if n_sl > 0 else sw_high_1h * 1.002))
                    aman_api(ex.create_order, sym, 'market', 'buy' if new_side == 'LONG' else 'sell', new_qty, None, {'positionSide': new_side})
                    sl_set = set_sl(sym, new_side.lower(), new_qty, sl_final)
                    log(f"BALIK ARAH {new_side} {sym} Qty:{new_qty} @ {live} | Batas Patah SL:{sl_set} | {rsn}")
            except Exception as e:
                if "109420" not in str(e):
                    raise e
        return

    # 2. CARI PELUANG MASUK: PATAH TREN LAMA (REVERSAL) ATAU PANTULAN TREN SEHAT (CONTINUATION)
    kandidat = []
    for sym, (lev, min_sl, max_sl) in CFG.items():
        cek_riwayat_tertutup(sym)
        sapu_bersih_order(sym)

        df15, df1h, df2h = get_df(sym, "15m"), get_df(sym, "1h"), get_df(sym, "2h")
        sw_low_15, sw_high_15 = cari_swing(df15)
        sw_low_1h, sw_high_1h = cari_swing(df1h)
        live = float(df15.iloc[-1]['c'])

        prompt = (
            f"Kamu Trend Reversal & Continuation Trader untuk {sym} ({lev}x).\n"
            f"TREN BESAR 2h: {df2h.tail(5)[['o','h','l','c','ema20','ema50','r12']].round(6).to_dict('records')}\n"
            f"TREN UTAMA 1h (Lembah:{sw_low_1h}, Puncak:{sw_high_1h}): {df1h.tail(5)[['o','h','l','c','ema20','ema50','r12']].round(6).to_dict('records')}\n"
            f"KONFIRMASI 15m (Lembah:{sw_low_15}, Puncak:{sw_high_15}): {df15.tail(6)[['o','h','l','c','ema20','r12']].round(6).to_dict('records')}\n"
            f"Harga Live: {live}.\n"
            f"DUA SYARAT MASUK (Pilih salah satu yang paling kuat):\n"
            f"1. PATAH TREN LAMA (BREAK OF STRUCTURE / REVERSAL): Jika tren turun sebelumnya baru patah (harga menjebol puncak pantulan terakhir & menutup di atas EMA20 15m/1h) -> masuk 'LONG'. Jika tren naik baru patah (menjebol lembah terakhir & menutup di bawah EMA20 15m/1h) -> masuk 'SHORT'.\n"
            f"2. LANJUT TREN SEHAT (PULLBACK): Jika gelombang 1h & 2h sedang tren naik/turun bersih (belum terlalu jenuh) dan harga baru memantul dari EMA20 -> ikut searah tren.\n"
            f"- 'WAIT': Jika harga masih terjebak sideways atau berada di ujung ekstrem yang sudah terlalu jauh dari EMA20.\n"
            f"- Letakkan 'sl' tepat di luar titik patah struktur (di bawah Lembah untuk Long, di atas Puncak untuk Short).\n"
            f"Balas JSON: act (LONG/SHORT/WAIT), skor (1-100), sl (angka), r (alasan_singkat)"
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        skor = int(dec.get("skor", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[TREND-SCAN] {sym} @ {live} -> {act} | Skor:{skor} | {rsn}")

        if act in ["LONG", "SHORT"] and sl_ai > 0 and skor >= 75:
            kandidat.append({"sym": sym, "lev": lev, "min_sl": min_sl, "max_sl": max_sl, "live": live, "act": act, "skor": skor, "sl_ai": sl_ai, "rsn": rsn})

    if kandidat:
        best = max(kandidat, key=lambda x: x["skor"])
        sym, lev, min_sl, max_sl = best["sym"], best["lev"], best["min_sl"], best["max_sl"]
        live, act, sl_ai, rsn, skor = best["live"], best["act"], best["sl_ai"], best["rsn"], best["skor"]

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
                sl_final = max(live * (1 - max_sl), min(live * (1 - min_sl), sl_ai))
            else:
                sl_final = min(live * (1 + max_sl), max(live * (1 + min_sl), sl_ai))

            qty = float(ex.amount_to_precision(sym, notional / live))
            side_ord = 'buy' if act == 'LONG' else 'sell'
            aman_api(ex.create_order, sym, 'market', side_ord, qty, None, {'positionSide': act})
            sl_set = set_sl(sym, act.lower(), qty, sl_final)
            log(f"MASUK {act} [Skor:{skor}] {sym} Qty:{qty} @ {live} | Batas Patah SL:{sl_set} | {rsn}")

if __name__ == "__main__":
    run()
