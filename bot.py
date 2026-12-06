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
    "BTC/USDT:USDT":      [5, 0.005, 0.015, 0.0025],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.020, 0.0045]
}

def aman_api(func, *args, **kwargs):
    for percobaan in range(4):
        try:
            time.sleep(0.45)
            return func(*args, **kwargs)
        except Exception as e:
            err_msg = str(e)
            if "100410" in err_msg or "rate" in err_msg.lower() or "timeout" in err_msg.lower():
                jeda = (percobaan + 1) * 3
                print(f"[API-LIMIT] BingX sibuk, jeda {jeda} detik...")
                time.sleep(jeda)
            else:
                raise e
    return func(*args, **kwargs)

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def get_df(sym, tf):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=40)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    for p in (6, 12, 24):
        d = df['c'].diff()
        df[f'r{p}'] = 100 - (100 / (1 + d.where(d > 0, 0).ewm(alpha=1/p).mean() / (-d.where(d < 0, 0)).ewm(alpha=1/p).mean().replace(0, np.nan)))
    tr = pd.concat([df['h'] - df['l'], (df['h'] - df['c'].shift()).abs(), (df['l'] - df['c'].shift()).abs()], axis=1).max(axis=1)
    df['atr_pct'] = tr.rolling(14).mean() / df['c']
    return df

def ambil_berita_terbaru():
    hasil_berita = []
    sumber_rss = [
        "https://cointelegraph.com/rss",
        "https://www.coindesk.com/arc/outboundfeeds/rss/"
    ]
    for url in sumber_rss:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_data = urllib.request.urlopen(req, timeout=5).read()
            root = ET.fromstring(xml_data)
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:4] if item.find('title') is not None]
            hasil_berita.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil_berita[:6]) if hasil_berita else "Tidak ada berita baru diambil"

def tanya_ai(prompt):
    berita = ambil_berita_terbaru()
    prompt_lengkap = f"RADAR BERITA KRIPTO TERBARU: {berita}\n\n{prompt}"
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
    return {"act": "WAIT", "mode": "STANDBY", "sl": 0, "tp": 0, "r": "Server AI padat"}

def cek_riwayat_tertutup(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=4)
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

def get_bracket_orders(sym):
    sl_val, tp_val = 0.0, 0.0
    try:
        orders = aman_api(ex.fetch_open_orders, sym)
        for o in orders:
            otype = str(o.get('type') or o.get('info', {}).get('type') or '').upper()
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                if 'TAKE_PROFIT' in otype:
                    tp_val = sp
                elif 'STOP' in otype:
                    sl_val = sp
    except Exception:
        pass
    return sl_val, tp_val

def pasang_bracket(sym, side, qty, sl_pr, tp_pr):
    try:
        open_ord = aman_api(ex.fetch_open_orders, sym)
        if open_ord:
            aman_api(ex.cancel_all_orders, sym)
    except Exception:
        pass
    close_side = 'sell' if side == 'long' else 'buy'
    sl_set, tp_set = 0.0, 0.0
    if sl_pr > 0:
        sl_set = float(ex.price_to_precision(sym, sl_pr))
        aman_api(ex.create_order, sym, 'STOP_MARKET', close_side, qty, None, {'stopPrice': sl_set, 'positionSide': side.upper()})
    if tp_pr > 0:
        tp_set = float(ex.price_to_precision(sym, tp_pr))
        aman_api(ex.create_order, sym, 'TAKE_PROFIT_MARKET', close_side, qty, None, {'stopPrice': tp_set, 'positionSide': side.upper()})
    return sl_set, tp_set

