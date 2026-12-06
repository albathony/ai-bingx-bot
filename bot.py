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
    tr = pd.concat([df['h'] - df['l'], (df['h'] - df['c'].shift()).abs(), (df['l'] - df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr_pct'] = (tr.rolling(14).mean() / df['c']) * 100
    return df

def ambil_berita_terbaru():
    urls = [
        "https://cointelegraph.com/rss",
        "https://www.coindesk.com/arc/outboundfeeds/rss/"
    ]
    hasil = []
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:4] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            pass
    return " | ".join(hasil[:6]) if hasil else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"RADAR BERITA KRIPTO REAL-TIME: {berita}\n\n{prompt}"
    for model_name in ("gemini-2.5-flash", "gemini-2.0-flash"):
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
    return {"act": "WAIT", "mode": "STANDBY", "sl": 0, "tp": 0, "r": "Server AI padat"}

def cek_riwayat_server(sym):
    try:
        trades = ex.fetch_my_trades(sym, limit=4)
        sudah = open("laporan_mingguan.txt", encoding="utf-8").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            if pnl != 0 and tid not in sudah:
                label = "SERVER TP PANEN" if pnl > 0 else "SERVER SL BATAL"
                log(f"{label} [{sym}] ID:{tid} | Net PnL: {pnl:+.4f} USDT")
                sudah += tid
    except Exception:
        pass

def get_active_orders(sym):
    sl_pr, tp_pr = 0.0, 0.0
    try:
        for o in ex.fetch_open_orders(sym):
            otype = str(o.get('type', '')).upper()
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                if 'TAKE_PROFIT' in otype:
                    tp_pr = sp
                else:
                    sl_pr = sp
    except Exception:
        pass
    return sl_pr, tp_pr

def pasang_bracket(sym, side, qty, sl_pr, tp_pr):
    try:
        ex.cancel_all_orders(sym)
    except Exception:
        pass
    close_side = 'sell' if side == 'long' else 'buy'
    pos_side = side.upper()
    sl_set, tp_set = 0.0, 0.0
    if sl_pr > 0:
        sl_set = float(ex.price_to_precision(sym, sl_pr))
        ex.create_order(sym, 'STOP_MARKET', close_side, qty, None, {'stopPrice': sl_set, 'positionSide': pos_side})
    if tp_pr > 0:
        tp_set = float(ex.price_to_precision(sym, tp_pr))
        ex.create_order(sym, 'TAKE_PROFIT_MARKET', close_side, qty, None, {'stopPrice': tp_set, 'positionSide': pos_side})
    return sl_set, tp_set

def run():
    for s in CFG.keys():
        cek_riwayat_server(s)

    pos_list = [p for p in ex.fetch_positions(list(CFG.keys())) if float(p.get('contracts', 0)) > 0]
    bal = ex.fetch_balance()['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. SENJATA PENGAWAL & PENUTUP POSISI AKTIF (2 MODE ADAPTIF)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl, cur_tp = get_active_orders(sym)

        prompt = (
            f"Kamu Autonomous Quant Trader {sym} ({lev}x). Bot ini akan tidur selama jeda siklus berikutnya, jadi keputusan SL & TP di server BingX adalah pelindung utamamu!\n"
            f"FAKTA FEE BINGX: Taker fee pulang-pergi = 0.10% harga aset ({0.10*lev:.2f}% ROI).\n"
            f"STATUS POSISI: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI Layar: {roi_pct:+.2f}%) | SL Server: {cur_sl} | TP Server: {cur_tp}.\n"
            f"DATA MULTI-TIMEFRAME (o,h,l,c,v,rsi6,rsi12,rsi24,atr_pct):\n"
            f"- 5m (6 candle): {df5.tail(6)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n"
            f"- 15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n"
            f"- 1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24','atr_pct']].round(6).to_dict('records')}\n"
            f"- 2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n\n"
            f"TUGAS EVALUASI SENJATA:\n"
            f"1. Tentukan mode kondisi pasar saat ini: 'TREND_HUNTER' (jika tren 1h & 2h masih kuat searah posisi untuk mengejar profit besar +2% s/d +10% harga) atau 'SNIPER_SCALPER' (jika 1h/2h datar atau mulai melemah).\n"
            f"2. Pilih tindakan taktis:\n"
            f"   - 'CLOSE': Tutup seketika jika struktur tren patah/batal, muncul berita buruk ekstrem, ATAU dalam mode SNIPER_SCALPER profit bersih sudah melewati fee (> +0.30% harga) dan muncul penolakan candle.\n"
            f"   - 'UPDATE_BRACKET': Jika posisi bertahan, hitung ulang harga SL (wajib geser SL ke atas/bawah entry untuk mengunci profit/Break-Even di atas fee 0.12% jika PnL Harga sudah >= +0.28%, atau kawal di bawah swing structure untuk TREND_HUNTER) dan perbarui target TP struktur di server.\n"
            f"   - 'HOLD': Jika posisi sehat dan SL/TP di server sudah optimal.\n"
            f'Balas JSON murni: {{"mode":"TREND_HUNTER"/"SNIPER_SCALPER", "act":"HOLD"/"UPDATE_BRACKET"/"CLOSE", "sl": angka_sl_baru_atau_0, "tp": angka_tp_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        mode = dec.get("mode", "SNIPER_SCALPER").upper()
        act = dec.get("act", "HOLD").upper()
        n_sl = float(dec.get("sl", 0))
        n_tp = float(dec.get("tp", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-MANAGE|{mode}] {sym} (PnL {pnl_pct:+.2f}% | ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            try:
                ex.cancel_all_orders(sym)
            except Exception:
                pass
            ex.create_order(sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI CLOSE [{mode}] {side.upper()} {sym} @ {live} (PnL {pnl_pct:+.2f}% | ROI {roi_pct:+.2f}%) | {rsn}")
        elif act == "UPDATE_BRACKET":
            sl_use = n_sl if n_sl > 0 else cur_sl
            tp_use = n_tp if n_tp > 0 else cur_tp
            # Validasi arah agar SL/TP tidak terbalik terhadap harga live
            valid_sl = (side == 'long' and 0 < sl_use < live) or (side == 'short' and sl_use > live)
            valid_tp = (side == 'long' and tp_use > live) or (side == 'short' and 0 < tp_use < live)
            if valid_sl or valid_tp:
                sl_set, tp_set = pasang_bracket(sym, side, qty, sl_use if valid_sl else cur_sl, tp_use if valid_tp else cur_tp)
                log(f"AI UPDATE BRACKET [{mode}] {sym} @ {live} | SL:{sl_set} | TP:{tp_set} | {rsn}")
        return

    # 2. SENJATA INTELIJEN & EKSEKUSI PEMBUKAAN POSISI (2 MODE ADAPTIF)
    for sym, lev in CFG.items():
        try:
            ex.cancel_all_orders(sym)
            ex.set_leverage(lev, sym, params={"side": "LONG"})
            ex.set_leverage(lev, sym, params={"side": "SHORT"})
        except Exception:
            pass

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])

        prompt = (
            f"Kamu Autonomous Quant Trader {sym} ({lev}x). Tugasmu menganalisis pasar dan merancang rencana eksekusi lengkap sebelum bot tidur!\n"
            f"FAKTA FEE BINGX: Total biaya buka+tutup (Market Order) = 0.10% harga aset ({0.10*lev:.2f}% ROI).\n"
            f"HARGA LIVE: {live}\n"
            f"DATA MULTI-TIMEFRAME (o,h,l,c,v,rsi6,rsi12,rsi24,atr_pct):\n"
            f"- 5m (6 candle): {df5.tail(6)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n"
            f"- 15m (4 candle): {df15.tail(4)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n"
            f"- 1h (4 candle): {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24','atr_pct']].round(6).to_dict('records')}\n"
            f"- 2h (3 candle): {df2h.tail(3)[['o','h','l','c','v','r6','r12','atr_pct']].round(6).to_dict('records')}\n\n"
            f"ATURAN PEMILIHAN SENJATA & MODE:\n"
            f"1. 'TREND_HUNTER' (Long Profit): Aktifkan jika tren 1h & 2h searah kuat dengan volume besar. Pasang SL di titik pembatalan struktur 15m/1h, dan pasang TP jauh di target resistensi/support utama 1h/2h (+2.0% s/d +8.0% dari harga live).\n"
            f"2. 'SNIPER_SCALPER' (Profit Cepat): Aktifkan jika 1h/2h datar, namun ayunan 5m/15m memiliki ruang bersih minimal > 0.35% dari harga live (wajib cukup menutup fee 0.10% + profit bersih). Pasang SL ketat di balik swing 5m/15m dan TP presisi di resistensi/support terdekat.\n"
            f"3. 'STANDBY' (act='WAIT'): Pilih jika pasar sideways sempit (ruang gerak < 0.30%), sinyal bertabrakan, atau ada berita berisiko tinggi.\n"
            f"4. Pastikan Risk:Reward minimal 1:1.5 dan jarak TP wajib lebih besar dari jarak SL.\n"
            f'Balas JSON murni: {{"mode":"TREND_HUNTER"/"SNIPER_SCALPER"/"STANDBY", "act":"LONG"/"SHORT"/"WAIT", "sl": angka_sl, "tp": angka_tp, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        mode = dec.get("mode", "STANDBY").upper()
        act = dec.get("act", "WAIT").upper()
        sl_ai = float(dec.get("sl", 0))
        tp_ai = float(dec.get("tp", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN|{mode}] {sym} @ {live} -> {act} | SL:{sl_ai} | TP:{tp_ai} | {rsn}")

        notional = free * 0.40 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and tp_ai > 0 and notional >= 11:
            # Validasi logis SL & TP serta batas kerugian maksimal darurat (maks 2.5% harga)
            if act == "LONG" and (sl_ai < live < tp_ai) and ((tp_ai - live) / live >= 0.0025):
                sl_safe = max(sl_ai, live * 0.975)
            elif act == "SHORT" and (tp_ai < live < sl_ai) and ((live - tp_ai) / live >= 0.0025):
                sl_safe = min(sl_ai, live * 1.025)
            else:
                print(f"[SKIP-LOGIC] {sym} jarak TP/SL AI tidak memenuhi syarat bersih di atas fee.")
                continue

            qty = float(ex.amount_to_precision(sym, notional / live))
            ex.create_order(sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sl_set, tp_set = pasang_bracket(sym, act.lower(), qty, sl_safe, tp_ai)
            log(f"AI ENTRY [{mode}] {act} {sym} Qty:{qty} @ {live} | SL:{sl_set} | TP:{tp_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
