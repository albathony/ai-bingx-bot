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

# [Leverage, Base_Min_SL, Base_Max_SL]
CFG = {
    "BTC/USDT:USDT":      [5, 0.005, 0.020],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.030]
}

def aman_api(fn, *args, **kwargs):
    for i in range(4):
        try:
            time.sleep(0.45)
            return fn(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "100410" in err or "rate" in err.lower() or "timeout" in err.lower():
                time.sleep(2 * (i + 1))
            elif i == 3:
                raise e
            else:
                time.sleep(1.5)

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def get_df(sym, tf):
    raw = aman_api(ex.fetch_ohlcv, sym, tf, limit=45)
    df = pd.DataFrame(raw, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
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
    s_dekat = float(sub.tail(12)['l'].min())
    r_dekat = float(sub.tail(12)['h'].max())
    return round(s1, 6), round(r1, 6), round(s_dekat, 6), round(r_dekat, 6)

def catat_riwayat_server(sym):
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
    sumber = [
        "https://cointelegraph.com/rss",
        "https://www.coindesk.com/arc/outboundfeeds/rss/"
    ]
    judul_all = []
    for url in sumber:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:4] if item.find('title') is not None]
            judul_all.extend(judul)
        except Exception:
            continue
    return " | ".join(judul_all[:6]) if judul_all else "Tidak ada berita baru diambil"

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
    return {"act": "WAIT", "mode": "STANDBY", "order_type": "MARKET", "entry_price": 0, "sl": 0, "r": "Server AI padat"}

def sapu_bersih_order(sym, hapus_limit_entry=True):
    try:
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass
    if hapus_limit_entry:
        try:
            aman_api(ex.cancel_all_orders, sym)
        except Exception:
            pass
    for p_extra in ({'stop': True}, {}):
        try:
            orders = aman_api(ex.fetch_open_orders, sym, params=p_extra)
            for o in orders:
                if not hapus_limit_entry and not p_extra:
                    continue
                oid = o.get('id')
                if oid:
                    aman_api(ex.cancel_order, oid, sym, params=p_extra)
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

def set_trailing_sl(sym, side, qty, pr):
    sapu_bersih_order(sym, hapus_limit_entry=True)
    sp = float(ex.price_to_precision(sym, pr))
    aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
    return sp

