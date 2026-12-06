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
    "BTC/USDT:USDT":      [5, 0.005, 0.0085, 0.0035],
    "1000PEPE/USDT:USDT": [4, 0.008, 0.0120, 0.0060]
}

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open("laporan_mingguan.txt", "a", encoding="utf-8") as f:
        f.write(txt + "\n")

def aman_api(fn, *args, **kwargs):
    for i in range(4):
        try:
            time.sleep(0.45)
            return fn(*args, **kwargs)
        except Exception as e:
            err = str(e)
            if "100410" in err or "429" in err or "timeout" in err.lower():
                jeda = (i + 1) * 2.5
                print(f"[RATE-LIMIT] BingX sibuk, tunggu {jeda}s...")
                time.sleep(jeda)
            else:
                raise e
    return None

def sapu_bersih_order(sym):
    for p_opt in ({}, {'stop': True}):
        try:
            orders = aman_api(ex.fetch_open_orders, sym, params=p_opt) or []
            for o in orders:
                oid = o.get('id')
                if oid:
                    aman_api(ex.cancel_order, oid, sym, params=p_opt)
        except Exception:
            pass
    try:
        aman_api(ex.cancel_all_orders, sym)
        aman_api(ex.cancel_all_orders, sym, params={'stop': True})
    except Exception:
        pass

def get_active_sl(sym):
    for p_opt in ({'stop': True}, {}):
        try:
            orders = aman_api(ex.fetch_open_orders, sym, params=p_opt) or []
            for o in orders:
                sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
                if sp > 0:
                    return sp
        except Exception:
            pass
    return 0.0

def set_trailing_sl(sym, side, qty, pr):
    sapu_bersih_order(sym)
    sp = float(ex.price_to_precision(sym, pr))
    aman_api(
        ex.create_order,
        sym,
        'STOP_MARKET',
        'sell' if side == 'long' else 'buy',
        qty,
        None,
        {'stopPrice': sp, 'positionSide': side.upper()}
    )
    return sp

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
        trades = aman_api(ex.fetch_my_trades, sym, limit=3) or []
        sudah = open("laporan_mingguan.txt", encoding="utf-8").read() if os.path.exists("laporan_mingguan.txt") else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            ts_ms = int(t.get('timestamp') or 0)
            if pnl != 0 and tid not in sudah:
                status = "PROFIT SERVER" if pnl > 0 else "SL HIT SERVER"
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
            judul = [item.find('title').text.strip() for item in root.findall('.//item')[:4] if item.find('title') is not None]
            hasil.extend(judul)
        except Exception:
            continue
    return " | ".join(hasil[:6]) if hasil else "Tidak ada berita baru diambil"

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
    return {"act": "WAIT", "mode": "STANDBY", "sl": 0, "r": "Server AI padat"}

