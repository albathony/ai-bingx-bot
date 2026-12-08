import os
import time
import hmac
import hashlib
import json
import urllib.parse
from datetime import datetime, timezone
import requests

API_KEY = os.environ.get("BINGX_API_KEY", "")
SECRET_KEY = os.environ.get("BINGX_SECRET_KEY", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

BASE_URL = "https://open-api.bingx.com"
STATE_FILE = "bot_state.json"
REPORT_FILE = "laporan_mingguan.txt"

SYMBOLS = ["BTC-USDT", "1000PEPE-USDT"]
LEVERAGE_MAP = {
    "BTC-USDT": 5,
    "1000PEPE-USDT": 4,
}
MARGIN_MODE = "ISOLATED"

RISK_PER_TRADE = 0.25
MAX_OPEN_POSITIONS = 2
DAILY_LOSS_LIMIT_PCT = 0.0

ROUND_TRIP_FEE_PCT = 0.0010
MIN_NET_PROFIT_PCT = 0.0025
MIN_TOTAL_MOVE_PCT = ROUND_TRIP_FEE_PCT + MIN_NET_PROFIT_PCT

MIDWAY_PROGRESS_THRESHOLD = 0.60
STAGE_15_ATR_BUFFER = 0.70

GEMINI_MODEL = "gemini-2.5-flash"


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}", flush=True)


def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        requests.post(url, json=payload, timeout=10)
    except Exception as e:
        log(f"Telegram error: {e}")