def run():
    pos_all = aman_api(ex.fetch_positions, list(CFG.keys()))
    pos_list = [p for p in pos_all if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (TRAILING BOT MURNI + PETA SUPPORT/RESISTANCE)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, base_min_sl, base_max_sl = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15m, r1_15m, sd_15m, rd_15m = hitung_sr(df15)
        s1_1h, r1_1h, sd_1h, rd_1h = hitung_sr(df1h)
        live = float(df5.iloc[-1]['c'])
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        dyn_max_sl = min(base_max_sl, max(base_min_sl * 1.5, atr_15m * 2.0))
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - dyn_max_sl)) or (side == 'short' and cur_sl > entry * (1 + dyn_max_sl)):
            sl_wajib = entry * (1 - dyn_max_sl) if side == 'long' else entry * (1 + dyn_max_sl)
            cur_sl = set_trailing_sl(sym, side, qty, sl_wajib)
            print(f"[FIX-SL] SL dikawal ke batas struktur: {cur_sl}")

        if 0.25 <= pnl_pct < 0.55:
            if side == 'long':
                be_sl = entry * 1.0015
                if be_sl > cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, be_sl)
                    print(f"[TRAILING-BE] {sym} ROI {roi_pct:+.2f}% -> SL dikunci impas di {cur_sl}")
            else:
                be_sl = entry * 0.9985
                if cur_sl == 0 or be_sl < cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, be_sl)
                    print(f"[TRAILING-BE] {sym} ROI {roi_pct:+.2f}% -> SL dikunci impas di {cur_sl}")
        elif pnl_pct >= 0.55:
            jarak_trail = max(0.0030, atr_15m * 0.85)
            if side == 'long':
                target_sl = max(entry * 1.0030, live * (1 - jarak_trail))
                if target_sl > cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, target_sl)
                    print(f"[TRAILING-PROFIT] {sym} ROI {roi_pct:+.2f}% -> SL didorong naik ke {cur_sl}")
            else:
                target_sl = min(entry * 0.9970, live * (1 + jarak_trail))
                if cur_sl == 0 or target_sl < cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, target_sl)
                    print(f"[TRAILING-PROFIT] {sym} ROI {roi_pct:+.2f}% -> SL didorong turun ke {cur_sl}")

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Tugasmu mengawal posisi aktif tanpa plafon TP statis! "
            f"ATURAN FEE BINGX: Total fee 0.10% harga (0.50% ROI 5x). "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI Layar: {roi_pct:+.2f}%) | Trailing SL Aktif: {cur_sl}. "
            f"PETA SUPPORT & RESISTANCE: 15m(S1={s1_15m}, R1={r1_15m}, S_dekat={sd_15m}, R_dekat={rd_15m}) | 1h(S1={s1_1h}, R1={r1_1h}). "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Putuskan tindakan LIVE: "
            f"- 'CLOSE': Jika PnL Harga >= +0.55% DAN harga mentok di atap Resistance (untuk LONG) atau lantai Support (untuk SHORT) disertai sumbu penolakan/berita buruk, ATAU jika struktur tren patah total. "
            f"- 'TRAIL': Jika struktur tren 1h/2h masih valid dan kamu ingin menggeser Trailing SL lebih rapat di bawah/atas swing terbaru (isi angka di 'sl'). "
            f"- 'HOLD': Jika tren besar masih terus jalan dan Trailing SL sudah aman mengawal. "
            f'Balas JSON: {{"act":"HOLD"/"TRAIL"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            sapu_bersih_order(sym, hapus_limit_entry=True)
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif act == "TRAIL" and n_sl > 0:
            if (side == 'long' and n_sl > cur_sl and n_sl < live * 0.9985) or                (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live * 1.0015):
                sl_set = set_trailing_sl(sym, side, qty, n_sl)
                print(f"[AI-TRAIL] SL digeser AI ke: {sl_set}")
        return

    # 2. GERBANG BEBAS MUTLAK: TANPA FILTER KAKU PYTHON, PRIORITAS BREAKOUT MARKET DI AWAL TREN
    for sym, (lev, base_min_sl, base_max_sl) in CFG.items():
        catat_riwayat_server(sym)
        sapu_bersih_order(sym, hapus_limit_entry=False)

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15m, r1_15m, sd_15m, rd_15m = hitung_sr(df15)
        s1_1h, r1_1h, sd_1h, rd_1h = hitung_sr(df1h)
        live = float(df5.iloc[-1]['c'])
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        dyn_max_sl = min(base_max_sl, max(base_min_sl * 1.5, atr_15m * 2.0))

        # Cek jika ada order LIMIT entry lama yang belum terjemput > 15 menit
        limit_aktif = False
        try:
            open_lim = aman_api(ex.fetch_open_orders, sym)
            for o in open_lim:
                ts_o = int(o.get('timestamp') or 0)
                if (time.time() * 1000 - ts_o) > (15 * 60 * 1000):
                    aman_api(ex.cancel_order, o['id'], sym)
                else:
                    limit_aktif = True
        except Exception:
            pass
        if limit_aktif:
            print(f"[MENUNGGU-LIMIT] {sym} masih menunggu antrean harga jemputan koreksi.")
            continue

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Kamu punya kebebasan penuh masuk pasar kapan saja jika arah terbaca jelas! "
            f"ATURAN FEE & RISIKO: Biaya pulang-pergi BingX 0.10% harga. Pastikan ruang target profit minimal 1.8x lebih besar dari jarak SL agar menang menutup rugi. "
            f"Harga Live: {live} | Volatilitas ATR 15m: {atr_15m*100:.2f}%. "
            f"PETA SUPPORT & RESISTANCE: 15m(S1={s1_15m}, R1={r1_15m}, S_dekat={sd_15m}, R_dekat={rd_15m}) | 1h(S1={s1_1h}, R1={r1_1h}). "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"STRATEGI EKSEKUSI EKSPANSIF (JANGAN KETINGGALAN KERETA): "
            f"1. PRIORITASKAN 'MARKET': Jika harga baru saja menjebol Resistance/Support (Breakout/Breakdown), atau tren 15m/1h baru mulai bergerak naik/turun dengan volume meningkat (RSI belum ekstrem > 80 untuk Long atau < 20 untuk Short), LANGSUNG MASUK 'MARKET' agar tidak ketinggalan ledakan tren! "
            f"2. GUNAKAN 'LIMIT': HANYA jika harga sudah terlanjur terbang sangat jauh di ujung candle ekstrem (RSI > 80 atau < 20) sehingga butuh koreksi tipis; tentukan 'entry_price' di area retest terdekat. "
            f"3. PILIH MODE: 'TREND_HUNTER' (jika tren 1h & 2h searah kuat) atau 'SNIPER_SCALPER' (jika ayunan jangka pendek lebar). Jika arah tidak terbaca, pilih 'WAIT'. "
            f"4. Tentukan 'sl' di luar area Support/Resistance (jarak {base_min_sl*100:.2f}% - {dyn_max_sl*100:.2f}%). "
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "order_type":"MARKET"/"LIMIT", "entry_price": angka_entry, "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "TREND_HUNTER").upper()
        otype = dec.get("order_type", "MARKET").upper()
        e_ai = float(dec.get("entry_price", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} -> {act} [{mode} | {otype}] | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            if otype == "LIMIT" and e_ai > 0:
                if act == "LONG" and e_ai < live * 0.9990:
                    entry_exec = float(ex.price_to_precision(sym, e_ai))
                elif act == "SHORT" and e_ai > live * 1.0010:
                    entry_exec = float(ex.price_to_precision(sym, e_ai))
                else:
                    otype = "MARKET"
                    entry_exec = live
            else:
                otype = "MARKET"
                entry_exec = live

            if act == "LONG":
                sl_final = max(entry_exec * (1 - dyn_max_sl), min(entry_exec * (1 - base_min_sl), sl_ai))
            else:
                sl_final = min(entry_exec * (1 + dyn_max_sl), max(entry_exec * (1 + base_min_sl), sl_ai))

            qty = float(ex.amount_to_precision(sym, notional / entry_exec))
            if otype == "LIMIT":
                aman_api(ex.create_order, sym, 'limit', 'buy' if act == 'LONG' else 'sell', qty, entry_exec, {'positionSide': act})
                sl_set = set_trailing_sl(sym, act.lower(), qty, sl_final)
                log(f"AI LIMIT ENTRY {act} [{mode}] {sym} Qty:{qty} @ {entry_exec} | SL:{sl_set} | {rsn}")
            else:
                aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
                sl_set = set_trailing_sl(sym, act.lower(), qty, sl_final)
                log(f"AI MARKET ENTRY {act} [{mode}] {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
