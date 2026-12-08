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

STATE_FILE = "bot_state.json"
LOG_FILE = "laporan_mingguan.txt"
MODAL_PCT = 0.35
FEE_BUFFER = 0.0012

# Format: [Leverage, Min_SL_Pct, Max_SL_Pct, SR_Buffer_Pct, Vol_Mult, ATR_News_Mult]
CFG = {
    "BTC/USDT:USDT":      [5, 0.008, 0.025, 0.0010, 1.15, 2.2],
    "1000PEPE/USDT:USDT": [4, 0.012, 0.035, 0.0018, 1.25, 3.0]
}

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "active_sym": None,
        "side": None,
        "entry_price": 0.0,
        "tp_target": 0.0,
        "sl_price": 0.0,
        "tp_extended": False,
        "last_tp_candle_ts": 0,
        "last_tp_time": 0,
        "last_tp_level": 0.0,
        "last_tp_side": None,
        "reentry_done_candle_ts": 0,
        "locked_candle_ts": 0,
        "last_evaluated_candle": {}
    }

def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)

def log(msg):
    txt = f"[{datetime.now(WIB).strftime('%d/%m %H:%M WIB')}] {msg}"
    print(txt)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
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
            time.sleep(2.0 * (i + 1))

def cek_jadwal_berita_makro():
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        raw = urllib.request.urlopen(req, timeout=6).read().decode('utf-8')
        events = json.loads(raw)
        now_utc = datetime.now(timezone.utc)
        for ev in events:
            if ev.get("impact") == "High" and ev.get("country") == "USD":
                ev_dt = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
                selisih_menit = abs((now_utc - ev_dt).total_seconds()) / 60.0
                if selisih_menit <= 30:
                    return True, f"{ev.get('title')} (Jarak {int(selisih_menit)} menit)"
    except Exception:
        pass
    return False, ""

def ambil_breaking_news_kripto():
    url = "https://news.google.com/rss/search?q=Bitcoin+OR+Crypto+OR+Fed+rate+when:1d&hl=en-US&gl=US&ceid=US:en"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        xml_data = urllib.request.urlopen(req, timeout=6).read()
        root = ET.fromstring(xml_data)
        judul = [item.find('title').text.strip() for item in root.findall('.//item')[:5] if item.find('title') is not None]
        return " | ".join(judul) if judul else "Tidak ada headline mendadak"
    except Exception:
        return "Feed berita sedang tidak terjangkau"

def get_df(sym, tf, limit=80):
    ohlcv = aman_api(ex.fetch_ohlcv, sym, tf, limit=limit)
    df = pd.DataFrame(ohlcv, columns=['ts', 'o', 'h', 'l', 'c', 'v'])
    df['ema20'] = df['c'].ewm(span=20, adjust=False).mean()
    df['ema50'] = df['c'].ewm(span=50, adjust=False).mean()
    
    for p in (6, 12, 24):
        d = df['c'].diff()
        gain = d.where(d > 0, 0).ewm(alpha=1/p, adjust=False).mean()
        loss = (-d.where(d < 0, 0)).ewm(alpha=1/p, adjust=False).mean().replace(0, np.nan)
        df[f'r{p}'] = 100 - (100 / (1 + gain / loss))
        
    df['vol_ma20'] = df['v'].rolling(window=20).mean()
    df['vol_ratio'] = df['v'] / df['vol_ma20'].replace(0, np.nan)
    
    tr = pd.concat([
        df['h'] - df['l'],
        (df['h'] - df['c'].shift()).abs(),
        (df['l'] - df['c'].shift()).abs()
    ], axis=1).max(axis=1)
    df['atr'] = tr.rolling(window=14).mean()
    return df

def get_sr_levels(df):
    closed_df = df.iloc[:-1]
    near_sup = float(closed_df['l'].tail(15).min())
    near_res = float(closed_df['h'].tail(15).max())
    major_sup = float(closed_df['l'].tail(35).min())
    major_res = float(closed_df['h'].tail(35).max())
    return near_sup, near_res, major_sup, major_res

