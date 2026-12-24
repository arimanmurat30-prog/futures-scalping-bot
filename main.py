import json
import os
import time
import requests

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SYMBOLS_ENV = [
    s.strip().upper()
    for s in os.getenv("SYMBOLS", "").split(",")
    if s.strip()
]
TOP_N = int(os.getenv("TOP_N", "100"))
INTERVAL = os.getenv("INTERVAL", "15m").strip()
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "120"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "0.25"))
TRADE_TTL_HOURS = float(os.getenv("TRADE_TTL_HOURS", "24"))
STATE_FILE = os.getenv("STATE_FILE", "trades_state.json").strip()
REPORT_HOUR_UTC = int(os.getenv("REPORT_HOUR_UTC", "0"))
LEVERAGE = 2
MARGIN_MODE = "Isolated"

BINANCE_FAPI = "https://fapi.binance.com"


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log("UYARI: TELEGRAM_BOT_TOKEN veya TELEGRAM_CHAT_ID eksik, mesaj atlanıyor.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if not r.ok:
            log(f"Telegram hatası: {r.status_code} {r.text}")
    except Exception as e:
        log(f"Telegram bağlantı hatası: {e}")


def load_state() -> dict:
    default_state = {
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
        log(f"State okuma hatası: {e}")
        return default_state


def save_state(state: dict) -> None:
    try:
        tmp_path = f"{STATE_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STATE_FILE)
    except Exception as e:
        log(f"State kayıt hatası: {e}")


def get_top_symbols(limit: int = 100):
    if SYMBOLS_ENV:
        return SYMBOLS_ENV
    r = requests.get(f"{BINANCE_FAPI}/fapi/v1/ticker/24hr", timeout=20)
    r.raise_for_status()
    tickers = r.json()
    usdt_pairs = [
        t for t in tickers
        if t.get("symbol", "").endswith("USDT") and "_" not in t.get("symbol", "")
    ]
    usdt_pairs.sort(key=lambda x: float(x.get("quoteVolume", 0)), reverse=True)
    return [t["symbol"] for t in usdt_pairs[:limit]]


def get_all_prices() -> dict:
    r = requests.get(f"{BINANCE_FAPI}/fapi/v1/ticker/price", timeout=15)
    r.raise_for_status()
    return {item["symbol"]: float(item["price"]) for item in r.json()}


def fetch_klines(symbol: str, interval: str = "15m", limit: int = 60):
    url = f"{BINANCE_FAPI}/fapi/v1/klines"
    r = requests.get(
        url,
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


def check_signal(symbol: str):
    klines = fetch_klines(symbol, INTERVAL, 60)
    closes = [float(x[4]) for x in klines[:-1]]
    if len(closes) < 42:
        return None

    ema_fast = ema(closes[-21:], 9)
    ema_slow = ema(closes[-42:], 21)
    prev_closes = closes[:-1]
    prev_fast = ema(prev_closes[-21:], 9)
    prev_slow = ema(prev_closes[-42:], 21)

    last_price = closes[-1]

    if prev_fast <= prev_slow and ema_fast > ema_slow:
        return (
            "LONG",
            last_price,
            last_price * 1.006,
            last_price * 1.012,
            last_price * 1.020,
            last_price * 0.994,
        )

    if prev_fast >= prev_slow and ema_fast < ema_slow:
        return (
            "SHORT",
            last_price,
            last_price * 0.994,
            last_price * 0.988,
            last_price * 0.980,
            last_price * 1.006,
        )

    return None


def interval_to_seconds(interval: str) -> int:
    mapping = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600}
    return mapping.get(interval.lower(), 900)


def fmt_price(price: float) -> str:
    return f"{price:.6f}" if price < 1 else f"{price:.4f}"


def record_closed_trade(state: dict, symbol: str, trade: dict, reason: str, pnl_pct: float) -> None:
    state["closed_trades"].append(
        {
            "symbol": symbol,
            "side": trade["side"],
            "entry": trade["entry"],
            "reason": reason,
            "pnl_pct": round(pnl_pct, 3),
            "closed_at": time.time(),
        }
    )
    # Son 2000 kapanan işlemi tut
    state["closed_trades"] = state["closed_trades"][-2000:]


def check_active_trades(state: dict, prices: dict) -> None:
    active_trades = state["active_trades"]
    now = time.time()
    ttl_sec = TRADE_TTL_HOURS * 3600
    to_remove = []

    for symbol, trade in active_trades.items():
        price = prices.get(symbol)
        if price is None:
            continue

        if now - trade["created_at"] > ttl_sec:
            side = trade["side"]
            entry = trade["entry"]
            pnl_pct = ((price - entry) / entry * 100) if side == "LONG" else ((entry - price) / entry * 100)
            record_closed_trade(state, symbol, trade, "TTL_EXIT", pnl_pct)
            to_remove.append(symbol)
            continue

        side = trade["side"]
        hit_levels = []

        if side == "LONG":
            if not trade["tp1_hit"] and price >= trade["tp1"]:
                trade["tp1_hit"] = True
                hit_levels.append("TP1 ✅")
            if not trade["tp2_hit"] and price >= trade["tp2"]:
                trade["tp2_hit"] = True
                hit_levels.append("TP2 ✅")
            if not trade["tp3_hit"] and price >= trade["tp3"]:
                trade["tp3_hit"] = True
                hit_levels.append("TP3 ✅")
            if not trade["tp3_hit"] and not trade["sl_hit"] and price <= trade["sl"]:
                trade["sl_hit"] = True
                hit_levels.append("SL 🛑")
        else:
            if not trade["tp1_hit"] and price <= trade["tp1"]:
                trade["tp1_hit"] = True
                hit_levels.append("TP1 ✅")
            if not trade["tp2_hit"] and price <= trade["tp2"]:
                trade["tp2_hit"] = True
                hit_levels.append("TP2 ✅")
            if not trade["tp3_hit"] and price <= trade["tp3"]:
                trade["tp3_hit"] = True
                hit_levels.append("TP3 ✅")
            if not trade["tp3_hit"] and not trade["sl_hit"] and price >= trade["sl"]:
                trade["sl_hit"] = True
                hit_levels.append("SL 🛑")

        if hit_levels:
            tp1_mark = "✅" if trade["tp1_hit"] else "⬜"
            tp2_mark = "✅" if trade["tp2_hit"] else "⬜"
            tp3_mark = "✅" if trade["tp3_hit"] else "⬜"
            sl_mark = "🛑" if trade["sl_hit"] else "⬜"

            msg = (
                f"📌 <b>{symbol} — {side} Hedef Güncellemesi</b>\n"
                f"Tetiklenen: <b>{', '.join(hit_levels)}</b>\n"
                f"Güncel Fiyat: <code>{fmt_price(price)}</code> | Giriş: <code>{fmt_price(trade['entry'])}</code>\n"
                f"Durum: TP1 {tp1_mark} | TP2 {tp2_mark} | TP3 {tp3_mark} | SL {sl_mark}"
            )
            log(f"Hedef bildirimi: {symbol} {side} -> {', '.join(hit_levels)}")
            send_telegram(msg)

            if trade["tp3_hit"]:
                record_closed_trade(state, symbol, trade, "TP3", 2.0)
                to_remove.append(symbol)
            elif trade["sl_hit"]:
                pnl_pct = -1.2 if trade["tp2_hit"] else (-0.6 if trade["tp1_hit"] else -0.6)
                record_closed_trade(state, symbol, trade, "SL", pnl_pct)
                to_remove.append(symbol)

    for symbol in to_remove:
        active_trades.pop(symbol, None)


def summarize_period(closed_trades: list, days: int) -> dict:
    cutoff = time.time() - days * 86400
    items = [t for t in closed_trades if t.get("closed_at", 0) >= cutoff]
    total_pnl = sum(t.get("pnl_pct", 0.0) for t in items)
    wins = sum(1 for t in items if t.get("pnl_pct", 0.0) > 0)
    losses = sum(1 for t in items if t.get("pnl_pct", 0.0) < 0)
    return {
        "count": len(items),
        "wins": wins,
        "losses": losses,
        "pnl_pct": total_pnl,
        "lev_pnl_pct": total_pnl * LEVERAGE,
    }


def maybe_send_reports(state: dict) -> None:
    now_gm = time.gmtime()
    if now_gm.tm_hour != REPORT_HOUR_UTC:
        return

    daily_key = time.strftime("%Y-%m-%d", now_gm)
    if state.get("last_daily_key") != daily_key:
        d = summarize_period(state["closed_trades"], 1)
        sign = "+" if d["pnl_pct"] >= 0 else ""
        lev_sign = "+" if d["lev_pnl_pct"] >= 0 else ""
        send_telegram(
            f"📊 <b>Günlük İşlem Özeti (Son 24s)</b>\n"
            f"Kapanan İşlem: <b>{d['count']}</b> (Kazanç: {d['wins']} | Zarar: {d['losses']})\n"
            f"Ham Net PnL: <b>{sign}{d['pnl_pct']:.2f}%</b>\n"
            f"{LEVERAGE}x Kaldıraç Tahmini: <b>{lev_sign}{d['lev_pnl_pct']:.2f}%</b>"
        )
        state["last_daily_key"] = daily_key
        save_state(state)

    weekly_key = time.strftime("%Y-W%W", now_gm)
    if now_gm.tm_wday == 0 and state.get("last_weekly_key") != weekly_key:
        w = summarize_period(state["closed_trades"], 7)
        sign = "+" if w["pnl_pct"] >= 0 else ""
        lev_sign = "+" if w["lev_pnl_pct"] >= 0 else ""
        send_telegram(
            f"📈 <b>Haftalık İşlem Özeti (Son 7 Gün)</b>\n"
            f"Kapanan İşlem: <b>{w['count']}</b> (Kazanç: {w['wins']} | Zarar: {w['losses']})\n"
            f"Ham Net PnL: <b>{sign}{w['pnl_pct']:.2f}%</b>\n"
            f"{LEVERAGE}x Kaldıraç Tahmini: <b>{lev_sign}{w['lev_pnl_pct']:.2f}%</b>"
        )
        state["last_weekly_key"] = weekly_key
        save_state(state)


def main() -> None:
    symbols = get_top_symbols(TOP_N)
    bucket_sec = interval_to_seconds(INTERVAL)
    state = load_state()

    log(f"Bot başlatılıyor | Mod: {LEVERAGE}x {MARGIN_MODE} | Adet: {len(symbols)} | Interval: {INTERVAL}")
    send_telegram(
        f"🟢 <b>Scalping Bot Aktif</b>\n"
        f"Kaldıraç: <b>{LEVERAGE}x ({MARGIN_MODE})</b>\n"
        f"Zaman Dilimi: <b>{INTERVAL}</b>\n"
        f"Evren: <b>İlk {len(symbols)} USDT Paritesi (24s Hacim)</b>\n"
        f"Takip: <b>TP1 / TP2 / TP3 / SL + Günlük/Haftalık Özet</b>"
    )

    last_sent = {}
    last_list_refresh = time.time()

    while True:
        try:
            if not SYMBOLS_ENV and (time.time() - last_list_refresh) > 3600:
                symbols = get_top_symbols(TOP_N)
                last_list_refresh = time.time()
                log(f"İlk {len(symbols)} sembol listesi yenilendi.")

            try:
                prices = get_all_prices()
                check_active_trades(state, prices)
                maybe_send_reports(state)
                save_state(state)
            except Exception as e:
                log(f"Fiyat takip hatası: {e}")

            for symbol in symbols:
                try:
                    sig = check_signal(symbol)
                    if sig:
                        side, entry, tp1, tp2, tp3, sl = sig
                        bucket = int(time.time() // bucket_sec)
                        key = (symbol, bucket)
                        if last_sent.get(key) != side:
                            last_sent[key] = side
                            state["active_trades"][symbol] = {
                                "side": side,
                                "entry": entry,
                                "tp1": tp1,
                                "tp2": tp2,
                                "tp3": tp3,
                                "sl": sl,
                                "tp1_hit": False,
                                "tp2_hit": False,
                                "tp3_hit": False,
                                "sl_hit": False,
                                "created_at": time.time(),
                            }
                            msg = (
                                f"⚡ <b>{symbol} — {side}</b>\n"
                                f"Mod: <b>{LEVERAGE}x {MARGIN_MODE}</b> ({INTERVAL})\n"
                                f"Giriş: <code>{fmt_price(entry)}</code>\n"
                                f"TP1: <code>{fmt_price(tp1)}</code> ⬜ | "
                                f"TP2: <code>{fmt_price(tp2)}</code> ⬜ | "
                                f"TP3: <code>{fmt_price(tp3)}</code> ⬜\n"
                                f"SL: <code>{fmt_price(sl)}</code> ⬜"
                            )
                            log(f"Sinyal gönderildi: {symbol} {side}")
                            send_telegram(msg)
                            save_state(state)
                except Exception as e:
                    log(f"{symbol} atlandı: {e}")
                time.sleep(REQUEST_DELAY)

            current_bucket = int(time.time() // bucket_sec)
            last_sent = {k: v for k, v in last_sent.items() if current_bucket - k[1] <= 4}

            active_count = len(state["active_trades"])
            log(f"Tarama tamamlandı ({len(symbols)} coin, {active_count} aktif takip). {POLL_SECONDS}sn bekleniyor...")
        except Exception as e:
            log(f"Döngü hatası: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