def run():
    pos_all = aman_api(ex.fetch_positions, list(CFG.keys()))
    pos_list = [p for p in pos_all if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free, total = float(bal['free']), float(bal['total'])

    # 1. KELOLA POSISI AKTIF (MENGAWAL TREND HUNTER / SNIPER SCALPER)
    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, max_sl, _ = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl, cur_tp = get_bracket_orders(sym)

        # Pengaman wajib jika SL belum terpasang saat posisi terbuka (misal baru terjemput Limit Order)
        if cur_sl == 0:
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            tp_wajib = entry * (1 + 0.015) if side == 'long' else entry * (1 - 0.015)
            cur_sl, cur_tp = pasang_bracket(sym, side, qty, sl_wajib, tp_wajib)
            print(f"[AUTO-BRACKET] Pasang SL:{cur_sl} & TP:{cur_tp} otomatis untuk posisi baru.")

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x) dengan 2 Mode: TREND_HUNTER (tahan tren besar 1h/2h) & SNIPER_SCALPER (panen cepat). "
            f"Biaya fee BingX 0.10% pulang-pergi (0.04% jika limit). "
            f"Posisi Aktif: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL: {cur_sl} | TP: {cur_tp}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Evaluasi posisi saat ini dan pilih tindakan terbaik: "
            f"- 'TRAIL_SL': Jika harga sudah untung > +0.30% harga, geser SL untuk mengunci profit (Break-Even di atas fee atau trailing swing 15m/1h) agar tidak berbalik rugi. "
            f"- 'UPDATE_TP': Jika tren 1h/2h meledak kuat, perpanjang target TP lebih jauh. "
            f"- 'CLOSE': Jika muncul penolakan ekstrem/berita buruk atau struktur tren patah. "
            f"- 'HOLD': Jika posisi dan bracket SL/TP sudah optimal. "
            f"Balas JSON: act (HOLD/TRAIL_SL/UPDATE_TP/CLOSE), sl (angka_sl_baru_atau_0), tp (angka_tp_baru_atau_0), r (alasan singkat)"
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "HOLD").upper()
        n_sl = float(dec.get("sl", 0))
        n_tp = float(dec.get("tp", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-MANAGE] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            try:
                aman_api(ex.cancel_all_orders, sym)
            except Exception:
                pass
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI EXIT {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif act in ["TRAIL_SL", "UPDATE_TP"]:
            sl_final = cur_sl
            tp_final = cur_tp
            if n_sl > 0:
                if (side == 'long' and n_sl > cur_sl and n_sl < live) or (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live):
                    sl_final = n_sl
            if n_tp > 0:
                if (side == 'long' and n_tp > live) or (side == 'short' and n_tp < live):
                    tp_final = n_tp
            if sl_final != cur_sl or tp_final != cur_tp:
                s_set, t_set = pasang_bracket(sym, side, qty, sl_final, tp_final)
                log(f"AI BRACKET UPDATE {side.upper()} {sym} | SL:{s_set} | TP:{t_set} | {rsn}")
        return

    # 2. POSISI KOSONG: AUDIT RIWAYAT SERVER, BERSIHKAN LIMIT LAMA, DAN SCAN 2 MODE
    for sym, (lev, min_sl, max_sl, min_atr) in CFG.items():
        cek_riwayat_tertutup(sym)
        try:
            open_ord = aman_api(ex.fetch_open_orders, sym)
            if open_ord:
                aman_api(ex.cancel_all_orders, sym)
                print(f"[CLEAN-ORDER] Membatalkan {len(open_ord)} order limit lama pada {sym}.")
        except Exception:
            pass

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        if atr_15m < min_atr:
            print(f"[SKIP-SIDEWAYS] {sym} pasar sempit (ATR 15m: {atr_15m*100:.2f}% < {min_atr*100:.2f}%).")
            continue

        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        r6_5m = float(df5.iloc[-1]['r6'])

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x) dengan 2 MODE: "
            f"1) 'TREND_HUNTER': Aktif jika tren 1h & 2h searah kuat. Target TP jauh (+1.5% s/d +6% harga) untuk long profit. "
            f"2) 'SNIPER_SCALPER': Aktif jika 1h/2h datar tapi 5m/15m punya ruang ayunan bersih > +0.35% harga di atas fee BingX (0.10%). "
            f"Harga Live: {live} | ATR 15m: {atr_15m*100:.2f}% | RSI6(5m): {r6_5m:.1f}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Tentukan strategi terbaik: pilih mode (TREND_HUNTER/SNIPER_SCALPER/STANDBY), aksi (LONG/SHORT/WAIT), harga SL (titik batal struktur), dan harga TP (target panen di atas fee). "
            f"Balas JSON: mode, act, sl (angka), tp (angka), r (alasan singkat)"
        )
        dec = tanya_ai(prompt)
        mode = dec.get("mode", "STANDBY").upper()
        act = dec.get("act", "WAIT").upper()
        sl_ai = float(dec.get("sl", 0))
        tp_ai = float(dec.get("tp", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN][{mode}] {sym} @ {live} -> {act} | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and tp_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            # SMART LIMIT ENTRY: Jika RSI 5m sudah tinggi/rendah, pasang Limit koreksi -0.20% agar tidak beli di pucuk
            use_limit = False
            entry_pr = live
            if act == "LONG" and r6_5m > 65:
                use_limit = True
                entry_pr = float(ex.price_to_precision(sym, live * 0.9980))
            elif act == "SHORT" and r6_5m < 35:
                use_limit = True
                entry_pr = float(ex.price_to_precision(sym, live * 1.0020))

            if act == "LONG":
                sl_final = max(entry_pr * (1 - max_sl), min(entry_pr * (1 - min_sl), sl_ai))
                tp_final = max(entry_pr * 1.0035, tp_ai)
            else:
                sl_final = min(entry_pr * (1 + max_sl), max(entry_pr * (1 + min_sl), sl_ai))
                tp_final = min(entry_pr * 0.9965, tp_ai)

            qty = float(ex.amount_to_precision(sym, notional / entry_pr))
            order_side = 'buy' if act == 'LONG' else 'sell'

            if use_limit:
                aman_api(ex.create_order, sym, 'limit', order_side, qty, entry_pr, {'positionSide': act})
                log(f"AI LIMIT ENTRY [{mode}] {act} {sym} Qty:{qty} @ {entry_pr} (Live:{live}) | Target SL:{sl_final} TP:{tp_final} | {rsn}")
            else:
                aman_api(ex.create_order, sym, 'market', order_side, qty, None, {'positionSide': act})
                s_set, t_set = pasang_bracket(sym, act.lower(), qty, sl_final, tp_final)
                log(f"AI ENTRY [{mode}] {act} {sym} Qty:{qty} @ {live} | SL:{s_set} | TP:{t_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
