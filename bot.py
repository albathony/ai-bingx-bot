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
    "BTC/USDT:USDT":      5,
    "1000PEPE/USDT:USDT": 4
}

def aman_api(func, *args, **kwargs):
    for coba in range(4):
        try:
            time.sleep(0.45)
            return func(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "100410" in err or "Too Many Requests" in err or "timeout" in err.lower():
                time.sleep(2.5 * (coba + 1))
            else:
                if coba == 3:
                    raise e
                time.sleep(1.5)
    return None

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def baca_memori_log(n=5):
    if not os.path.exists("laporan_mingguan.txt"):
        return "Belum ada riwayat transaksi."
    with open("laporan_mingguan.txt", "r", encoding="utf-8") as f:
        baris = [b.strip() for b in f.readlines() if b.strip()]
    return " | ".join(baris[-n:]) if baris else "Belum ada riwayat transaksi."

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
    hist = df.iloc[:-1]
    s1 = float(hist['l'].min())
    r1 = float(hist['h'].max())
    s_recent = float(hist.tail(12)['l'].min())
    r_recent = float(hist.tail(12)['h'].max())
    return round(s1, 6), round(r1, 6), round(s_recent, 6), round(r_recent, 6)

def catat_riwayat_server(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=3) or []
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
    sumber = ["https://cointelegraph.com/rss", "https://www.coindesk.com/arc/outboundfeeds/rss/"]
    hasil = []
    for url in sumber:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text for item in root.findall('.//item')[:3] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil[:5]) if hasil else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"RADAR BERITA KRIPTO TERBARU: {berita}\n\n{prompt}"
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.6-flash"):
        try:
            res = ai.models.generate_content(
                model=model_name,
                contents=prompt_lengkap,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.15)
            )
            match = re.search(r'\{.*\}', res.text.strip(), re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception:
            time.sleep(2)
    return {"act": "WAIT", "sl": 0, "entry_price": 0, "r": "Server AI padat"}

def sapu_bersih_order(sym, hapus_limit=True):
    try:
        orders = aman_api(ex.fetch_open_orders, sym) or []
        for o in orders:
            tipe = str(o.get('type') or '').upper()
            if not hapus_limit and tipe == 'LIMIT':
                continue
            aman_api(ex.cancel_order, o['id'], sym)
    except Exception:
        pass
    try:
        stop_orders = aman_api(ex.fetch_open_orders, sym, params={'stop': True}) or []
        for so in stop_orders:
            aman_api(ex.cancel_order, so['id'], sym, params={'stop': True})
    except Exception:
        pass
    try:
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass

def get_active_sl(sym):
    try:
        for o in (aman_api(ex.fetch_open_orders, sym, params={'stop': True}) or []):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
        for o in (aman_api(ex.fetch_open_orders, sym) or []):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
    except Exception:
        pass
    return 0.0

def set_single_trailing_sl(sym, side, qty, pr):
    sapu_bersih_order(sym, hapus_limit=True)
    sp = float(ex.price_to_precision(sym, pr))
    aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
    return sp

def run():
    raw_pos = aman_api(ex.fetch_positions, list(CFG.keys())) or []
    pos_list = [p for p in raw_pos if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free, total = float(bal['free']), float(bal['total'])
    memori = baca_memori_log(5)

    # 1. KELOLA POSISI AKTIF (KREASI BEBAS AI + TRAILING BOT TUNGGAL + DETEKSI PUNCAK CANDLE)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev = CFG[sym]
        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")
        live = float(df5.iloc[-1]['c'])
        high_5m = float(df5.iloc[-2:]['h'].max())
        low_5m = float(df5.iloc[-2:]['l'].min())

        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        peak_pnl_pct = ((high_5m - entry) / entry if side == 'long' else (entry - low_5m) / entry) * 100
        roi_pct = pnl_pct * lev
        peak_roi_pct = peak_pnl_pct * lev

        s1_15, r1_15, sr_15, rr_15 = hitung_sr(df15)
        s1_1h, r1_1h, sr_1h, rr_1h = hitung_sr(df1h)
        cur_sl = get_active_sl(sym)

        # Pengaman darurat jika SL terhapus
        if cur_sl == 0:
            atr_15m = float(df15.iloc[-1]['atr_pct'])
            jarak_sl = min(0.025, max(0.010, atr_15m * 2.0))
            sl_darurat = entry * (1 - jarak_sl) if side == 'long' else entry * (1 + jarak_sl)
            cur_sl = set_single_trailing_sl(sym, side, qty, sl_darurat)

        # Trailing Bot Dinamis: Mengunci profit tanpa batas atas saat tren jalan
        if pnl_pct >= 0.25:
            if side == 'long':
                target_trail = max(entry * 1.0015, live * (1 - 0.0035)) if pnl_pct >= 0.50 else entry * 1.0014
                if target_trail > cur_sl:
                    cur_sl = set_single_trailing_sl(sym, side, qty, target_trail)
                    print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL naik ke {cur_sl}")
            else:
                target_trail = min(entry * 0.9985, live * (1 + 0.0035)) if pnl_pct >= 0.50 else entry * 0.9986
                if cur_sl == 0 or target_trail < cur_sl:
                    cur_sl = set_single_trailing_sl(sym, side, qty, target_trail)
                    print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL turun ke {cur_sl}")

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Kamu punya kebebasan penuh berkreasi mengelola posisi ini, TAPI WAJIB BERPIKIR MENDALAM (bukan ikut-ikutan 1 candle). "
            f"BIAYA BINGX: Total fee pulang-pergi 0.10% harga (0.50% ROI 5x). "
            f"MEMORI 5 LOG TERAKHIR: {memori}. "
            f"STATUS POSISI: {side.upper()} | Entry: {entry} | Live: {live} | PnL Sekarang: {pnl_pct:+.2f}% (ROI {roi_pct:+.2f}%) | Puncak PnL 10m Terakhir: {peak_pnl_pct:+.2f}% (Peak ROI {peak_roi_pct:+.2f}%) | SL Aktif: {cur_sl}. "
            f"PETA STRUKTUR UTAMA (BACA DARI BESAR KE KECIL): "
            f"1) 2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"2) 1h (4 candle) [S1:{s1_1h}, R1:{r1_1h}, S_dekat:{sr_1h}, R_dekat:{rr_1h}]: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"3) 15m (5 candle) [S1:{s1_15}, R1:{r1_15}, S_dekat:{sr_15}, R_dekat:{rr_15}]: {df15.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"4) 5m (5 candle): {df5.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"INSTRUKSI PENALARAN: "
            f"- Jangan panik cut loss hanya karena goyangan 1 candle kecil jika struktur 1h/2h & batas SL masih valid. "
            f"- Jika Peak ROI sempat tinggi (>+1.2%) lalu memantul turun atau harga menabrak R1/S1 dengan sumbu penolakan, segera amankan profit via 'CLOSE' atau geser 'sl' ketat. "
            f"- Jika tren 1h/2h masih meledak kuat, biarkan 'HOLD' atau geser 'sl' mengikuti struktur swing terbaru agar profit terus berlari. "
            f'Balas JSON wajib urut: {{"analisis_struktur":"...", "evaluasi_risiko":"...", "act":"HOLD"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"kesimpulan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            sapu_bersih_order(sym, hapus_limit=True)
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif n_sl > 0:
            if (side == 'long' and n_sl < live and n_sl > cur_sl) or (side == 'short' and n_sl > live and (cur_sl == 0 or n_sl < cur_sl)):
                set_single_trailing_sl(sym, side, qty, n_sl)
        return

    # 2. POSISI KOSONG: AI BEBAS BERKREASI MENCARI PELUANG DENGAN PENALARAN MENDALAM
    for sym, lev in CFG.items():
        catat_riwayat_server(sym)

        # Cek apakah ada order LIMIT aktif yang sedang menunggu jemputan harga
        open_limits = [o for o in (aman_api(ex.fetch_open_orders, sym) or []) if str(o.get('type') or '').upper() == 'LIMIT']
        if open_limits:
            ord_lim = open_limits[0]
            umur_menit = (time.time() * 1000 - int(ord_lim.get('timestamp') or time.time() * 1000)) / 60000
            if umur_menit < 15:
                print(f"[LIMIT-AKTIF] {sym} menunggu jemputan @ {ord_lim.get('price')} ({umur_menit:.1f} mnt)")
                continue
            else:
                sapu_bersih_order(sym, hapus_limit=True)

        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")
        live = float(df5.iloc[-1]['c'])
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        s1_15, r1_15, sr_15, rr_15 = hitung_sr(df15)
        s1_1h, r1_1h, sr_1h, rr_1h = hitung_sr(df1h)

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Kamu diberi KEBEBASAN PENUH berkreasi memakai semua metode analisis (Breakout, Pullback, Reversal S/R, Trend Following, atau Scalping), "
            f"TAPI DILARANG ASAL-ASALAN mengikuti warna 1 candle terakhir (no candle chasing / no flip-flop)! "
            f"BIAYA BINGX: Total fee 0.10% harga (Market) atau 0.04% (Limit). Wajib pastikan potensi profit bersih minimal 1.8x lebih besar dari risiko SL. "
            f"MEMORI 5 LOG TERAKHIR (PELAJARI KESALAHAN SEBELUMNYA): {memori}. "
            f"HARGA LIVE: {live} | Volatilitas ATR 15m: {atr_15m*100:.2f}%. "
            f"PETA STRUKTUR UTAMA (BACA DARI BESAR KE KECIL): "
            f"1) 2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"2) 1h (4 candle) [S1:{s1_1h}, R1:{r1_1h}, S_dekat:{sr_1h}, R_dekat:{rr_1h}]: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"3) 15m (5 candle) [S1:{s1_15}, R1:{r1_15}, S_dekat:{sr_15}, R_dekat:{rr_15}]: {df15.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"4) 5m (5 candle): {df5.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"ATURAN KECERDASAN & LOGIKA PASAR: "
            f"- HUKUM BREAKOUT: Jika 1h/2h baru menjebol batas atas (Major Breakout), koreksi turun setelahnya adalah profit taking (cari pantulan LONG di support, JANGAN SHORT melawan arus besar). Berlaku sebaliknya untuk Major Breakdown. "
            f"- ANATOMI 5 CANDLE BERUNTUN: Jika 5 candle terakhir searah, bedakan apakah badannya masih tebal & volume kuat (lanjut tren) atau badannya mengecil/bersumbu panjang di S1/R1 (kelelahan/balik arah). "
            f"- KONTROL AGRESIVITAS: Gunakan 'MARKET' jika momentum breakout baru lahir atau konfirmasi pantulan S/R sudah selesai. Gunakan 'LIMIT' dengan 'entry_price' di area retest/koreksi jika candle terakhir sudah lari terlalu panjang. Pilih 'WAIT' jika harga terjebak di tengah kotak konsolidasi (choppy) atau R:R tidak layak. "
            f'Balas JSON wajib urut: {{"analisis_struktur":"...", "psikologi_candle":"...", "act":"LONG"/"SHORT"/"WAIT", "order_type":"MARKET"/"LIMIT", "entry_price": angka_harga, "sl": angka_sl, "r":"kesimpulan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        otype = dec.get("order_type", "MARKET").upper()
        e_price = float(dec.get("entry_price", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} -> {act} ({otype}) | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            harga_acuan = e_price if (otype == "LIMIT" and e_price > 0) else live
            # Validasi arah SL agar tidak terbalik
            if act == "LONG" and sl_ai >= harga_acuan:
                sl_ai = harga_acuan * (1 - max(0.010, atr_15m * 1.8))
            elif act == "SHORT" and sl_ai <= harga_acuan:
                sl_ai = harga_acuan * (1 + max(0.010, atr_15m * 1.8))

            sapu_bersih_order(sym, hapus_limit=True)
            aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
            aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})

            qty = float(ex.amount_to_precision(sym, notional / harga_acuan))
            side_order = 'buy' if act == 'LONG' else 'sell'

            if otype == "LIMIT" and e_price > 0:
                if (act == "LONG" and e_price < live) or (act == "SHORT" and e_price > live):
                    lp = float(ex.price_to_precision(sym, e_price))
                    aman_api(ex.create_order, sym, 'limit', side_order, qty, lp, {'positionSide': act})
                    sl_set = set_single_trailing_sl(sym, act.lower(), qty, sl_ai)
                    log(f"AI LIMIT {act} {sym} Qty:{qty} @ {lp} | SL:{sl_set} | {rsn}")
                    return

            aman_api(ex.create_order, sym, 'market', side_order, qty, None, {'positionSide': act})
            sl_set = set_single_trailing_sl(sym, act.lower(), qty, sl_ai)
            log(f"AI MARKET {act} {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
