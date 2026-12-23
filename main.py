import os
import time
import requests

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

SYMBOLS = [
    s.strip().upper()
    for s in os.getenv("SYMBOLS", "BTCUSDT,ETHUSDT,SOLUSDT").split(",")
    if s.strip()
]
INTERVAL = os.getenv("INTERVAL", "15m").strip()
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))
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
    if len(closes) < 30:
        return None

    ema_fast = ema(closes[-21:], 9)
    ema_slow = ema(closes[-42:], 21)
    prev_closes = closes[:-1]
    prev_fast = ema(prev_closes[-21:], 9)
    prev_slow = ema(prev_closes[-42:], 21)

    last_price = closes[-1]

    if prev_fast <= prev_slow and ema_fast > ema_slow:
        tp1 = last_price * 1.006
        tp2 = last_price * 1.012
        tp3 = last_price * 1.020
        sl = last_price * 0.994
        return "LONG", last_price, tp1, tp2, tp3, sl

    if prev_fast >= prev_slow and ema_fast < ema_slow:
        tp1 = last_price * 0.994
        tp2 = last_price * 0.988
        tp3 = last_price * 0.980
        sl = last_price * 1.006
        return "SHORT", last_price, tp1, tp2, tp3, sl

    return None


def main() -> None:
    log(f"Bot başlatılıyor | Kaldıraç: {LEVERAGE}x ({MARGIN_MODE}) | Semboller: {','.join(SYMBOLS)}")
    send_telegram(
        f"🟢 <b>Scalping Bot Aktif</b>\n"
        f"Kaldıraç: <b>{LEVERAGE}x ({MARGIN_MODE})</b>\n"
        f"Zaman Dilimi: <b>{INTERVAL}</b>\n"
        f"Semboller: <code>{', '.join(SYMBOLS)}</code>"
    )

    last_sent = {}

    while True:
        try:
            for symbol in SYMBOLS:
                sig = check_signal(symbol)
                if sig:
                    side, entry, tp1, tp2, tp3, sl = sig
                    bucket = int(time.time() // 900)
                    key = (symbol, bucket)
                    if last_sent.get(key) != side:
                        last_sent[key] = side
                        msg = (
                            f"⚡ <b>{symbol} — {side}</b>\n"
                            f"Mod: <b>{LEVERAGE}x {MARGIN_MODE}</b> ({INTERVAL})\n"
                            f"Giriş: <code>{entry:.4f}</code>\n"
                            f"TP1: <code>{tp1:.4f}</code> | TP2: <code>{tp2:.4f}</code> | TP3: <code>{tp3:.4f}</code>\n"
                            f"SL: <code>{sl:.4f}</code>"
                        )
                        log(f"Sinyal gönderildi: {symbol} {side} @ {entry:.4f}")
                        send_telegram(msg)
                time.sleep(0.4)

            log(f"Tarama tamamlandı. {POLL_SECONDS}sn bekleniyor...")
        except Exception as e:
            log(f"Döngü hatası (kapanmıyor): {e}")

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
