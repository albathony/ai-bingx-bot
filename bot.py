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
    'rateLimit': 600,
    'options': {'defaultType': 'swap'}
})
ai = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
WIB = timezone(timedelta(hours=7))

CFG = {
    "BTC/USDT:USDT":      [5, 0.005, 0.015, 0.0030],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.022, 0.0055]
}

def aman_api(fn, *args, **kwargs):
    for coba, jeda in enumerate([2, 5, 10], 1):
        try:
            time.sleep(0.5)
            return fn(*args, **kwargs)
        except Exception as e:
            if coba == 3:
                raise e
            print(f"[RETRY-{coba}] BingX sibuk ({e}), tunggu {jeda}d...")
            time.sleep(jeda)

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

def cek_riwayat_tertutup(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=3)
        sudah = open("laporan_mingguan.txt", encoding="utf-8").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            ts_ms = int(t.get('timestamp') or 0)
            if pnl != 0 and tid not in sudah:
                status = "TP HIT SERVER" if pnl > 0 else "SL HIT SERVER"
                log(f"{status} [{sym}] ID:{tid} | PnL Bersih: {pnl:+.4f} USDT")
                sudah += tid
            if pnl < 0 and (time.time() * 1000 - ts_ms) < (25 * 60 * 1000):
                return True
    except Exception:
        pass
    return False

def ambil_berita_terbaru():
    hasil = []
    for url in ("https://cointelegraph.com/rss", "https://www.coindesk.com/arc/outboundfeeds/rss/"):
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
    return {"act": "WAIT", "mode": "STANDBY", "sl": 0, "tp": 0, "r": "Server AI padat"}

def get_orders_aktif(sym):
    sl, tp, ada = 0.0, 0.0, False
    try:
        orders = aman_api(ex.fetch_open_orders, sym)
        ada = len(orders) > 0
        for o in orders:
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            otype = str(o.get('type') or o.get('info', {}).get('type') or '').upper()
            if 'TAKE_PROFIT' in otype and sp > 0:
                tp = sp
            elif sp > 0:
                sl = sp
    except Exception:
        pass
    return sl, tp, ada

def set_bracket(sym, side, qty, sl_pr, tp_pr):
    try:
        aman_api(ex.cancel_all_orders, sym)
    except Exception:
        pass
    close_side = 'sell' if side == 'long' else 'buy'
    sl_sp, tp_sp = 0.0, 0.0
    if sl_pr > 0:
        sl_sp = float(ex.price_to_precision(sym, sl_pr))
        aman_api(ex.create_order, sym, 'STOP_MARKET', close_side, qty, None, {'stopPrice': sl_sp, 'positionSide': side.upper()})
    if tp_pr > 0:
        tp_sp = float(ex.price_to_precision(sym, tp_pr))
        aman_api(ex.create_order, sym, 'TAKE_PROFIT_MARKET', close_side, qty, None, {'stopPrice': tp_sp, 'positionSide': side.upper()})
    return sl_sp, tp_sp