def append_weekly_report(entry):
    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        with open(REPORT_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {entry}\n")
    except Exception as e:
        log(f"Report write error: {e}")


def load_state():
    default_state = {
        "positions": {},
        "last_news_check": 0,
        "news_blocked": False,
        "news_reason": "",
    }
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in default_state.items():
            if k not in data:
                data[k] = v
        return data
    except Exception as e:
        log(f"Load state error: {e}")
        return default_state


def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log(f"Save state error: {e}")


def sign_request(params):
    query = "&".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    signature = hmac.new(
        SECRET_KEY.encode("utf-8"),
        query.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{query}&signature={signature}"


def bingx_request(method, path, params=None, signed=True):
    if params is None:
        params = {}
    headers = {"X-BX-APIKEY": API_KEY}
    url = f"{BASE_URL}{path}"
    if signed:
        params["timestamp"] = int(time.time() * 1000)
        signed_query = sign_request(params)
        full_url = f"{url}?{signed_query}"
        if method == "GET":
            resp = requests.get(full_url, headers=headers, timeout=15)
        elif method == "POST":
            resp = requests.post(full_url, headers=headers, timeout=15)
        elif method == "DELETE":
            resp = requests.delete(full_url, headers=headers, timeout=15)
        else:
            raise ValueError(f"Unsupported method: {method}")
    else:
        if method == "GET":
            resp = requests.get(url, params=params, headers=headers, timeout=15)
        else:
            resp = requests.post(url, params=params, headers=headers, timeout=15)
    data = resp.json()
    if data.get("code", -1) != 0:
        raise RuntimeError(f"BingX API error on {path}: {data}")
    return data.get("data")


def get_account_balance():
    data = bingx_request("GET", "/openApi/swap/v2/user/balance")
    balance_info = data.get("balance", data) if isinstance(data, dict) else {}
    if isinstance(balance_info, list):
        for item in balance_info:
            if item.get("asset") == "USDT":
                return float(item.get("availableMargin", item.get("balance", 0)))
        return 0.0
    return float(balance_info.get("availableMargin", balance_info.get("balance", 0)))


def get_open_positions():
    data = bingx_request("GET", "/openApi/swap/v2/user/positions")
    active = {}
    if not data:
        return active
    for pos in data:
        amt = float(pos.get("positionAmt", 0))
        if abs(amt) > 0:
            sym = pos.get("symbol")
            side = pos.get("positionSide", "LONG" if amt > 0 else "SHORT")
            active[sym] = {
                "symbol": sym,
                "side": side,
                "positionAmt": abs(amt),
                "avgPrice": float(pos.get("avgPrice", 0)),
                "unrealizedProfit": float(pos.get("unrealizedProfit", 0)),
                "leverage": int(float(pos.get("leverage", LEVERAGE_MAP.get(sym, 4)))),
                "isolated": bool(pos.get("isolated", True)),
            }
    return active


def get_contract_info(symbol):
    data = bingx_request("GET", "/openApi/swap/v2/quote/contracts", signed=False)
    for item in data:
        if item.get("symbol") == symbol:
            return {
                "size": float(item.get("size", 1)),
                "quantityPrecision": int(item.get("quantityPrecision", 0)),
                "pricePrecision": int(item.get("pricePrecision", 4)),
                "tradeMinQuantity": float(item.get("tradeMinQuantity", 0)),
                "tradeMinUSDT": float(item.get("tradeMinUSDT", 5)),
            }
    raise RuntimeError(f"Contract not found: {symbol}")


def ensure_margin_and_leverage(symbol):
    lev = LEVERAGE_MAP.get(symbol, 4)
    try:
        bingx_request(
            "POST",
            "/openApi/swap/v2/trade/marginType",
            {"symbol": symbol, "marginType": MARGIN_MODE},
        )
    except Exception as e:
        log(f"{symbol} marginType notice: {e}")

    for side in ("LONG", "SHORT"):
        try:
            bingx_request(
                "POST",
                "/openApi/swap/v2/trade/leverage",
                {"symbol": symbol, "side": side, "leverage": lev},
            )
        except Exception as e:
            log(f"{symbol} leverage {side} notice: {e}")


def get_klines(symbol, interval, limit=120):
    data = bingx_request(
        "GET",
        "/openApi/swap/v3/quote/klines",
        {"symbol": symbol, "interval": interval, "limit": limit},
        signed=False,
    )
    candles = []
    for row in data:
        if isinstance(row, dict):
            candles.append(
                {
                    "time": int(row.get("time", 0)),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row.get("volume", 0)),
                }
            )
        elif isinstance(row, list):
            candles.append(
                {
                    "time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]) if len(row) > 5 else 0.0,
                }
            )
    candles.sort(key=lambda x: x["time"])
    return candles


def calculate_atr(candles, period=14):
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
    return sum(trs[-period:]) / period


def calculate_ema(values, period):
    if not values:
        return 0.0
    k = 2.0 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = v * k + ema * (1.0 - k)
    return ema


def get_ladder_levels(candles_15m, candles_1h):
    recent_15m = candles_15m[-96:] if len(candles_15m) >= 96 else candles_15m
    short_15m = candles_15m[-16:] if len(candles_15m) >= 16 else candles_15m
    macro_1h = candles_1h[-72:] if len(candles_1h) >= 72 else candles_1h

    l10_low = min(c["low"] for c in short_15m)
    l10_high = max(c["high"] for c in short_15m)

    l15_low = min(c["low"] for c in recent_15m)
    l15_high = max(c["high"] for c in recent_15m)

    l20_low = min(c["low"] for c in macro_1h)
    l20_high = max(c["high"] for c in macro_1h)

    return {
        "long": {
            "level_10": l10_low,
            "level_15": l15_high,
            "level_20": max(l20_high, l15_high * 1.002),
        },
        "short": {
            "level_10": l10_high,
            "level_15": l15_low,
            "level_20": min(l20_low, l15_low * 0.998),
        },
    }


def evaluate_candle_anatomy(candles):
    if len(candles) < 20:
        return {"valid": False, "direction": None, "body_ratio": 0.0, "vol_ratio": 0.0}

    c = candles[-2]
    prev = candles[-3]
    full_range = max(c["high"] - c["low"], 1e-12)
    body = abs(c["close"] - c["open"])
    body_ratio = body / full_range

    upper_wick = c["high"] - max(c["open"], c["close"])
    lower_wick = min(c["open"], c["close"]) - c["low"]

    avg_vol = sum(x["volume"] for x in candles[-21:-1]) / 20.0
    vol_ratio = (c["volume"] / avg_vol) if avg_vol > 0 else 1.0

    is_bullish = c["close"] > c["open"] and c["close"] > prev["close"]
    is_bearish = c["close"] < c["open"] and c["close"] < prev["close"]

    if is_bullish and body_ratio >= 0.45 and (upper_wick / full_range) <= 0.35:
        return {
            "valid": True,
            "direction": "LONG",
            "body_ratio": body_ratio,
            "vol_ratio": vol_ratio,
        }

    if is_bearish and body_ratio >= 0.45 and (lower_wick / full_range) <= 0.35:
        return {
            "valid": True,
            "direction": "SHORT",
            "body_ratio": body_ratio,
            "vol_ratio": vol_ratio,
        }

    return {
        "valid": False,
        "direction": None,
        "body_ratio": body_ratio,
        "vol_ratio": vol_ratio,
    }


def check_market_power(candles_15m, candles_5m, direction):
    closes_15m = [c["close"] for c in candles_15m]
    closes_5m = [c["close"] for c in candles_5m]

    ema9_15 = calculate_ema(closes_15m[-30:], 9)
    ema21_15 = calculate_ema(closes_15m[-50:], 21)

    ema9_5 = calculate_ema(closes_5m[-30:], 9)
    ema21_5 = calculate_ema(closes_5m[-50:], 21)

    c5_last = candles_5m[-2]
    c5_prev = candles_5m[-3]
    avg_vol_5 = sum(x["volume"] for x in candles_5m[-16:-1]) / 15.0
    vol_strong = c5_last["volume"] >= (avg_vol_5 * 0.90) if avg_vol_5 > 0 else True

    c15_last = candles_15m[-2]
    range_15 = max(c15_last["high"] - c15_last["low"], 1e-12)
    body_15 = abs(c15_last["close"] - c15_last["open"])
    solid_body = (body_15 / range_15) >= 0.40

    if direction == "LONG":
        trend_aligned = (ema9_15 > ema21_15) and (ema9_5 >= ema21_5)
        momentum_up = (c5_last["close"] > c5_prev["close"]) and (c5_last["close"] > c5_last["open"])
        strong = trend_aligned and momentum_up and (vol_strong or solid_body)
        return {
            "strong": strong,
            "trend_aligned": trend_aligned,
            "momentum_aligned": momentum_up,
            "vol_strong": vol_strong,
        }
    else:
        trend_aligned = (ema9_15 < ema21_15) and (ema9_5 <= ema21_5)
        momentum_down = (c5_last["close"] < c5_prev["close"]) and (c5_last["close"] < c5_last["open"])
        strong = trend_aligned and momentum_down and (vol_strong or solid_body)
        return {
            "strong": strong,
            "trend_aligned": trend_aligned,
            "momentum_aligned": momentum_down,
            "vol_strong": vol_strong,
        }


def check_news_circuit_breaker(state):
    now = time.time()
    if now - state.get("last_news_check", 0) < 1800:
        return state.get("news_blocked", False), state.get("news_reason", "")

    if not GEMINI_API_KEY:
        return False, ""

    try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        prompt = (
            "Evaluate current crypto market conditions for BTC and PEPE. "
            "Respond ONLY with valid JSON: "
            '{"block_trading": false, "reason": "normal"}'
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=15)
        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        raw_text = raw_text.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(raw_text)
        blocked = bool(parsed.get("block_trading", False))
        reason = str(parsed.get("reason", ""))
        state["last_news_check"] = now
        state["news_blocked"] = blocked
        state["news_reason"] = reason
        return blocked, reason
    except Exception as e:
        log(f"News check skipped: {e}")
        state["last_news_check"] = now
        return state.get("news_blocked", False), state.get("news_reason", "")


def ask_ai_confirmation(symbol, direction, price, l10, l15, l20, anatomy, power):
    if not GEMINI_API_KEY:
        return True, "No AI key, technicals passed"
    try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
        )
        prompt = (
            f"Symbol: {symbol}, Direction: {direction}, Price: {price}, "
            f"Level10: {l10}, Level15: {l15}, Level20: {l20}, "
            f"BodyRatio: {anatomy['body_ratio']:.2f}, VolRatio: {anatomy['vol_ratio']:.2f}, "
            f"PowerStrong: {power['strong']}. "
            "Should we enter this trade? Reply ONLY JSON: "
            '{"approve": true, "note": "short reason"}'
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        resp = requests.post(url, json=payload, timeout=15)
        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        raw_text = raw_text.replace("```json", "").replace("```", "").strip()
        parsed = json.loads(raw_text)
        return bool(parsed.get("approve", True)), str(parsed.get("note", "OK"))
    except Exception as e:
        log(f"AI confirmation fallback approve for {symbol}: {e}")
        return True, "AI timeout fallback"


def place_market_order(symbol, side, position_side, quantity):
    params = {
        "symbol": symbol,
        "side": side,
        "positionSide": position_side,
        "type": "MARKET",
        "quantity": quantity,
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params)


def cancel_all_open_orders(symbol):
    try:
        bingx_request(
            "DELETE",
            "/openApi/swap/v2/trade/allOpenOrders",
            {"symbol": symbol},
        )
    except Exception as e:
        log(f"Cancel open orders notice for {symbol}: {e}")


def place_stop_loss_order(symbol, position_side, quantity, stop_price, price_precision):
    cancel_all_open_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    rounded_stop = round(stop_price, price_precision)
    params = {
        "symbol": symbol,
        "side": close_side,
        "positionSide": position_side,
        "type": "STOP_MARKET",
        "stopPrice": rounded_stop,
        "quantity": quantity,
        "workingType": "MARK_PRICE",
    }
    return bingx_request("POST", "/openApi/swap/v2/trade/order", params)


def close_position_market(symbol, position_side, quantity, reason):
    cancel_all_open_orders(symbol)
    close_side = "SELL" if position_side == "LONG" else "BUY"
    res = place_market_order(symbol, close_side, position_side, quantity)
    log(f"CLOSED {symbol} ({position_side}) qty={quantity} | Reason: {reason}")
    send_telegram(
        f"<b>TUTUP POSISI {symbol}</b>\n"
        f"Arah: {position_side}\n"
        f"Alasan: {reason}"
    )
    append_weekly_report(f"CLOSE {symbol} {position_side} | {reason}")
    return res


def manage_active_position(symbol, pos, tracked, candles_15m, candles_5m, contract):
    side = pos["side"]
    qty = pos["positionAmt"]
    entry = tracked.get("entry_price", pos["avgPrice"])
    l10 = tracked.get("level_10", entry)
    l15 = tracked.get("level_15", entry)
    l20 = tracked.get("level_20", l15)
    stage = tracked.get("stage", "TO_15")
    current_sl = tracked.get("stop_loss", 0.0)

    current_price = candles_5m[-1]["close"]
    atr_15 = calculate_atr(candles_15m, 14)
    prec = contract["pricePrecision"]

    power = check_market_power(candles_15m, candles_5m, side)
    reverse_dir = "SHORT" if side == "LONG" else "LONG"
    reverse_power = check_market_power(candles_15m, candles_5m, reverse_dir)

    if side == "LONG":
        total_dist_15 = max(l15 - entry, 1e-12)
        progress_15 = (current_price - entry) / total_dist_15
        reached_15 = current_price >= l15
        reached_20 = current_price >= l20
    else:
        total_dist_15 = max(entry - l15, 1e-12)
        progress_15 = (entry - current_price) / total_dist_15
        reached_15 = current_price <= l15
        reached_20 = current_price <= l20

    if stage == "TO_15" and reached_15:
        if power["strong"]:
            if side == "LONG":
                new_sl = max(current_sl, l15 - (STAGE_15_ATR_BUFFER * atr_15))
            else:
                new_sl = min(current_sl, l15 + (STAGE_15_ATR_BUFFER * atr_15)) if current_sl > 0 else l15 + (STAGE_15_ATR_BUFFER * atr_15)
            place_stop_loss_order(symbol, side, qty, new_sl, prec)
            tracked["stage"] = "EXTEND_20_LOOSE"
            tracked["stop_loss"] = round(new_sl, prec)
            log(f"{symbol} menyentuh 15, tenaga kuat -> lanjut ke 20 dengan SL longgar {tracked['stop_loss']}")
            send_telegram(
                f"<b>{symbol} LANJUT KE LEVEL 20</b>\n"
                f"Harga sentuh Level 15 ({l15:.6f}) dengan tenaga kuat.\n"
                f"SL digeser longgar ke {tracked['stop_loss']} menuju Level 20 ({l20:.6f})."
            )
            return tracked
        else:
            close_position_market(
                symbol,
                side,
                qty,
                f"Target Level 15 ({l15:.6f}) tercapai dan tenaga melemah",
            )
            return None

    if stage in ("EXTEND_20_LOOSE", "EXTEND_20_TIGHT"):
        if reached_20:
            close_position_market(
                symbol,
                side,
                qty,
                f"Target maksimal Level 20 ({l20:.6f}) tercapai",
            )
            return None

        if stage == "EXTEND_20_LOOSE" and not power["strong"]:
            if side == "LONG":
                tight_sl = max(current_sl, l15 - (0.10 * atr_15))
            else:
                tight_sl = min(current_sl, l15 + (0.10 * atr_15))
            place_stop_loss_order(symbol, side, qty, tight_sl, prec)
            tracked["stage"] = "EXTEND_20_TIGHT"
            tracked["stop_loss"] = round(tight_sl, prec)
            log(f"{symbol} tenaga melandai menuju 20 -> SL dikunci rapat ke area 15 ({tracked['stop_loss']})")
            send_telegram(
                f"<b>{symbol} KUNCI PROFIT AREA 15</b>\n"
                f"Tenaga mulai melandai, SL dikunci rapat ke {tracked['stop_loss']}."
            )
        return tracked

    if stage == "TO_15" and progress_15 >= MIDWAY_PROGRESS_THRESHOLD:
        if reverse_power["strong"] and not power["strong"]:
            close_position_market(
                symbol,
                side,
                qty,
                f"Pengaman 60% jalan: tenaga berbalik deras pulang ke Level 10 ({l10:.6f})",
            )
            return None
        else:
            log(f"{symbol} di {progress_15*100:.1f}% perjalanan: konsolidasi sehat, posisi dipertahankan menuju 15")

    return tracked


def evaluate_and_open_entry(symbol, available_balance, state, contract):
    candles_15m = get_klines(symbol, "15m", limit=120)
    candles_5m = get_klines(symbol, "5m", limit=80)
    candles_1h = get_klines(symbol, "1h", limit=90)

    current_price = candles_5m[-1]["close"]
    atr_15 = calculate_atr(candles_15m, 14)
    ladders = get_ladder_levels(candles_15m, candles_1h)
    anatomy = evaluate_candle_anatomy(candles_15m)

    if not anatomy["valid"]:
        log(f"{symbol}: Anatomi candle belum memenuhi syarat (body={anatomy['body_ratio']:.2f})")
        return

    direction = anatomy["direction"]
    power = check_market_power(candles_15m, candles_5m, direction)
    if not power["strong"]:
        log(f"{symbol}: Tenaga pasar {direction} belum selaras di 15m & 5m")
        return

    levels = ladders["long"] if direction == "LONG" else ladders["short"]
    l10 = levels["level_10"]
    l15 = levels["level_15"]
    l20 = levels["level_20"]

    if direction == "LONG":
        dist_from_10_pct = abs(current_price - l10) / max(l10, 1e-12)
        reward_pct = (l15 - current_price) / max(current_price, 1e-12)
        stop_loss = l10 - (0.35 * atr_15)
        risk_pct = (current_price - stop_loss) / max(current_price, 1e-12)
    else:
        dist_from_10_pct = abs(l10 - current_price) / max(l10, 1e-12)
        reward_pct = (current_price - l15) / max(current_price, 1e-12)
        stop_loss = l10 + (0.35 * atr_15)
        risk_pct = (stop_loss - current_price) / max(current_price, 1e-12)

    if dist_from_10_pct > 0.018:
        log(f"{symbol}: Harga sudah terlalu jauh dari Level 10 ({dist_from_10_pct*100:.2f}%)")
        return

    if reward_pct < MIN_TOTAL_MOVE_PCT:
        log(
            f"{symbol}: BATAL OTOMATIS - Jarak ke Level 15 hanya {reward_pct*100:.2f}% "
            f"(minimal {MIN_TOTAL_MOVE_PCT*100:.2f}% untuk tutup fee 0.10% + profit 0.25%)"
        )
        return

    if risk_pct <= 0 or (reward_pct / risk_pct) < 1.1:
        log(f"{symbol}: Rasio Risk/Reward tidak ideal (reward={reward_pct*100:.2f}%, risk={risk_pct*100:.2f}%)")
        return

    approved, ai_note = ask_ai_confirmation(
        symbol, direction, current_price, l10, l15, l20, anatomy, power
    )
    if not approved:
        log(f"{symbol}: Ditolak filter AI ({ai_note})")
        return

    ensure_margin_and_leverage(symbol)
    lev = LEVERAGE_MAP.get(symbol, 4)
    margin_usdt = available_balance * RISK_PER_TRADE
    notional_usdt = margin_usdt * lev

    if notional_usdt < contract["tradeMinUSDT"]:
        log(f"{symbol}: Nilai posisi {notional_usdt:.2f} USDT di bawah minimum bursa")
        return

    qty_prec = contract["quantityPrecision"]
    price_prec = contract["pricePrecision"]
    raw_qty = notional_usdt / current_price
    quantity = round(raw_qty, qty_prec) if qty_prec > 0 else int(raw_qty)

    if quantity <= 0 or quantity < contract["tradeMinQuantity"]:
        log(f"{symbol}: Quantity {quantity} tidak valid")
        return

    order_side = "BUY" if direction == "LONG" else "SELL"
    place_market_order(symbol, order_side, direction, quantity)
    place_stop_loss_order(symbol, direction, quantity, stop_loss, price_prec)

    state["positions"][symbol] = {
        "symbol": symbol,
        "side": direction,
        "entry_price": current_price,
        "quantity": quantity,
        "leverage": lev,
        "level_10": round(l10, price_prec),
        "level_15": round(l15, price_prec),
        "level_20": round(l20, price_prec),
        "stop_loss": round(stop_loss, price_prec),
        "stage": "TO_15",
        "opened_at": datetime.now(timezone.utc).isoformat(),
    }

    log(
        f"OPEN {direction} {symbol} @ {current_price} | Lev: {lev}x (ISOLATED) | "
        f"L10={l10:.6f}, L15={l15:.6f}, L20={l20:.6f}, SL={stop_loss:.6f}"
    )
    send_telegram(
        f"<b>BUKA POSISI {direction} {symbol}</b>\n"
        f"Leverage: {lev}x (Isolasi) | Modal: 25%\n"
        f"Entry: {current_price}\n"
        f"Level 10: {round(l10, price_prec)}\n"
        f"Target Level 15: {round(l15, price_prec)}\n"
        f"Target Level 20: {round(l20, price_prec)}\n"
        f"Stop Loss: {round(stop_loss, price_prec)}\n"
        f"Catatan AI: {ai_note}"
    )
    append_weekly_report(
        f"OPEN {direction} {symbol} @ {current_price} Lev={lev}x L15={round(l15, price_prec)}"
    )


def run():
    log("=== Memulai Putaran Bot BingX Kondisional (BTC 5x & 1000PEPE 4x) ===")
    if not API_KEY or not SECRET_KEY:
        raise RuntimeError("BINGX_API_KEY atau BINGX_SECRET_KEY belum diatur di GitHub Secrets.")

    state = load_state()
    blocked, reason = check_news_circuit_breaker(state)

    open_positions = get_open_positions()
    contracts = {sym: get_contract_info(sym) for sym in SYMBOLS}

    for sym in list(state["positions"].keys()):
        if sym not in open_positions:
            log(f"{sym}: Posisi sudah tertutup di bursa (SL/TP tersentuh), membersihkan state.")
            del state["positions"][sym]

    for sym, pos in open_positions.items():
        if sym not in SYMBOLS:
            continue
        candles_15m = get_klines(sym, "15m", limit=120)
        candles_5m = get_klines(sym, "5m", limit=80)
        if sym not in state["positions"]:
            candles_1h = get_klines(sym, "1h", limit=90)
            ladders = get_ladder_levels(candles_15m, candles_1h)
            levels = ladders["long"] if pos["side"] == "LONG" else ladders["short"]
            state["positions"][sym] = {
                "symbol": sym,
                "side": pos["side"],
                "entry_price": pos["avgPrice"],
                "quantity": pos["positionAmt"],
                "leverage": pos["leverage"],
                "level_10": levels["level_10"],
                "level_15": levels["level_15"],
                "level_20": levels["level_20"],
                "stop_loss": 0.0,
                "stage": "TO_15",
                "opened_at": datetime.now(timezone.utc).isoformat(),
            }

        updated = manage_active_position(
            sym,
            pos,
            state["positions"][sym],
            candles_15m,
            candles_5m,
            contracts[sym],
        )
        if updated is None:
            del state["positions"][sym]
        else:
            state["positions"][sym] = updated

    if blocked:
        log(f"News Circuit Breaker aktif: {reason}. Tidak membuka posisi baru.")
        save_state(state)
        return

    open_positions = get_open_positions()
    if len(open_positions) >= MAX_OPEN_POSITIONS:
        log(f"Maksimal posisi terbuka ({MAX_OPEN_POSITIONS}) tercapai.")
        save_state(state)
        return

    available_balance = get_account_balance()
    log(f"Saldo tersedia: {available_balance:.2f} USDT")

    for sym in SYMBOLS:
        if sym in open_positions:
            log(f"{sym}: Posisi sudah aktif, lanjut pemantauan.")
            continue
        if len(state["positions"]) >= MAX_OPEN_POSITIONS:
            break
        try:
            evaluate_and_open_entry(sym, available_balance, state, contracts[sym])
            available_balance = get_account_balance()
        except Exception as e:
            log(f"Error evaluasi {sym}: {e}")

    save_state(state)
    log("=== Putaran Selesai ===")


if __name__ == "__main__":
    run()
