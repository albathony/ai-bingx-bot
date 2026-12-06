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
    for coba in range(3):
        try:
            time.sleep(0.45)
            return func(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "109420" in err or "position not exist" in err:
                raise e
            if coba < 2:
                time.sleep(2.5 * (coba + 1))
            else:
                raise e

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def baca_memori_log(n=5):
    if not os.path.exists("laporan_mingguan.txt"):
        return "Belum ada riwayat transaksi."
    with open("laporan_mingguan.txt", encoding="utf-8") as f:
        baris = [b.strip() for b in f.readlines() if b.strip()]
    return " | ".join(baris[-n:]) if baris else "Belum ada riwayat transaksi."

def get_df(sym, tf):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=40)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    tr = pd.concat([df['h'] - df['l'], (df['h'] - df['c'].shift()).abs(), (df['l'] - df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr_pct'] = tr.rolling(14).mean() / df['c']
    return df

def hitung_sr(df):
    s1 = float(df['l'].tail(35).min())
    r1 = float(df['h'].tail(35).max())
    s_dekat = float(df['l'].tail(12).min())
    r_dekat = float(df['h'].tail(12).max())
    return round(s1, 6), round(r1, 6), round(s_dekat, 6), round(r_dekat, 6)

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
    for url in ("https://cointelegraph.com/rss", "https://www.coindesk.com/arc/outboundfeeds/rss/"):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:3] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil[:5]) if hasil else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    memori = baca_memori_log(5)
    prompt_lengkap = f"BERITA KRIPTO TERBARU: {berita}\nMEMORI 5 LOG TERAKHIR: {memori}\n\n{prompt}"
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
    return {"act": "WAIT", "mode": "STANDBY", "order_type": "MARKET", "entry_price": 0, "sl": 0, "analisis": "-", "r": "Server AI padat"}

def sapu_bersih_stop(sym):
    try:
        orders = aman_api(ex.fetch_open_orders, sym, params={'stop': True})
        for o in orders:
            try:
                aman_api(ex.cancel_order, o['id'], sym, params={'stop': True})
            except Exception:
                pass
    except Exception:
        pass
    try:
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass

def sapu_bersih_limit(sym):
    try:
        orders = aman_api(ex.fetch_open_orders, sym)
        for o in orders:
            try:
                aman_api(ex.cancel_order, o['id'], sym)
            except Exception:
                pass
    except Exception:
        pass

def cek_antrean_limit(sym):
    try:
        orders = aman_api(ex.fetch_open_orders, sym)
        for o in orders:
            if o.get('type', '').lower() == 'limit' and o.get('status', '').lower() in ('open', 'new'):
                ts = int(o.get('timestamp') or 0)
                umur_menit = (time.time() * 1000 - ts) / 60000 if ts > 0 else 0
                if umur_menit < 15:
                    return o
                else:
                    aman_api(ex.cancel_order, o['id'], sym)
                    print(f"[EXPIRED-LIMIT] Antrean limit {sym} > 15 menit dibatalkan.")
    except Exception:
        pass
    return None

def get_active_sl(sym):
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
    except Exception:
        pass
    return 0.0

def cek_posisi_masih_ada(sym):
    try:
        pos = [p for p in aman_api(ex.fetch_positions, [sym]) if float(p.get('contracts', 0)) > 0]
        return pos[0] if pos else None
    except Exception:
        return None

def set_sl(sym, side, qty, pr):
    if not cek_posisi_masih_ada(sym):
        return 0.0
    sapu_bersih_stop(sym)
    sp = float(ex.price_to_precision(sym, pr))
    try:
        aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
        return sp
    except Exception as e:
        if "109420" in str(e) or "position not exist" in str(e):
            return 0.0
        raise e

def run():
    for sym in CFG.keys():
        cek_riwayat_tertutup(sym)

    pos_list = [p for p in aman_api(ex.fetch_positions, list(CFG.keys())) if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (TRAILING BOT MURNI TUNGGAL + DETEKSI PUNCAK CANDLE)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        sapu_bersih_limit(sym)
        lev, min_sl, max_sl = CFG[sym]
        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")
        s1_15, r1_15, sd_15, rd_15 = hitung_sr(df15)
        s1_1h, r1_1h, _, _ = hitung_sr(df1h)

        live = float(df5.iloc[-1]['c'])
        peak_price = float(df5.tail(2)['h'].max()) if side == 'long' else float(df5.tail(2)['l'].min())
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        peak_pnl_pct = ((peak_price - entry) / entry if side == 'long' else (entry - peak_price) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_sl(sym, side, qty, sl_wajib)
            if cur_sl > 0:
                print(f"[FIX-SL] SL dipasang di batas struktur: {cur_sl}")

        if peak_pnl_pct >= 0.25 and pnl_pct >= 0.16:
            if side == 'long':
                be_sl = max(entry * 1.0015, live * (1 - 0.0022)) if pnl_pct >= 0.45 else entry * 1.0014
                if be_sl > cur_sl and be_sl < live:
                    cur_sl = set_sl(sym, side, qty, be_sl)
                    if cur_sl > 0:
                        print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL dinaikkan ke {cur_sl}")
            else:
                be_sl = min(entry * 0.9985, live * (1 + 0.0022)) if pnl_pct >= 0.45 else entry * 0.9986
                if (cur_sl == 0 or be_sl < cur_sl) and be_sl > live:
                    cur_sl = set_sl(sym, side, qty, be_sl)
                    if cur_sl > 0:
                        print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL diturunkan ke {cur_sl}")

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Baca PETA BESAR dulu lalu detail kecil. "
            f"FEE BINGX: 0.10% harga (0.50% ROI 5x). "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | Puncak 10m: {peak_price} (Peak PnL: {peak_pnl_pct:+.2f}%) | PnL Saat Ini: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL Aktif: {cur_sl}. "
            f"PETA S/R 1H: Support={s1_1h}, Resistance={r1_1h} | PETA S/R 15M: Support={s1_15} (dekat={sd_15}), Resistance={r1_15} (dekat={rd_15}). "
            f"1. TREN BESAR 2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"2. TREN UTAMA 1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"3. STRUKTUR 15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"4. MIKRO 5m: {df5.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Evaluasi posisi aktif: Jangan panik cut loss oleh goyangan kecil kecuali struktur utama 15m/1h patah atau berita darurat. "
            f"Jika profit bagus dan tren masih kuat, geser SL untuk trailing profit. Jika menabrak Resistance/Support kuat dan muncul penolakan puncak, CLOSE untuk panen. "
            f'Balas JSON: {{"analisis":"analisa struktur & momentum", "act":"HOLD"/"TRAIL_SL"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if not cek_posisi_masih_ada(sym):
            print(f"[INFO] Posisi {sym} baru saja tertutup oleh server BingX.")
            return

        if act == "CLOSE":
            sapu_bersih_stop(sym)
            try:
                aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
                log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
            except Exception as e:
                if "109420" not in str(e):
                    raise e
        elif act == "TRAIL_SL" and n_sl > 0:
            if (side == 'long' and n_sl > cur_sl and n_sl < live) or                (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live):
                sl_set = set_sl(sym, side, qty, n_sl)
                if sl_set > 0:
                    print(f"[AI-TRAIL] {sym} SL digeser ke {sl_set} | {rsn}")
        return

    # 2. CARI PELUANG BARU (PERTAHANKAN ANTREAN LIMIT YANG MASIH AKTIF < 15 MENIT)
    for sym, (lev, min_sl, max_sl) in CFG.items():
        sapu_bersih_stop(sym)
        antrean = cek_antrean_limit(sym)
        if antrean:
            print(f"[WAIT-LIMIT] {sym} masih menunggu jemputan {antrean['side'].upper()} @ {antrean['price']}")
            continue

        df2h, df1h = get_df(sym, "2h"), get_df(sym, "1h")
        df15, df5 = get_df(sym, "15m"), get_df(sym, "5m")
        s1_15, r1_15, sd_15, rd_15 = hitung_sr(df15)
        s1_1h, r1_1h, _, _ = hitung_sr(df1h)

        live = float(df5.iloc[-1]['c'])
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        r6_5m = float(df5.iloc[-1]['r6'])
        max_sl_dinamis = min(max_sl, max(min_sl, atr_15m * 2.0))

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Bebas berkreasi dengan 2 mode (TREND_HUNTER atau SNIPER_SCALPER), TAPI berpikir mendalam & disiplin! "
            f"FEE BINGX: 0.10% harga (Market) / 0.04% (Limit). Jangan masuk jika jarak ke S/R penghalang < 0.30% harga. "
            f"Harga Live: {live} | Volatilitas ATR 15m: {atr_15m*100:.2f}% | RSI6(5m): {r6_5m:.1f}. "
            f"PETA S/R 1H: Support={s1_1h}, Resistance={r1_1h} | PETA S/R 15M: Support={s1_15} (dekat={sd_15}), Resistance={r1_15} (dekat={rd_15}). "
            f"1. PETA BESAR 2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"2. TREN UTAMA 1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"3. STRUKTUR 15m: {df15.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"4. MIKRO 5m: {df5.tail(5)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"ATURAN LOGIKA WAJIB: "
            f"- Cek MEMORI 5 LOG TERAKHIR di atas: jangan mengulang arah yang baru saja kalah di area konsolidasi yang sama (flip-flop). "
            f"- Baca peta besar 2h/1h dulu: setelah Major Breakout naik, penurunan sementara adalah profit taking (cari LONG di retest support, dilarang melawan dengan SHORT). "
            f"- Bedakan 5 candle beruntun sehat (badan tebal, minim sumbu -> lanjut tren) vs kelelahan (badan mengecil, sumbu panjang -> jangan kejar pucuk). "
            f"- Pilih 'MARKET' jika momentum breakout baru pecah; pilih 'LIMIT' dan tentukan 'entry_price' di area retest/koreksi jika harga sedang melambung. "
            f"- Tentukan 'sl' di luar area pembatalan struktur (jarak {min_sl*100:.2f}% - {max_sl_dinamis*100:.2f}%). "
            f'Balas JSON: {{"analisis":"analisa struktur & memori", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "act":"LONG"/"SHORT"/"WAIT", "order_type":"MARKET"/"LIMIT", "entry_price": angka_harga, "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "TREND_HUNTER").upper()
        otype = dec.get("order_type", "MARKET").upper()
        e_ai = float(dec.get("entry_price", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} [{mode}] -> {act} ({otype}) | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": act})
            except Exception:
                pass

            if otype == "LIMIT" and e_ai > 0:
                if (act == "LONG" and e_ai < live * 0.9992) or (act == "SHORT" and e_ai > live * 1.0008):
                    ep = float(ex.price_to_precision(sym, e_ai))
                    qty = float(ex.amount_to_precision(sym, notional / ep))
                    aman_api(ex.create_order, sym, 'limit', 'buy' if act == 'LONG' else 'sell', qty, ep, {'positionSide': act})
                    log(f"AI LIMIT {act} [{mode}] {sym} Qty:{qty} @ {ep} (Target SL:{sl_ai}) | {rsn}")
                    return

            ep = live
            if act == "LONG":
                sl_final = max(ep * (1 - max_sl_dinamis), min(ep * (1 - min_sl), sl_ai))
            else:
                sl_final = min(ep * (1 + max_sl_dinamis), max(ep * (1 + min_sl), sl_ai))

            qty = float(ex.amount_to_precision(sym, notional / ep))
            aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sl_set = set_sl(sym, act.lower(), qty, sl_final)
            log(f"AI MARKET {act} [{mode}] {sym} Qty:{qty} @ {ep} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