def run():
    all_pos = aman_api(ex.fetch_positions, list(CFG.keys()))
    pos_list = [p for p in all_pos if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free, total = float(bal['free']), float(bal['total'])

    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, max_sl, _ = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl, cur_tp, _ = get_orders_aktif(sym)

        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl, cur_tp = set_bracket(sym, side, qty, sl_wajib, cur_tp)

        prompt = (
            f"Kamu AI Quant Trader 2-Mode {sym} ({lev}x). Fee BingX pulang-pergi = 0.10% harga ({0.10*lev:.2f}% ROI). "
            f"Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL: {cur_sl} | TP: {cur_tp}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Tugasmu mengawal posisi saat bot tidur antar-menit:\n"
            f"- 'CLOSE': Jika struktur tren patah / berita buruk ekstrem / momentum berbalik kuat (pastikan profit bersih > 0.10% fee jika hijau).\n"
            f"- 'UPDATE': Jika ingin menggeser SL (misal geser ke Break-Even di atas fee {entry*1.0018 if side=='long' else entry*0.9982:.6f} saat untung, atau trailing) atau geser TP.\n"
            f"- 'HOLD': Jika SL & TP saat ini sudah optimal menjaga skenario.\n"
            f'Balas JSON: {{"act":"HOLD"/"UPDATE"/"CLOSE", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "sl": angka_sl_baru, "tp": angka_tp_baru, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "HOLD").upper()
        mode = dec.get("mode", "HYBRID").upper()
        n_sl = float(dec.get("sl") or cur_sl)
        n_tp = float(dec.get("tp") or cur_tp)
        rsn = dec.get("r", "-")
        print(f"[AI-GUARD][{mode}] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            try:
                aman_api(ex.cancel_all_orders, sym)
            except Exception:
                pass
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI CLOSE [{mode}] {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif act == "UPDATE" and (n_sl != cur_sl or n_tp != cur_tp):
            if side == 'long':
                n_sl = max(entry * (1 - max_sl), min(live * 0.9985, n_sl))
            else:
                n_sl = min(entry * (1 + max_sl), max(live * 1.0015, n_sl))
            sl_set, tp_set = set_bracket(sym, side, qty, n_sl, n_tp)
            print(f"[UPDATE-BRACKET] {sym} SL:{sl_set} | TP:{tp_set}")
        return

    for sym, (lev, min_sl, max_sl, min_atr) in CFG.items():
        if cek_riwayat_tertutup(sym):
            print(f"[COOLDOWN] {sym} baru kena SL, jeda 25 menit.")
            continue

        _, _, ada_order = get_orders_aktif(sym)
        if ada_order:
            try:
                aman_api(ex.cancel_all_orders, sym)
            except Exception:
                pass

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        if atr_15m < min_atr:
            print(f"[SKIP-SIDEWAYS] {sym} pasar sempit (ATR 15m: {atr_15m*100:.2f}%).")
            continue

        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])

        prompt = (
            f"Kamu AI Quant Trader 2-Mode {sym} ({lev}x). Fee BingX pulang-pergi = 0.10% harga. "
            f"Harga Live: {live} | ATR 15m: {atr_15m*100:.2f}%. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Pilih mode otomatis sesuai struktur pasar:\n"
            f"1. 'TREND_HUNTER': Jika 1h & 2h tren kuat searah. Pasang SL struktural & TP jauh (+2% s/d +8% harga) di resistensi/support besar.\n"
            f"2. 'SNIPER_SCALPER': Jika 1h/2h datar tapi 5m/15m punya ayunan bersih > 0.35% harga (wajib di atas 0.10% fee BingX).\n"
            f"3. 'WAIT': Jika ruang gerak < 0.30% atau sinyal bertabrakan.\n"
            f"Wajib tentukan angka SL (antara {min_sl*100:.2f}% - {max_sl*100:.2f}% dari live) dan TP (minimal 0.30% dari live) untuk dipasang otomatis di server saat bot tidur.\n"
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "sl": angka_sl, "tp": angka_tp, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "SNIPER_SCALPER").upper()
        sl_ai = float(dec.get("sl") or 0)
        tp_ai = float(dec.get("tp") or 0)
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN][{mode}] {sym} @ {live} -> {act} | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and tp_ai > 0 and notional >= 11:
            if act == "LONG":
                sl_final = max(live * (1 - max_sl), min(live * (1 - min_sl), sl_ai))
                tp_final = max(live * 1.0030, tp_ai)
            else:
                sl_final = min(live * (1 + max_sl), max(live * (1 + min_sl), sl_ai))
                tp_final = min(live * 0.9970, tp_ai)

            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            qty = float(ex.amount_to_precision(sym, notional / live))
            aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
            sl_set, tp_set = set_bracket(sym, act.lower(), qty, sl_final, tp_final)
            log(f"AI ENTRY [{mode}] {act} {sym} Qty:{qty} @ {live} | SL:{sl_set} | TP:{tp_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
