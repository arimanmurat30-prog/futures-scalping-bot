import json
import os
import time
import requests

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_IDS = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]

SYMBOLS_ENV = [s.strip().upper() for s in os.getenv("SYMBOLS", "").split(",") if s.strip()]
TOP_N = int(os.getenv("TOP_N", "100"))
INTERVALS = [i.strip().lower() for i in os.getenv("INTERVALS", "1h,4h").split(",") if i.strip()]
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "0.15"))
PENDING_TTL_HOURS = float(os.getenv("PENDING_TTL_HOURS", "12"))
STATE_FILE = os.getenv("STATE_FILE", "trades_state.json").strip()
REPORT_HOUR_UTC = int(os.getenv("REPORT_HOUR_UTC", "0"))
LEVERAGE = int(os.getenv("LEVERAGE", "2"))
MARGIN_MODE = "Isolated"

BINANCE_FAPI = "https://fapi.binance.com"

TF_CONFIG = {
    "1h": {
        "sec": 3600,
        "tp1_pct": 1.2,
        "tp2_pct": 2.4,
        "tp3_pct": 4.0,
        "sl_pct": 1.0,
        "ttl_h": 48,
    },
    "4h": {
        "sec": 14400,
        "tp1_pct": 2.5,
        "tp2_pct": 5.0,
        "tp3_pct": 8.0,
        "sl_pct": 2.0,
        "ttl_h": 96,
    },
}


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not CHAT_IDS:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chat_id in CHAT_IDS:
        try:
            r = requests.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=15,
            )
            if not r.ok:
                log(f"Telegram hatasi ({chat_id}): {r.status_code} {r.text}")
        except Exception as e:
            log(f"Telegram baglanti hatasi ({chat_id}): {e}")


def load_state() -> dict:
    default_state = {
        "pending_trades": {},
        "active_trades": {},
        "closed_trades": [],
        "last_daily_key": "",
        "last_weekly_key": "",
    }
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k, v in default_state.items():
            data.setdefault(k, v)
        return data
    except Exception as e:
        log(f"State okuma hatasi: {e}")
        return default_state


def save_state(state: dict) -> None:
    try:
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception as e:
        log(f"State kayit hatasi: {e}")


def get_top_symbols(limit: int = 100):
    if SYMBOLS_ENV:
        return SYMBOLS_ENV
    r = requests.get(f"{BINANCE_FAPI}/fapi/v1/ticker/24hr", timeout=20)
    r.raise_for_status()
    usdt_pairs = [
        t for t in r.json()
        if t.get("symbol", "").endswith("USDT") and "_" not in t.get("symbol", "")
    ]
    usdt_pairs.sort(key=lambda x: float(x.get("quoteVolume", 0)), reverse=True)
    return [t["symbol"] for t in usdt_pairs[:limit]]


def get_all_prices() -> dict:
    r = requests.get(f"{BINANCE_FAPI}/fapi/v1/ticker/price", timeout=15)
    r.raise_for_status()
    return {item["symbol"]: float(item["price"]) for item in r.json()}


