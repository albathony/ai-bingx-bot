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
    "BTC/USDT:USDT":      [5, 0.005, 0.018],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.025]
}

def aman_api(fn, *args, **kwargs):
    for i in range(4):
        try:
            time.sleep(0.45)
            return fn(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "100410" in err or "Too Many" in err or "timeout" in err.lower():
                time.sleep(2 * (i + 1))
            else:
                if i == 3:
                    raise e
                time.sleep(1.5)
    return None

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def hitung_sr(df):
    h_max = float(df['h'].max())
    l_min = float(df['l'].min())
    return round(l_min, 7), round(h_max, 7)

def get_df(sym, tf):
    raw = aman_api(ex.fetch_ohlcv, sym, tf, limit=40)
    df = pd.DataFrame(raw, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    tr = pd.concat([df['h'] - df['l'], (df['h'] - df['c'].shift()).abs(), (df['l'] - df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr_pct'] = tr.rolling(14).mean() / df['c']
    return df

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

def sapu_bersih_order(sym):
    try:
        aman_api(ex.cancel_all_orders, sym)
    except Exception:
        pass
    try:
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass
    for p_extra in ({}, {'stop': True}):
        try:
            orders = aman_api(ex.fetch_open_orders, sym, params=p_extra) or []
            for o in orders:
                aman_api(ex.cancel_order, o['id'], sym, params=p_extra)
        except Exception:
            pass

def ambil_berita_terbaru():
    hasil = []
    urls = [
        "https://cointelegraph.com/rss",
        "https://www.coindesk.com/arc/outboundfeeds/rss/"
    ]
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:3] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil[:5]) if hasil else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"BERITA KRIPTO REAL-TIME: {berita}\n\n{prompt}"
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
    return {"act": "WAIT", "mode": "STANDBY", "order_type": "MARKET", "entry_price": 0, "sl": 0, "r": "Server AI padat"}

def get_active_sl(sym):
    for p_extra in ({'stop': True}, {}):
        try:
            orders = aman_api(ex.fetch_open_orders, sym, params=p_extra) or []
            for o in orders:
                sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
                if sp > 0:
                    return sp
        except Exception:
            pass
    return 0.0

def set_sl_tunggal(sym, side, qty, pr):
    sapu_bersih_order(sym)
    sp = float(ex.price_to_precision(sym, pr))
    aman_api(ex.create_order, sym, 'STOP_MARKET', 'sell' if side == 'long' else 'buy', qty, None, {'stopPrice': sp, 'positionSide': side.upper()})
    return sp

def run():
    pos_raw = aman_api(ex.fetch_positions, list(CFG.keys())) or []
    pos_list = [p for p in pos_raw if float(p.get('contracts', 0)) > 0]
    bal_raw = aman_api(ex.fetch_balance) or {'USDT': {'free': 0, 'total': 0}}
    bal = bal_raw['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (TRAILING BOT MURNI + ANALISIS S/R & STRUKTUR AI)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, base_max_sl = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15m, r1_15m = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        max_sl = min(base_max_sl, max(min_sl * 1.5, atr_15m * 2.0))

        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        # Pastikan SL tunggal wajib terpasang di batas aman agar tidak pernah terjadi rugi besar
        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_sl_tunggal(sym, side, qty, sl_wajib)
            print(f"[FIX-SL] SL tunggal dipasang di: {cur_sl}")

        # Trailing Bot Tahap 1: Kunci Impas (Break-Even) di atas fee saat profit >= +0.30% harga
        if 0.30 <= pnl_pct < 0.65:
            if side == 'long':
                be_sl = entry * 1.0018
                if be_sl > cur_sl:
                    cur_sl = set_sl_tunggal(sym, side, qty, be_sl)
                    print(f"[TRAILING-BE] {sym} ROI {roi_pct:+.2f}% -> SL digeser impas ke {cur_sl}")
            else:
                be_sl = entry * 0.9982
                if cur_sl == 0 or be_sl < cur_sl:
                    cur_sl = set_sl_tunggal(sym, side, qty, be_sl)
                    print(f"[TRAILING-BE] {sym} ROI {roi_pct:+.2f}% -> SL digeser impas ke {cur_sl}")

        # Trailing Bot Tahap 2: Kawal profit berjalan tanpa batas atas (sejak >= +0.65% harga)
        elif pnl_pct >= 0.65:
            jarak_trail = max(0.0035, atr_15m * 0.85)
            if side == 'long':
                target_sl = max(entry * 1.0035, live * (1 - jarak_trail))
                if target_sl > cur_sl:
                    cur_sl = set_sl_tunggal(sym, side, qty, target_sl)
                    print(f"[TRAILING-PROFIT] {sym} ROI {roi_pct:+.2f}% -> SL naik ke {cur_sl}")
            else:
                target_sl = min(entry * 0.9965, live * (1 + jarak_trail))
                if cur_sl == 0 or target_sl < cur_sl:
                    cur_sl = set_sl_tunggal(sym, side, qty, target_sl)
                    print(f"[TRAILING-PROFIT] {sym} ROI {roi_pct:+.2f}% -> SL turun ke {cur_sl}")

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Tidak ada TP statis—kita memakai TRAILING BOT MURNI agar profit bisa tumbuh besar! "
            f"ATURAN FEE BINGX: Taker fee pulang-pergi 0.10% harga. Pastikan setiap penutupan menghasilkan profit bersih atau memotong rugi kecil! "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL Aktif: {cur_sl}. "
            f"PETA SUPPORT & RESISTANCE (40 candle): Support 15m={s1_15m}, Resistance 15m={r1_15m} | Support 1h={s1_1h}, Resistance 1h={r1_1h}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Evaluasi posisi aktif: "
            f"- 'CLOSE': HANYA jika harga menempel di atap Resistance (untuk LONG) atau lantai Support (untuk SHORT) dengan sumbu penolakan kuat & PnL Harga >= +0.45%, ATAU jika struktur tren patah total sebelum menyentuh SL. "
            f"- 'HOLD': Jika tren masih valid; kamu boleh sarankan angka 'sl' baru untuk mengunci profit di bawah swing low / di atas swing high terbaru. "
            f'Balas JSON: {{"act":"HOLD"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-EXIT] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            sapu_bersih_order(sym)
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI PANEN/EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif n_sl > 0:
            if (side == 'long' and n_sl > cur_sl and n_sl < live * 0.9985) or                (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live * 1.0015):
                set_sl_tunggal(sym, side, qty, n_sl)
                print(f"[AI-TRAIL] SL digeser AI berdasarkan struktur ke: {n_sl}")
        return

    # 2. GERBANG TERBUKA PENUH: AI BEBAS MASUK KAPAN SAJA SESUAI METODENYA
    for sym, (lev, min_sl, base_max_sl) in CFG.items():
        catat_riwayat_server(sym)
        sapu_bersih_order(sym)

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        s1_15m, r1_15m = hitung_sr(df15)
        s1_1h, r1_1h = hitung_sr(df1h)
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        max_sl = min(base_max_sl, max(min_sl * 1.5, atr_15m * 2.0))
        live = float(df5.iloc[-1]['c'])

        prompt = (
            f"Kamu Master Quant Trader {sym} ({lev}x). Kamu diberi KEBEBASAN PENUH masuk pasar kapan saja (volatile, breakout tembus resistance/support, trend following, maupun scalping) selama metodenya terbaca jelas! "
            f"ATURAN RISK:REWARD & FEE BINGX: Biaya pulang-pergi 0.10% (Market) atau 0.04% (Limit). Jangan pernah masuk jika jarak potensi profit lebih kecil dari jarak SL! Pastikan rasio potensi untung minimal 1.8x lebih besar dari risiko SL. "
            f"Harga Live: {live} | Volatilitas ATR 15m: {atr_15m*100:.2f}%. "
            f"PETA SUPPORT & RESISTANCE (40 candle): Support 15m={s1_15m}, Resistance 15m={r1_15m} | Support 1h={s1_1h}, Resistance 1h={r1_1h}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"PRINSIP LOGIKA SABAR & PRESISI: "
            f"1. Jika arah pasar terbaca jelas, pilih mode 'TREND_HUNTER' (tren 1h/2h searah) atau 'SNIPER_SCALPER' (ayunan 5m/15m). Jika arah buram/risk-reward buruk, pilih 'WAIT'. "
            f"2. Cara Masuk ('order_type'): Pilih 'MARKET' jika harga baru saja breakout menembus Resistance/Support atau momentum baru dimulai. Pilih 'LIMIT' jika candle sudah terlanjur panjang terbang/jatuh, lalu tentukan 'entry_price' di area jemputan koreksi (retest) agar tidak membeli di pucuk atau menjual di dasar! "
            f"3. Tentukan 'sl' (titik batal struktur di luar Support/Resistance dengan ruang napas agar tidak tersapu sumbu palsu) dalam rentang {min_sl*100:.2f}% sampai {max_sl*100:.2f}% dari harga masuk. "
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "order_type":"MARKET"/"LIMIT", "entry_price": angka_harga_masuk, "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "SNIPER_SCALPER").upper()
        otype = dec.get("order_type", "MARKET").upper()
        e_price = float(dec.get("entry_price", 0))
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} @ {live} -> {act} ({mode}/{otype}) | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            if otype == "LIMIT" and e_price > 0:
                if (act == "LONG" and e_price < live) or (act == "SHORT" and e_price > live):
                    ep = float(ex.price_to_precision(sym, e_price))
                    qty = float(ex.amount_to_precision(sym, notional / ep))
                    if act == "LONG":
                        sl_final = max(ep * (1 - max_sl), min(ep * (1 - min_sl), sl_ai))
                    else:
                        sl_final = min(ep * (1 + max_sl), max(ep * (1 + min_sl), sl_ai))
                    aman_api(ex.create_order, sym, 'limit', 'buy' if act == 'LONG' else 'sell', qty, ep, {'positionSide': act})
                    sl_set = set_sl_tunggal(sym, act.lower(), qty, sl_final)
                    log(f"AI LIMIT [{mode}] {act} {sym} Qty:{qty} @ {ep} | SL:{sl_set} | {rsn}")
                    return

            if act == "LONG":
                sl_final = max(live * (1 - max_sl), min(live * (1 - min_sl), sl_ai))
            else:
                sl_final = min(live * (1 + max_sl), max(live * (1 + min_sl), sl_ai))

            qty = float(ex.amount_to_precision(sym, notional / live))
            aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sl_set = set_sl_tunggal(sym, act.lower(), qty, sl_final)
            log(f"AI MARKET [{mode}] {act} {sym} Qty:{qty} @ {live} | SL:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