def run():
    all_pos = aman_api(ex.fetch_positions, list(CFG.keys())) or []
    pos_list = [p for p in all_pos if float(p.get('contracts', 0)) > 0]
    bal = aman_api(ex.fetch_balance)['USDT']
    free = float(bal['free'])

    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        lev, min_sl, max_sl, _ = CFG[sym]
        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
        roi_pct = pnl_pct * lev
        cur_sl = get_active_sl(sym)

        if cur_sl == 0 or (side == 'long' and cur_sl < entry * (1 - max_sl)) or (side == 'short' and cur_sl > entry * (1 + max_sl)):
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_trailing_sl(sym, side, qty, sl_wajib)
            print(f"[FIX-SL] {sym} SL tunggal dipasang: {cur_sl}")

        if 0.25 <= pnl_pct < 0.55:
            if side == 'long':
                be_sl = entry * 1.0015
                if be_sl > cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, be_sl)
                    print(f"[BREAK-EVEN] {sym} ROI {roi_pct:+.2f}% -> SL geser ke {cur_sl}")
            else:
                be_sl = entry * 0.9985
                if cur_sl == 0 or be_sl < cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, be_sl)
                    print(f"[BREAK-EVEN] {sym} ROI {roi_pct:+.2f}% -> SL geser ke {cur_sl}")
        elif pnl_pct >= 0.55:
            if side == 'long':
                trail_sl = max(entry * 1.0030, live * (1 - 0.0032))
                if trail_sl > cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, trail_sl)
                    print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL naik ke {cur_sl}")
            else:
                trail_sl = min(entry * 0.9970, live * (1 + 0.0032))
                if cur_sl == 0 or trail_sl < cur_sl:
                    cur_sl = set_trailing_sl(sym, side, qty, trail_sl)
                    print(f"[TRAILING-BOT] {sym} ROI {roi_pct:+.2f}% -> SL turun ke {cur_sl}")

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x). Gunakan TRAILING PROFIT MURNI tanpa batas TP atas! "
            f"Biaya BingX: 0.10% pulang-pergi. Posisi: {side.upper()} | Entry: {entry} | Live: {live} | PnL Harga: {pnl_pct:+.2f}% (ROI: {roi_pct:+.2f}%) | SL Trailing Aktif: {cur_sl}. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Putuskan tindakan LIVE: "
            f"- 'TRAIL_SL': Jika posisi untung dan ingin menggeser SL lebih ketat di bawah swing low (Long) atau atas swing high (Short) untuk kunci profit. "
            f"- 'CLOSE': Jika PnL Harga >= +0.50% DAN muncul penolakan ekstrem/berita buruk, ATAU jika struktur tren patah total. "
            f"- 'HOLD': Jika tren 1h/2h masih jalan kuat dan SL Trailing sudah mengamankan posisi. "
            f'Balas JSON: {{"act":"HOLD"/"TRAIL_SL"/"CLOSE", "sl": angka_sl_baru_atau_0, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act, n_sl, rsn = dec.get("act", "HOLD").upper(), float(dec.get("sl", 0)), dec.get("r", "-")
        print(f"[AI-TRAIL] {sym} (ROI {roi_pct:+.2f}%) -> {act} | {rsn}")

        if act == "CLOSE":
            sapu_bersih_order(sym)
            aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
            log(f"AI TRAILING PANEN {side.upper()} {sym} @ {live} (ROI {roi_pct:+.2f}%) | {rsn}")
        elif act == "TRAIL_SL" and n_sl > 0:
            if (side == 'long' and n_sl > cur_sl and n_sl < live * 0.9985) or                (side == 'short' and (cur_sl == 0 or n_sl < cur_sl) and n_sl > live * 1.0015):
                sl_set = set_trailing_sl(sym, side, qty, n_sl)
                print(f"[AI-SL-UPDATE] {sym} SL tunggal digeser AI ke {sl_set}")
        return

    for sym, (lev, min_sl, max_sl, min_atr) in CFG.items():
        sapu_bersih_order(sym)
        if cek_riwayat_tertutup(sym):
            print(f"[COOLDOWN] {sym} baru kena SL, istirahat 25 menit.")
            continue

        df5, df15 = get_df(sym, "5m"), get_df(sym, "15m")
        atr_15m = float(df15.iloc[-1]['atr_pct'])
        if atr_15m < min_atr:
            print(f"[SKIP-SIDEWAYS] {sym} pasar sempit (ATR 15m: {atr_15m*100:.2f}%).")
            continue

        df1h, df2h = get_df(sym, "1h"), get_df(sym, "2h")
        live = float(df5.iloc[-1]['c'])
        r6_5m = float(df5.iloc[-1]['r6'])
        r6_1h = float(df1h.iloc[-1]['r6'])

        if (38 <= r6_5m <= 62) and (35 <= r6_1h <= 65):
            print(f"[SKIP-NETRAL] {sym} @ {live} | RSI6(5m):{r6_5m:.1f} | RSI6(1h):{r6_1h:.1f}")
            continue

        prompt = (
            f"Kamu Whale Quant Trader {sym} ({lev}x) dengan 2 Mode & Trailing Profit Murni (tanpa batas TP statis). "
            f"Biaya BingX: 0.10% (Market) atau 0.04% (Limit). Jangan masuk jika ruang gerak bersih < 0.30%! "
            f"Harga Live: {live} | ATR 15m: {atr_15m*100:.2f}%. "
            f"5m: {df5.tail(6)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"15m: {df15.tail(4)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')} | "
            f"1h: {df1h.tail(4)[['o','h','l','c','v','r6','r12','r24']].round(6).to_dict('records')} | "
            f"2h: {df2h.tail(3)[['o','h','l','c','v','r6','r12']].round(6).to_dict('records')}. "
            f"Pilih mode: 'TREND_HUNTER' (tren 1h/2h kuat) atau 'SNIPER_SCALPER' (ayunan 5m/15m lebar >0.35%). "
            f"Tentukan titik batal SL ketat antara {min_sl*100:.2f}% hingga {max_sl*100:.2f}% dari harga live. "
            f'Balas JSON: {{"act":"LONG"/"SHORT"/"WAIT", "mode":"TREND_HUNTER"/"SNIPER_SCALPER", "sl": angka_sl, "r":"alasan singkat"}}'
        )
        dec = tanya_ai(prompt)
        act = dec.get("act", "WAIT").upper()
        mode = dec.get("mode", "SNIPER_SCALPER").upper()
        sl_ai = float(dec.get("sl", 0))
        rsn = dec.get("r", "-")
        print(f"[AI-SCAN] {sym} [{mode}] @ {live} -> {act} | {rsn}")

        notional = free * 0.35 * lev
        if act in ["LONG", "SHORT"] and sl_ai > 0 and notional >= 11:
            try:
                aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
                aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
            except Exception:
                pass

            if act == "LONG":
                sl_final = max(live * (1 - max_sl), min(live * (1 - min_sl), sl_ai))
                use_limit = r6_5m > 65
                entry_pr = float(ex.price_to_precision(sym, live * 0.9982)) if use_limit else live
            else:
                sl_final = min(live * (1 + max_sl), max(live * (1 + min_sl), sl_ai))
                use_limit = r6_5m < 35
                entry_pr = float(ex.price_to_precision(sym, live * 1.0018)) if use_limit else live

            qty = float(ex.amount_to_precision(sym, notional / entry_pr))
            if use_limit:
                aman_api(ex.create_order, sym, 'limit', 'buy' if act == 'LONG' else 'sell', qty, entry_pr, {'positionSide': act})
                log(f"AI LIMIT ENTRY [{mode}] {act} {sym} Qty:{qty} @ {entry_pr} (Diskon Pullback) | {rsn}")
            else:
                aman_api(ex.create_order, sym, 'market', 'buy' if act == 'LONG' else 'sell', qty, None, {'positionSide': act})
                sl_set = set_trailing_sl(sym, act.lower(), qty, sl_final)
                log(f"AI ENTRY [{mode}] {act} {sym} Qty:{qty} @ {live} | SL Tunggal:{sl_set} | {rsn}")
            return

if __name__ == "__main__":
    run()