def get_mark_price(sym):
    ticker = aman_api(ex.fetch_ticker, sym)
    return float(ticker.get('info', {}).get('markPrice') or ticker['last'])

def sapu_bersih_order(sym):
    for p in ({}, {'stop': True}):
        try:
            aman_api(ex.cancel_all_orders, sym, params=p)
        except Exception:
            pass
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            aman_api(ex.cancel_order, o['id'], sym, params={'stop': True})
    except Exception:
        pass

def set_sl_mark(sym, side, qty, pr):
    sapu_bersih_order(sym)
    sp = float(ex.price_to_precision(sym, pr))
    try:
        aman_api(
            ex.create_order, sym, 'STOP_MARKET',
            'sell' if side == 'long' else 'buy',
            qty, None,
            {'stopPrice': sp, 'positionSide': side.upper(), 'workingType': 'MARK_PRICE'}
        )
        return sp
    except Exception as e:
        if "109420" in str(e) or "not exist" in str(e):
            return 0.0
        raise e

def get_active_sl(sym):
    try:
        for o in aman_api(ex.fetch_open_orders, sym, params={'stop': True}):
            sp = float(o.get('stopPrice') or o.get('info', {}).get('stopPrice') or 0)
            if sp > 0:
                return sp
    except Exception:
        pass
    return 0.0

def cek_riwayat_tertutup(sym):
    try:
        trades = aman_api(ex.fetch_my_trades, sym, limit=3)
        sudah = open(LOG_FILE, encoding="utf-8").read() if os.path.exists(LOG_FILE) else ""
        for t in trades:
            tid = str(t.get('id') or t.get('timestamp'))
            info = t.get('info', {})
            pnl = float(info.get('realisedPnl') or info.get('realizedPnl') or info.get('profit') or 0)
            if pnl != 0 and tid not in sudah:
                status = "PROFIT TERKUNCI" if pnl > 0 else "TERKENA STOP-LOSS"
                log(f"{status} [{sym}] ID:{tid} | PnL Bersih: {pnl:+.4f} USDT")
                sudah += tid
    except Exception:
        pass

def buka_posisi_baru(sym, side, lev, live, sl_price, tp_target, st, keterangan):
    bal = aman_api(ex.fetch_balance)['USDT']
    free = float(bal['free'])
    notional = free * MODAL_PCT * lev
    if notional < 11:
        log(f"Saldo free tidak mencukupi untuk notional minimal ({notional:.2f} USDT).")
        return False

    try:
        aman_api(ex.set_margin_mode, 'isolated', sym)
        aman_api(ex.set_leverage, lev, sym, params={"side": "LONG"})
        aman_api(ex.set_leverage, lev, sym, params={"side": "SHORT"})
    except Exception:
        pass

    qty = float(ex.amount_to_precision(sym, notional / live))
    ord_side = 'buy' if side == 'LONG' else 'sell'
    aman_api(ex.create_order, sym, 'market', ord_side, qty, None, {'positionSide': side})
    sl_set = set_sl_mark(sym, side.lower(), qty, sl_price)

    st.update({
        "active_sym": sym,
        "side": side.lower(),
        "entry_price": live,
        "tp_target": tp_target,
        "sl_price": sl_set,
        "tp_extended": False
    })
    save_state(st)
    log(f"OPEN {side} {sym} ({lev}x) | Qty:{qty} @ {live} | TP:{tp_target:.7f} | SL(Mark):{sl_set} | {keterangan}")
    return True

