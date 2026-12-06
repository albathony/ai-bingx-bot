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
    "BTC/USDT:USDT":      [5, 0.005, 0.020],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.030]
}

def aman_api(func, *args, **kwargs):
    for i in range(4):
        try:
            time.sleep(0.45)
            return func(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "109420" in err or "position not exist" in err.lower():
                raise e
            if i == 3:
                raise e
            time.sleep(2 * (i + 1))

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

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
    sub = df.iloc[:-1].tail(40)
    s1 = float(sub['l'].min())
    r1 = float(sub['h'].max())
    return round(s1, 6), round(r1, 6)

def cek_riwayat_server(sym):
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
    memori = baca_memori_log(5)
    prompt_lengkap = (
        f"BERITA KRIPTO TERBARU: {berita}\n"
        f"MEMORI 5 LOG TERAKHIR KAMU: {memori}\n\n"
        f"{prompt}"
    )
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
    return {"analisis_struktur": "-", "act": "WAIT", "mode": "STANDBY", "order_type": "MARKET", "entry_price": 0, "sl": 0, "r": "Server AI padat"}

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
        for p_arg in ({}, {'stop': True}):
            for o in aman_api(ex.fetch_open_orders, sym, params=p_arg):
                try:
                    aman_api(ex.cancel_order, o['id'], sym, params=p_arg)
                except Exception:
                    pass
    except Exception:
        pass

def get_active_sl(sym):
    for p_arg in ({'stop': True}, {}):
        try:
            for o in aman_api(ex.fetch_open_orders, sym, params=p_arg):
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
        if "109420" in str(e) or "position not exist" in str(e).lower():
            print(f"[INFO] Posisi {sym} sudah tertutup otomatis sebelum SL baru terpasang.")
            return 0.0
        raise e

def posisi_masih_ada(sym, side):
    try:
        plist = aman_api(ex.fetch_positions, [sym])
        for p in plist:
            if p.get('symbol') == sym and p.get('side') == side and float(p.get('contracts', 0)) > 0:
                return float(p.get('contracts', 0))
    except Exception:
        pass
    return 0.0

def run():
    for s in CFG.keys():
        cek_riwayat_server(s)

    raw_pos = aman_api(ex.fetch_positions, list(CFG.keys()))
    pos_list = [p for p in raw_pos if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free = float(bal['free'])

    # 1. KELOLA POSISI AKTIF (TRAILING BOT MURNI + DETEKSI PUNCAK CANDLE + ANTI ERROR 109420)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, max_sl_cap = CFG[sym]
        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")

        atr_15 = float(df15.iloc[-1]['atr_pct'])
        max_sl = min(max_sl_cap, max(min_sl * 1.5, atr_15 * 2.2))

        live = float(df5.iloc[-1]['c'])
        peak_high = float(df5.tail(2)['h'].max())
        peak_low = float(df5.tail(2)['l'].min())

        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        peak_pnl_pct = ((peak_high - entry) / entry if side == 'long' else (entry - peak_low) / entry) * 100
        roi_pct = pnl_pct * lev
        peak_roi_pct = peak_pnl_pct * lev

        s1_15, r1_15 = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)
        cur_sl = get_active_sl(sym)

        # Pastikan SL awal selalu terpasang dan tidak melampaui max_sl dinamis
        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_sl(sym, side, qty, sl_wajib)
            if cur_sl == 0:
                cek_riwayat_server(sym)
                return

        # Trailing Bot Bertingkat: Tahap 1 Break-Even (+0.22% harga) & Tahap 2 Trailing Mengawal Tren (+0.45% harga)
        if pnl_pct >= 0.45:
            if side == 'long':
                trail_sl = max(entry * 1.0025, live * (1 - max(0.0025, atr_15 * 0.7)))
                if trail_sl > cur_sl:
                    cur_sl = set_sl(sym, side, qty, trail_sl)
            else:
                trail_sl = min(entry * 0.9975, live * (1 + max(0.0025, atr_15 * 0.7)))
                if cur_sl == 0 or trail_sl < cur_sl:
                    cur_sl = set_sl(sym, side, qty, trail_sl)
        elif pnl_pct >= 0.22:
            if side == 'long':
                be_sl = entry * 1.0014
                if be_sl > cur_sl:
                    cur_sl = set_sl(sym, side, qty, be_sl)
            else:
                be_sl = entry * 0.9986
                if cur_sl == 0 or be_sl < cur_sl:
                    cur_sl = set_sl(sym, side, qty, be_sl)

        if cur_sl == 0:
            cek_riwayat_server(sym)
            return

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Fee BingX: 0.10% pulang-pergi. "
            f"Posisi Aktif: {side.upper()} | Entry: {entry} | Live: {live} | PnL Sekarang: {pnl_pct:+.2f}% (ROI {roi_pct:+.2f}%) | "
            f"Puncak PnL 10m Terakhir: {peak_pnl_pct:+.2f}% (Peak ROI {peak_roi_pct:+.2f}%) | Trailing SL Aktif: {cur_sl}. "
            f"PETA STRUKTUR: 1h [S1:{s1_1h}, R1:{r1_1h}] | 15m [S1:{s1_15}, R1:{r1_15}]. "
            f"2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"5m (4 candle): {df5.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Tugas Evaluasi Cerdas: "
            f"1. Jangan panik oleh 1 candle kecil; percayai Trailing SL selama struktur 1h/2h masih valid. "
            f"2. Jika Peak ROI tadi sudah tinggi (>= +1.2%) lalu memantul balik melemah, atau harga menabrak R1/S1 dengan sumbu penolakan kuat, pilih 'CLOSE' untuk panen bersih atau perketat 'sl'. "
            f"3. Jika struktur tren patah total atau berita buruk ekstrem muncul, pilih 'CLOSE'. "
            f'Balas JSON wajib urut: {{"analisis_struktur":"...", "act":"HOLD"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        # Cek ulang keberadaan posisi tepat sebelum eksekusi untuk mencegah error 109420
        qty_now = posisi_masih_ada(sym, side)
        if qty_now <= 0:
            print(f"[INFO] Posisi {sym} sudah tertutup di server saat AI menganalisis.")
            cek_riwayat_server(sym)
            return

        if act == "CLOSE":
            sapu_bersih_order(sym)
            try:
                aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty_now, None, {'positionSide': side.upper()})
                log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
            except Exception as e:
                if "109420" in str(e) or "position not exist" in str(e).lower():
                    print(f"[INFO] Posisi {sym} baru saja tertutup oleh server.")
                    cek_riwayat_server(sym)
                else:
                    raise e
        elif n_sl > 0:
            if (side == 'long' and live * (1 - max_sl) <= n_sl < live and n_sl > cur_sl) or                (side == 'short' and live < n_sl <= live * (1 + max_sl) and (cur_sl == 0 or n_sl < cur_sl)):
                set_sl(sym, side, qty_now, n_sl)
        return

    # 2. CARI PELUANG MASUK (BEBAS TANPA FILTER KAKU PYTHON, URUTAN BACAAN PETA BESAR -> KECIL)
    for sym, (lev, min_sl, max_sl_cap) in CFG.items():
        # Cek apakah ada Limit Order tertunda yang masih valid (< 12 menit)
        has_pending_limit = False
        try:
            for o in aman_api(ex.fetch_open_orders, sym):
                if o.get('type', '').lower() == 'limit':
                    umur_menit = (time.time() * 1000 - int(o.get('timestamp') or 0)) / 60000
                    if umur_menit < 12:
                        has_pending_limit = True
                        print(f"[WAIT-LIMIT] {sym} menunggu jemputan Limit @ {o.get('price')} ({umur_menit:.1f}m)")
        except Exception:
            pass
        if has_pending_limit:
            continue

        sapu_bersih_order(sym)
        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")

        live = float(df5.iloc[-1]['c'])
        atr_15 = float(df15.iloc[-1]['atr_pct'])
        max_sl = min(max_sl_cap, max(min_sl * 1.5, atr_15 * 2.2))
        s1_15, r1_15 = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Fee BingX: 0.10% pulang-pergi (0.04% jika Limit). "
            f"Harga Live: {live} | Volatilitas ATR 15m: {atr_15*100:.2f}%. "
            f"PETA STRUKTUR UTAMA: 1h [Support S1:{s1_1h}, Resistance R1:{r1_1h}] | 15m [Support S1:{s1_15}, Resistance R1:{r1_15}]. "
            f"2h (4 candle): {df2h.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h (5 candle): {df1h.tail(5)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"15m (5 candle): {df15.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"5m (5 candle): {df5.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"ATURAN LOGIKA BERPIKIR (WAJIB DIPATUHI): "
            f"1. BACA PETA BESAR (2h & 1h) DULU: Jangan asal ikut-ikutan 1 candle 5m. Jika 1h/2h baru saja Major Breakout ke atas, penurunan setelahnya adalah fase profit taking/retest support (cari LONG, JANGAN SHORT melawan arus besar). "
            f"2. ANATOMI 5 CANDLE BERUNTUN: Jika 5 candle terakhir searah, bedakan apakah badannya masih tebal & menjebol R1/S1 (lanjut tren -> masuk) atau badannya mengecil + sumbu penolakan panjang di depan R1/S1 (kelelahan -> WAIT atau tunggu konfirmasi balik arah). "
            f"3. ANTI FLIP-FLOP / CHOPPY: Periksa Memori 5 Log Terakhir. Jika baru saja kena SL di area harga yang sama atau harga terjebak di tengah kotak konsolidasi tanpa arah jelas, pilih WAIT. "
            f"4. EKSEKUSI PINTAR: Gunakan 'MARKET' saat awal breakout bersih atau pantulan terkonfirmasi; gunakan 'LIMIT' dengan 'entry_price' di area retest/koreksi jika harga baru saja melonjak jauh dari support/resistance. "
            f"5. RISK TO REWARD: Pastikan ruang profit ke R1/S1 minimal 1.8x lebih lebar dari jarak SL ({min_sl*100:.2f}% - {max_sl*100:.2f}%) dan bersih di atas fee BingX. "
            f'Balas JSON wajib urut: {{"analisis_struktur":"...", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "act":"LONG"/"SHORT"/"WAIT", "order_type":"MARKET"/"LIMIT", "entry_price": angka_entry, "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "TREND_HUNTER").upper()
        otype = dec.get("order_type", "MARKET").upper()
        ep = float(dec.get("entry_price", live) or live)
        sl_ai = float(dec.get("sl", 0) or 0)
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} [{mode}] -> {act} ({otype}) | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            ref_price = ep if (otype == "LIMIT" and ep > 0) else live
            if act == "LONG":
                if otype == "LIMIT" and ref_price >= live:
                    ref_price = live * 0.9985
                sl_final = max(ref_price * (1 - max_sl), min(ref_price * (1 - min_sl), sl_ai))
            else:
                if otype == "LIMIT" and ref_price <= live:
                    ref_price = live * 1.0015
                sl_final = min(ref_price * (1 + max_sl), max(ref_price * (1 + min_sl), sl_ai))

            qty = float(ex.amount_to_precision(sym, notional / ref_price))
            if otype == "LIMIT":
                lp = float(ex.price_to_precision(sym, ref_price))
                aman_api(ex.create_order, sym, 'limit', 'buy' if act == 'LONG' else 'sell', qty, lp, {'positionSide': act})
                sl_set = set_sl(sym, act.lower(), qty, sl_final)
                log(f"AI LIMIT {act} [{mode}] {sym} Qty:{qty} @ {lp} | SL:{sl_set} | {rsn}")
            else:
                aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
                sl_set = set_sl(sym, act.lower(), qty, sl_final)
                log(f"AI ENTRY {act} [{mode}] {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