def fetch_klines(symbol: str, interval: str, limit: int = 60):
    r = requests.get(
        f"{BINANCE_FAPI}/fapi/v1/klines",
        params={"symbol": symbol, "interval": interval, "limit": limit},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def ema(values, period: int):
    k = 2 / (period + 1)
    result = values[0]
    for v in values[1:]:
        result = v * k + result * (1 - k)
    return result


def check_signal(symbol: str, interval: str):
    cfg = TF_CONFIG.get(interval, TF_CONFIG["1h"])
    klines = fetch_klines(symbol, interval, 60)
    closes = [float(x[4]) for x in klines[:-1]]
    if len(closes) < 42:
        return None

    ema_fast = ema(closes[-21:], 9)
    ema_slow = ema(closes[-42:], 21)
    prev_closes = closes[:-1]
    prev_fast = ema(prev_closes[-21:], 9)
    prev_slow = ema(prev_closes[-42:], 21)

    entry = closes[-1]
    tp1_m = cfg["tp1_pct"] / 100
    tp2_m = cfg["tp2_pct"] / 100
    tp3_m = cfg["tp3_pct"] / 100
    sl_m = cfg["sl_pct"] / 100

    if prev_fast <= prev_slow and ema_fast > ema_slow:
        return (
            "LONG",
            entry,
            entry * (1 + tp1_m),
            entry * (1 + tp2_m),
            entry * (1 + tp3_m),
            entry * (1 - sl_m),
        )
    if prev_fast >= prev_slow and ema_fast < ema_slow:
        return (
            "SHORT",
            entry,
            entry * (1 - tp1_m),
            entry * (1 - tp2_m),
            entry * (1 - tp3_m),
            entry * (1 + sl_m),
        )
    return None


def fmt_price(price: float) -> str:
    return f"{price:.6f}" if price < 1 else f"{price:.4f}"


def calc_pnl_pct(trade: dict, price: float) -> float:
    entry = trade["entry"]
    if trade["side"] == "LONG":
        return (price - entry) / entry * 100
    return (entry - price) / entry * 100


def record_closed_trade(state: dict, trade_key: str, trade: dict, reason: str, pnl_pct: float) -> None:
    state["closed_trades"].append(
        {
            "key": trade_key,
            "symbol": trade["symbol"],
            "interval": trade["interval"],
            "side": trade["side"],
            "entry": trade["entry"],
            "reason": reason,
            "pnl_pct": round(pnl_pct, 3),
            "closed_at": time.time(),
        }
    )
    state["closed_trades"] = state["closed_trades"][-3000:]


def check_pending_entries(state: dict, prices: dict) -> None:
    pending = state["pending_trades"]
    now = time.time()
    ttl_sec = PENDING_TTL_HOURS * 3600
    to_remove = []

    for trade_key, trade in pending.items():
        symbol = trade["symbol"]
        price = prices.get(symbol)
        if price is None:
            continue

        if now - trade["created_at"] > ttl_sec:
            to_remove.append(trade_key)
            continue

        side = trade["side"]
        entry = trade["entry"]

        # Giriş bölgesine fiyat ulaştıysa (veya TP1'e kaçmadan önce geri çekildiyse) işleme gir
        if side == "LONG":
            if price >= trade["tp1"]:
                to_remove.append(trade_key)
                continue
            filled = price <= entry * 1.001
        else:
            if price <= trade["tp1"]:
                to_remove.append(trade_key)
                continue
            filled = price >= entry * 0.999

        if filled:
            trade["entry_filled"] = True
            trade["entered_at"] = now
            state["active_trades"][trade_key] = trade
            to_remove.append(trade_key)

            msg = (
                f"✅ <b>İŞLEME GİRİLDİ — {symbol} ({trade['interval']}) {side}</b>\n"
                f"Mod: <b>{LEVERAGE}x {MARGIN_MODE}</b>\n"
                f"Giriş: <code>{fmt_price(entry)}</code> | Fiyat: <code>{fmt_price(price)}</code>\n"
                f"TP1: <code>{fmt_price(trade['tp1'])}</code> | "
                f"TP2: <code>{fmt_price(trade['tp2'])}</code> | "
                f"TP3: <code>{fmt_price(trade['tp3'])}</code>\n"
                f"SL: <code>{fmt_price(trade['sl'])}</code>"
            )
            log(f"Isleme girildi: {symbol} ({trade['interval']}) {side}")
            send_telegram(msg)

    for k in to_remove:
        pending.pop(k, None)


def check_active_trades(state: dict, prices: dict) -> None:
    active_trades = state["active_trades"]
    now = time.time()
    to_remove = []

    for trade_key, trade in active_trades.items():
        symbol = trade["symbol"]
        price = prices.get(symbol)
        if price is None:
            continue

        tf = trade.get("interval", "1h")
        cfg = TF_CONFIG.get(tf, TF_CONFIG["1h"])
        ttl_sec = cfg["ttl_h"] * 3600
        start_ts = trade.get("entered_at", trade["created_at"])

        if now - start_ts > ttl_sec:
            pnl_pct = calc_pnl_pct(trade, price)
            record_closed_trade(state, trade_key, trade, "TTL_EXIT", pnl_pct)
            to_remove.append(trade_key)
            continue

        high_p = price
        low_p = price
        try:
            klines = fetch_klines(symbol, tf, 2)
            candle = klines[-1]
            high_p = max(price, float(candle[2]))
            low_p = min(price, float(candle[3]))
            time.sleep(0.05)
        except Exception:
            pass

        side = trade["side"]
        hit_levels = []

        if side == "LONG":
            if not trade["tp1_hit"] and high_p >= trade["tp1"]:
                trade["tp1_hit"] = True
                hit_levels.append(("TP1", cfg["tp1_pct"]))
            if not trade["tp2_hit"] and high_p >= trade["tp2"]:
                trade["tp2_hit"] = True
                hit_levels.append(("TP2", cfg["tp2_pct"]))
            if not trade["tp3_hit"] and high_p >= trade["tp3"]:
                trade["tp3_hit"] = True
                hit_levels.append(("TP3", cfg["tp3_pct"]))
            if not trade["tp3_hit"] and not trade["sl_hit"] and low_p <= trade["sl"]:
                trade["sl_hit"] = True
                hit_levels.append(("SL", -cfg["sl_pct"]))
        else:
            if not trade["tp1_hit"] and low_p <= trade["tp1"]:
                trade["tp1_hit"] = True
                hit_levels.append(("TP1", cfg["tp1_pct"]))
            if not trade["tp2_hit"] and low_p <= trade["tp2"]:
                trade["tp2_hit"] = True
                hit_levels.append(("TP2", cfg["tp2_pct"]))
            if not trade["tp3_hit"] and low_p <= trade["tp3"]:
                trade["tp3_hit"] = True
                hit_levels.append(("TP3", cfg["tp3_pct"]))
            if not trade["tp3_hit"] and not trade["sl_hit"] and high_p >= trade["sl"]:
                trade["sl_hit"] = True
                hit_levels.append(("SL", -cfg["sl_pct"]))

        if hit_levels:
            labels = ", ".join(f"{name} ({pct:+.1f}%)" for name, pct in hit_levels)
            status_suffix = " — İŞLEM KAPANDI" if (trade["tp3_hit"] or trade["sl_hit"]) else " — TAKİP DEVAM"
            msg = (
                f"🎯 <b>TP/SL GELDİ — {symbol} ({tf}) {side}{status_suffix}</b>\n"
                f"Hedef: <b>{labels}</b>\n"
                f"Giriş: <code>{fmt_price(trade['entry'])}</code> | Fiyat: <code>{fmt_price(price)}</code>\n"
                f"TP1 {'✅' if trade['tp1_hit'] else '⬜'} | "
                f"TP2 {'✅' if trade['tp2_hit'] else '⬜'} | "
                f"TP3 {'✅' if trade['tp3_hit'] else '⬜'} | "
                f"SL {'🛑' if trade['sl_hit'] else '⬜'}"
            )
            log(f"Hedef geldi: {symbol} ({tf}) {side} -> {labels}")
            send_telegram(msg)

            if trade["tp3_hit"]:
                record_closed_trade(state, trade_key, trade, "TP3", cfg["tp3_pct"])
                to_remove.append(trade_key)
            elif trade["sl_hit"]:
                pnl_pct = -cfg["tp2_pct"] if trade["tp2_hit"] else -cfg["sl_pct"]
                record_closed_trade(state, trade_key, trade, "SL", pnl_pct)
                to_remove.append(trade_key)

    for k in to_remove:
        active_trades.pop(k, None)


def summarize_period(closed_trades: list, days: int) -> dict:
    cutoff = time.time() - days * 86400
    items = [t for t in closed_trades if t.get("closed_at", 0) >= cutoff]
    count = len(items)
    wins = sum(1 for t in items if t.get("pnl_pct", 0.0) > 0)
    losses = sum(1 for t in items if t.get("pnl_pct", 0.0) < 0)
    win_rate = (wins / count * 100) if count > 0 else 0.0
    total_pnl = sum(t.get("pnl_pct", 0.0) for t in items)
    return {
        "count": count,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "pnl_pct": total_pnl,
        "lev_pnl_pct": total_pnl * LEVERAGE,
    }


def format_now_report(state: dict) -> str:
    closed = state.get("closed_trades", [])
    pending = state.get("pending_trades", {})
    active = state.get("active_trades", {})
    count = len(closed)
    wins = sum(1 for t in closed if t.get("pnl_pct", 0.0) > 0)
    losses = sum(1 for t in closed if t.get("pnl_pct", 0.0) < 0)
    win_rate = (wins / count * 100) if count > 0 else 0.0
    total_pnl = sum(t.get("pnl_pct", 0.0) for t in closed)
    lev_pnl = total_pnl * LEVERAGE
    sign = "+" if total_pnl >= 0 else ""
    lev_sign = "+" if lev_pnl >= 0 else ""
    return (
        f"⚡ <b>Anlık Rapor</b>\n"
        f"Başarı: <b>%{win_rate:.1f}</b> ({wins}W / {losses}L)\n"
        f"Bekleyen: <b>{len(pending)}</b> | Aktif: <b>{len(active)}</b> | Kapanan: <b>{count}</b>\n"
        f"Net PnL: <b>{sign}{total_pnl:.2f}%</b> ({LEVERAGE}x: {lev_sign}{lev_pnl:.2f}%)"
    )


def maybe_send_reports(state: dict) -> None:
    now_gm = time.gmtime()
    if now_gm.tm_hour != REPORT_HOUR_UTC:
        return

    daily_key = time.strftime("%Y-%m-%d", now_gm)
    if state.get("last_daily_key") != daily_key:
        d = summarize_period(state["closed_trades"], 1)
        sign = "+" if d["pnl_pct"] >= 0 else ""
        send_telegram(
            f"📊 <b>Günlük Özet (24s)</b>\n"
            f"Başarı: <b>%{d['win_rate']:.1f}</b> ({d['wins']}W / {d['losses']}L)\n"
            f"Net PnL: <b>{sign}{d['pnl_pct']:.2f}%</b> ({LEVERAGE}x: {sign}{d['lev_pnl_pct']:.2f}%)"
        )
        state["last_daily_key"] = daily_key
        save_state(state)

    weekly_key = time.strftime("%Y-W%W", now_gm)
    if now_gm.tm_wday == 0 and state.get("last_weekly_key") != weekly_key:
        w = summarize_period(state["closed_trades"], 7)
        sign = "+" if w["pnl_pct"] >= 0 else ""
        send_telegram(
            f"📈 <b>Haftalık Özet (7 Gün)</b>\n"
            f"Başarı: <b>%{w['win_rate']:.1f}</b> ({w['wins']}W / {w['losses']}L)\n"
            f"Net PnL: <b>{sign}{w['pnl_pct']:.2f}%</b> ({LEVERAGE}x: {sign}{w['lev_pnl_pct']:.2f}%)"
        )
        state["last_weekly_key"] = weekly_key
        save_state(state)


def main() -> None:
    symbols = get_top_symbols(TOP_N)
    state = load_state()

    send_telegram(
        f"🟢 <b>Binance Vadeli Bot Aktif</b>\n"
        f"Parite: <b>İlk {len(symbols)} USDT</b> | Kaldıraç: <b>{LEVERAGE}x {MARGIN_MODE}</b>\n"
        f"Zaman Dilimleri: <b>{', '.join(INTERVALS)}</b>"
    )
    send_telegram(format_now_report(state))

    last_sent = {}
    tf_index = 0
    last_list_refresh = time.time()

    while True:
        try:
            if not SYMBOLS_ENV and (time.time() - last_list_refresh) > 3600:
                symbols = get_top_symbols(TOP_N)
                last_list_refresh = time.time()

            try:
                prices = get_all_prices()
                check_pending_entries(state, prices)
                check_active_trades(state, prices)
                maybe_send_reports(state)
                save_state(state)
            except Exception as e:
                log(f"Fiyat takip hatasi: {e}")

            tf = INTERVALS[tf_index % len(INTERVALS)]
            tf_index += 1
            bucket_sec = TF_CONFIG.get(tf, TF_CONFIG["1h"])["sec"]

            for symbol in symbols:
                try:
                    sig = check_signal(symbol, tf)
                    if sig:
                        side, entry, tp1, tp2, tp3, sl = sig
                        bucket = int(time.time() // bucket_sec)
                        key = (symbol, tf, bucket)
                        if last_sent.get(key) != side:
                            last_sent[key] = side
                            trade_key = f"{symbol}_{tf}"
                            state["pending_trades"][trade_key] = {
                                "symbol": symbol,
                                "interval": tf,
                                "side": side,
                                "entry": entry,
                                "tp1": tp1,
                                "tp2": tp2,
                                "tp3": tp3,
                                "sl": sl,
                                "entry_filled": False,
                                "tp1_hit": False,
                                "tp2_hit": False,
                                "tp3_hit": False,
                                "sl_hit": False,
                                "created_at": time.time(),
                            }
                            msg = (
                                f"📡 <b>SİNYAL GELDİ — {symbol} ({tf}) {side}</b>\n"
                                f"Giriş Bekleniyor: <code>{fmt_price(entry)}</code>\n"
                                f"TP1: <code>{fmt_price(tp1)}</code> | "
                                f"TP2: <code>{fmt_price(tp2)}</code> | "
                                f"TP3: <code>{fmt_price(tp3)}</code>\n"
                                f"SL: <code>{fmt_price(sl)}</code>"
                            )
                            send_telegram(msg)
                            save_state(state)
                except Exception as e:
                    log(f"{symbol} [{tf}] atlandi: {e}")
                time.sleep(REQUEST_DELAY)

            log(
                f"Tur bitti ({tf} taraniyor, {len(state['pending_trades'])} bekleyen, "
                f"{len(state['active_trades'])} aktif islem)."
            )
        except Exception as e:
            log(f"Dongu hatasi: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