def tanya_ai_skor(sym, lev, side_kandidat, df15, df1h, df2h, near_sup, near_res, tp_target, sl_final, berita):
    prompt = (
        f"Kamu adalah Analis Trading Kripto Profesional untuk {sym} ({lev}x). "
        f"Sinyal matematis kandidat: {side_kandidat} berdasarkan penutupan candle 15m.\n"
        f"HEADLINE BERITA TERKINI: {berita}\n"
        f"DATA 2H (Tren Besar): {df2h.tail(4)[['o','h','l','c','ema20','ema50','r12','r24']].round(6).to_dict('records')}\n"
        f"DATA 1H (Tren Menengah): {df1h.tail(4)[['o','h','l','c','ema20','ema50','r12','r24']].round(6).to_dict('records')}\n"
        f"DATA 15M (4 Candle Terakhir): {df15.iloc[-5:-1][['o','h','l','c','ema50','r6','r12','r24','vol_ratio']].round(6).to_dict('records')}\n"
        f"Level S/R 15m: Support={near_sup:.7f}, Resistance={near_res:.7f} | Target TP={tp_target:.7f} | Batas SL={sl_final:.7f}.\n"
        f"TUGAS:\n"
        f"1. Validasi apakah tren 1H/2H dan sentimen berita mendukung posisi {side_kandidat} ini.\n"
        f"2. Beri skor kualitas peluang (1-100). Beri skor < 70 jika berita sangat berlawanan atau menabrak tembok S/R besar di 1H/2H.\n"
        f"Balas HANYA JSON: {{\"approve\": true/false, \"skor\": 1-100, \"alasan\": \"singkat_jelas\"}}"
    )
    for model_name in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        try:
            res = ai.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1)
            )
            match = re.search(r'\{.*\}', res.text.strip(), re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception:
            time.sleep(1.5)
    return {"approve": False, "skor": 0, "alasan": "Gagal menghubungi AI"}

def run():
    st = load_state()
    for s in CFG.keys():
        cek_riwayat_tertutup(s)

    pos_list = [p for p in aman_api(ex.fetch_positions, list(CFG.keys())) if float(p.get('contracts', 0)) > 0]

    if pos_list:
        p = pos_list[0]
        sym, side, qty, entry = p['symbol'], p['side'], float(p['contracts']), float(p['entryPrice'])
        for k in CFG.keys():
            if k != sym:
                sapu_bersih_order(k)

        lev, min_sl, max_sl, buf_pct, vol_mult, _ = CFG[sym]
        df15 = get_df(sym, "15m")
        live = float(df15.iloc[-1]['c'])
        mark = get_mark_price(sym)
        curr_candle = df15.iloc[-1]
        curr_candle_ts = int(curr_candle['ts'])
        _, _, major_sup, major_res = get_sr_levels(df15)

        if st["active_sym"] != sym:
            st["active_sym"] = sym
            st["side"] = side
            st["entry_price"] = entry
            st["tp_target"] = major_res if side == 'long' else major_sup

        cur_sl = get_active_sl(sym)
        if cur_sl == 0:
            sl_wajib = entry * (1 - max_sl) if side == 'long' else entry * (1 + max_sl)
            cur_sl = set_sl_mark(sym, side, qty, sl_wajib)
            st["sl_price"] = cur_sl

        tp_target = st["tp_target"]
        tp_tercapai = (side == 'long' and mark >= tp_target) or (side == 'short' and mark <= tp_target)

        if tp_tercapai:
            vol_deras = float(curr_candle['vol_ratio']) >= vol_mult
            if side == 'long':
                pantulan_dari_puncak = (float(curr_candle['h']) - live) / live
                menerobos_lancar = vol_deras and (pantulan_dari_puncak < 0.0015) and not st["tp_extended"]
            else:
                pantulan_dari_dasar = (live - float(curr_candle['l'])) / live
                menerobos_lancar = vol_deras and (pantulan_dari_dasar < 0.0015) and not st["tp_extended"]

            if menerobos_lancar:
                sl_baru = tp_target * (1 - 0.0005) if side == 'long' else tp_target * (1 + 0.0005)
                res_sl = set_sl_mark(sym, side, qty, sl_baru)
                jarak_ekstensi = abs(tp_target - entry) * 0.75
                tp_baru = (tp_target + jarak_ekstensi) if side == 'long' else (tp_target - jarak_ekstensi)
                st.update({
                    "sl_price": res_sl,
                    "tp_target": tp_baru,
                    "tp_extended": True
                })
                save_state(st)
                log(f"SMART TP EXTENSION [{sym}] Menerobos {tp_target:.7f} tanpa jeda! SL digeser ke {res_sl} | Target baru: {tp_baru:.7f}")
                return
            else:
                sapu_bersih_order(sym)
                aman_api(ex.create_order, sym, 'market', 'sell' if side == 'long' else 'buy', qty, None, {'positionSide': side.upper()})
                pnl_pct = ((live - entry) / entry if side == 'long' else (entry - live) / entry) * 100
                log(f"TP 100% TERKUNCI [{sym}] {side.upper()} @ {live} (PnL: {pnl_pct:+.2f}%)")
                st.update({
                    "active_sym": None,
                    "side": None,
                    "last_tp_candle_ts": curr_candle_ts,
                    "last_tp_time": int(time.time()),
                    "last_tp_level": tp_target,
                    "last_tp_side": side
                })
                save_state(st)
                return

        save_state(st)
        return

    if st["active_sym"] is not None:
        sym_lama = st["active_sym"]
        sapu_bersih_order(sym_lama)
        df_cek = get_df(sym_lama, "15m", limit=10)
        st["locked_candle_ts"] = int(df_cek.iloc[-1]['ts'])
        st["active_sym"] = None
        st["side"] = None
        save_state(st)
        log(f"ANTI-WHIPSAW LOCK aktif untuk {sym_lama} hingga candle 15m berganti.")

    ada_news, info_news = cek_jadwal_berita_makro()
    if ada_news:
        log(f"CIRCUIT BREAKER NEWS AKTIF: {info_news}. Bot menahan entri baru.")
        return

    if st["last_tp_level"] > 0 and st["last_tp_side"] in ("long", "short"):
        for k in CFG.keys():
            df_re = get_df(k, "15m", limit=30)
            curr_ts = int(df_re.iloc[-1]['ts'])
            if curr_ts == st["last_tp_candle_ts"] and st["reentry_done_candle_ts"] != curr_ts and st["locked_candle_ts"] != curr_ts:
                if (time.time() - st["last_tp_time"]) >= 60:
                    lev, min_sl, max_sl, buf_pct, vol_mult, _ = CFG[k]
                    live_re = float(df_re.iloc[-1]['c'])
                    vol_rat_re = float(df_re.iloc[-1]['vol_ratio'])
                    lvl = st["last_tp_level"]
                    s_re = st["last_tp_side"]

                    tembus_long = (s_re == "long") and (live_re >= lvl * (1 + buf_pct)) and (vol_rat_re >= vol_mult * 1.15)
                    tembus_short = (s_re == "short") and (live_re <= lvl * (1 - buf_pct)) and (vol_rat_re >= vol_mult * 1.15)

                    if tembus_long or tembus_short:
                        sl_re = lvl * (1 - 0.0015) if s_re == "long" else lvl * (1 + 0.0015)
                        tp_re = live_re * (1 + 0.012) if s_re == "long" else live_re * (1 - 0.012)
                        berhasil = buka_posisi_baru(k, s_re.upper(), lev, live_re, sl_re, tp_re, st, "Intra-Candle Re-Entry (Tembus Lanjutan)")
                        if berhasil:
                            st["reentry_done_candle_ts"] = curr_ts
                            st["last_tp_level"] = 0.0
                            save_state(st)
                            return

    kandidat = []
    berita_terkini = None

    for sym, (lev, min_sl, max_sl, buf_pct, vol_mult, atr_mult) in CFG.items():
        sapu_bersih_order(sym)
        df15 = get_df(sym, "15m", limit=80)
        curr_ts = int(df15.iloc[-1]['ts'])

        if st.get("locked_candle_ts") == curr_ts:
            continue

        c_closed = df15.iloc[-2]
        closed_ts = int(c_closed['ts'])
        if st.get("last_evaluated_candle", {}).get(sym) == closed_ts:
            continue
        st.setdefault("last_evaluated_candle", {})[sym] = closed_ts

        o, h, l, c = float(c_closed['o']), float(c_closed['h']), float(c_closed['l']), float(c_closed['c'])
        ema50 = float(c_closed['ema50'])
        r6, r12, r24 = float(c_closed['r6']), float(c_closed['r12']), float(c_closed['r24'])
        vol_rat = float(c_closed['vol_ratio'])
        atr = float(c_closed['atr'])
        c_range = h - l
        body = abs(c - o)

        if c_range > (atr * atr_mult):
            log(f"SKIP {sym}: Rentang candle ekstrem ({c_range:.7f} > {atr_mult}x ATR).")
            continue

        if c_range == 0 or (body / c_range) < 0.50:
            continue

        if vol_rat < vol_mult:
            continue

        df_hist = df15.iloc[:-2]
        near_sup = float(df_hist['l'].tail(15).min())
        near_res = float(df_hist['h'].tail(15).max())
        major_sup = float(df_hist['l'].tail(35).min())
        major_res = float(df_hist['h'].tail(35).max())

        side_kandidat = None
        sl_final = 0.0
        tp_target = 0.0

        if (c > ema50) and (r12 > 50) and (r24 > 50) and (52 <= r6 <= 75) and (c > o):
            if c >= near_res * (1 + buf_pct):
                side_kandidat = "LONG"
                sl_raw = near_res * (1 - buf_pct)
                sl_final = max(c * (1 - max_sl), min(c * (1 - min_sl), sl_raw))
                tp_target = major_res if major_res > c * 1.005 else c + ((c - sl_final) * 1.8)

        elif (c < ema50) and (r12 < 50) and (r24 < 50) and (25 <= r6 <= 48) and (c < o):
            if c <= near_sup * (1 - buf_pct):
                side_kandidat = "SHORT"
                sl_raw = near_sup * (1 + buf_pct)
                sl_final = min(c * (1 + max_sl), max(c * (1 + min_sl), sl_raw))
                tp_target = major_sup if major_sup < c * 0.995 else c - ((sl_final - c) * 1.8)

        if not side_kandidat:
            continue

        risk_pct = abs(c - sl_final) / c
        reward_pct = abs(tp_target - c) / c
        if reward_pct < (risk_pct * 1.3) or reward_pct < (FEE_BUFFER * 3):
            log(f"SKIP {sym} {side_kandidat}: Filter Anti-FOMO (Ruang profit {reward_pct*100:.2f}% terlalu sempit).")
            continue

        if berita_terkini is None:
            berita_terkini = ambil_breaking_news_kripto()

        df1h, df2h = get_df(sym, "1h", limit=50), get_df(sym, "2h", limit=50)
        ai_res = tanya_ai_skor(sym, lev, side_kandidat, df15, df1h, df2h, near_sup, near_res, tp_target, sl_final, berita_terkini)
        skor_ai = int(ai_res.get("skor", 0))
        approve = bool(ai_res.get("approve", False))
        alasan = ai_res.get("alasan", "-")

        skor_total = (reward_pct * 1000 * 0.40) + (vol_rat * 20 * 0.35) + (skor_ai * 0.25)
        log(f"KANDIDAT {sym} {side_kandidat} | Approve:{approve} | AI:{skor_ai} | TotalSkor:{skor_total:.1f} | {alasan}")

        if approve and skor_ai >= 70:
            kandidat.append({
                "sym": sym, "lev": lev, "side": side_kandidat,
                "live": float(df15.iloc[-1]['c']), "sl": sl_final,
                "tp": tp_target, "skor": skor_total, "alasan": alasan
            })

    save_state(st)

    if kandidat:
        terbaik = max(kandidat, key=lambda x: x["skor"])
        buka_posisi_baru(
            terbaik["sym"], terbaik["side"], terbaik["lev"],
            terbaik["live"], terbaik["sl"], terbaik["tp"],
            st, f"Skor:{terbaik['skor']:.1f} | {terbaik['alasan']}"
        )

if __name__ == "__main__":
    run()
