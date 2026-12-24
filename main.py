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


def main() -> None:
    symbols = get_top_symbols(TOP_N)
    bucket_sec = interval_to_seconds(INTERVAL)

    log(f"Bot başlatılıyor | Mod: {LEVERAGE}x {MARGIN_MODE} | Adet: {len(symbols)} | Interval: {INTERVAL}")
    send_telegram(
        f"🟢 <b>Scalping Bot Aktif</b>\n"
        f"Kaldıraç: <b>{LEVERAGE}x ({MARGIN_MODE})</b>\n"
        f"Zaman Dilimi: <b>{INTERVAL}</b>\n"
        f"Evren: <b>İlk {len(symbols)} USDT Paritesi (24s Hacim)</b>"
    )

    last_sent = {}
    last_list_refresh = time.time()

    while True:
        try:
            if not SYMBOLS_ENV and (time.time() - last_list_refresh) > 3600:
                symbols = get_top_symbols(TOP_N)
                last_list_refresh = time.time()
                log(f"İlk {len(symbols)} sembol listesi yenilendi.")

            for symbol in symbols:
                try:
                    sig = check_signal(symbol)
                    if sig:
                        side, entry, tp1, tp2, tp3, sl = sig
                        bucket = int(time.time() // bucket_sec)
                        key = (symbol, bucket)
                        if last_sent.get(key) != side:
                            last_sent[key] = side
                            fmt = "{:.6f}" if entry < 1 else "{:.4f}"
                            msg = (
                                f"⚡ <b>{symbol} — {side}</b>\n"
                                f"Mod: <b>{LEVERAGE}x {MARGIN_MODE}</b> ({INTERVAL})\n"
                                f"Giriş: <code>{fmt.format(entry)}</code>\n"
                                f"TP1: <code>{fmt.format(tp1)}</code> | TP2: <code>{fmt.format(tp2)}</code> | TP3: <code>{fmt.format(tp3)}</code>\n"
                                f"SL: <code>{fmt.format(sl)}</code>"
                            )
                            log(f"Sinyal gönderildi: {symbol} {side}")
                            send_telegram(msg)
                except Exception as e:
                    log(f"{symbol} atlandı: {e}")
                time.sleep(REQUEST_DELAY)

            # Eski bucket kayıtlarını temizle
            current_bucket = int(time.time() // bucket_sec)
            last_sent = {k: v for k, v in last_sent.items() if current_bucket - k[1] <= 4}

            log(f"Tarama tamamlandı ({len(symbols)} coin). {POLL_SECONDS}sn bekleniyor...")
        except Exception as e:
            log(f"Döngü hatası: {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
