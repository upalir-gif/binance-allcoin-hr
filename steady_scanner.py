import json
import math
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

VISION_BASE = "https://data-api.binance.vision"

# Steady-coin filters (override via GitHub Actions env vars)
MIN_QUOTE_VOL_24H = float(os.getenv("MIN_QUOTE_VOL_24H", "100000000"))  # $100M+
MIN_ABS_MOVE_24H = float(os.getenv("MIN_ABS_MOVE_24H", "2.0"))
MAX_ABS_MOVE_24H = float(os.getenv("MAX_ABS_MOVE_24H", "8.0"))
MAX_CANDIDATES = int(os.getenv("MAX_CANDIDATES", "60"))
TOP_N_OUTPUT = int(os.getenv("TOP_N_OUTPUT", "3"))
MIN_SCORE = float(os.getenv("MIN_SCORE", "90.0"))
SEND_EMPTY_REPORT = os.getenv("SEND_EMPTY_REPORT", "false").lower() == "true"
COOLDOWN_HOURS = float(os.getenv("COOLDOWN_HOURS", "6"))
RR_RATIO = float(os.getenv("RR_RATIO", "1.8"))

# Anchor/watch symbols prioritized if they pass filters
PREFERRED_SYMBOLS = {
    s.strip().upper()
    for s in os.getenv(
        "PREFERRED_SYMBOLS",
        "BTCUSDT,ETHUSDT,SOLUSDT,DOGEUSDT,SSVUSDT,STRKUSDT,HYPEUSDT,LINKUSDT,AVAXUSDT,SUIUSDT",
    ).split(",")
    if s.strip()
}

STATE_FILE = Path(os.getenv("STATE_FILE", ".cache/steady_sent_signals.json"))

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


def fetch_json(url: str, timeout: int = 20):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; SteadyScanner/1.0)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def compute_ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = (v * k) + (ema * (1.0 - k))
    return ema


def compute_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    gains = []
    losses = []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gain = max(diff, 0.0)
        loss = max(-diff, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def compute_atr_pct(klines: list, period: int = 14) -> float | None:
    if len(klines) <= period:
        return None
    trs = []
    for i in range(1, len(klines)):
        high = float(klines[i][2])
        low = float(klines[i][3])
        prev_close = float(klines[i - 1][4])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    atr = sum(trs[-period:]) / period
    last_close = float(klines[-1][4])
    if last_close <= 0:
        return None
    return (atr / last_close) * 100.0


def load_state(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def prune_state(state: dict, now_ts: float, cooldown_sec: float) -> dict:
    out = {}
    for k, v in state.items():
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if (now_ts - ts) < cooldown_sec:
            out[k] = ts
    return out


def format_price(val: float) -> str:
    if val >= 100:
        return f"{val:.2f}"
    if val >= 1:
        return f"{val:.4f}"
    if val >= 0.01:
        return f"{val:.5f}"
    return f"{val:.7f}".rstrip("0").rstrip(".")


def send_telegram(text: str) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[telegram] missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode(
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read().decode("utf-8")
        print(f"[telegram] status={resp.status} body={body[:200]}")


def score_symbol_1h(symbol: str, pct_24h: float, vol_24h: float, klines: list):
    closes = [float(k[4]) for k in klines if len(k) >= 5]
    if len(closes) < 60:
        return None

    price = closes[-1]
    ema20 = compute_ema(closes, 20)
    ema50 = compute_ema(closes, 50)
    rsi14 = compute_rsi(closes, 14)
    atr_pct = compute_atr_pct(klines, 14)

    if None in (ema20, ema50, rsi14, atr_pct):
        return None
    if math.isnan(ema20) or math.isnan(ema50) or math.isnan(rsi14):
        return None

    # Trend alignment on 1H
    if price > ema20 > ema50 and 45 <= rsi14 <= 68:
        side = "LONG"
        trend_score = 35.0
    elif price < ema20 < ema50 and 32 <= rsi14 <= 55:
        side = "SHORT"
        trend_score = 35.0
    else:
        return None

    # Pullback proximity to EMA20 (avoids chasing extended candles)
    dist_ema20_pct = abs(price - ema20) / ema20 * 100.0
    if dist_ema20_pct > 3.5:
        return None
    pullback_score = max(0.0, 25.0 - (dist_ema20_pct * 6.0))

    # Steady 24h move & liquidity score
    move_score = 20.0 if MIN_ABS_MOVE_24H <= abs(pct_24h) <= MAX_ABS_MOVE_24H else 10.0
    vol_score = min(15.0, math.log10(max(vol_24h, 1.0)) - 7.0)
    pref_bonus = 5.0 if symbol in PREFERRED_SYMBOLS else 0.0

    score = round(trend_score + pullback_score + move_score + vol_score + pref_bonus, 1)

    # Strict > 90 gate (only alerts strictly above MIN_SCORE)
    if score <= MIN_SCORE:
        return None

    # ATR-based stop-loss (buffered for wicks) + RR target
    sl_pct = max(1.2, min(4.5, atr_pct * 1.4)) / 100.0
    if side == "LONG":
        sl = price * (1.0 - sl_pct)
        tp = price + (price - sl) * RR_RATIO
    else:
        sl = price * (1.0 + sl_pct)
        tp = price - (sl - price) * RR_RATIO

    return {
        "symbol": symbol,
        "side": side,
        "score": score,
        "rsi": rsi14,
        "pct_24h": pct_24h,
        "vol_m": vol_24h / 1_000_000.0,
        "entry": price,
        "sl": sl,
        "tp": tp,
    }


def main() -> None:
    now_ts = time.time()
    cooldown_sec = max(0.0, COOLDOWN_HOURS) * 3600.0
    state = prune_state(load_state(STATE_FILE), now_ts, cooldown_sec)

    tickers = fetch_json(f"{VISION_BASE}/api/v3/ticker/24hr")
    if not isinstance(tickers, list):
        raise RuntimeError("Unexpected ticker response")

    filtered = []
    for row in tickers:
        sym = str(row.get("symbol", ""))
        if not sym.endswith("USDT"):
            continue
        try:
            vol = float(row.get("quoteVolume", 0) or 0)
            pct = float(row.get("priceChangePercent", 0) or 0)
            price = float(row.get("lastPrice", 0) or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0 or vol < MIN_QUOTE_VOL_24H:
            continue
        abs_pct = abs(pct)
        if not (MIN_ABS_MOVE_24H <= abs_pct <= MAX_ABS_MOVE_24H):
            continue
        filtered.append((sym, pct, vol))

    # Prioritize preferred watch coins first, then highest 24h quote volume
    filtered.sort(
        key=lambda x: (1 if x[0] in PREFERRED_SYMBOLS else 0, x[2]),
        reverse=True,
    )
    candidates = filtered[:MAX_CANDIDATES]

    setups = []
    for sym, pct, vol in candidates:
        if sym in state:
            continue
        try:
            url = f"{VISION_BASE}/api/v3/klines?symbol={sym}&interval=1h&limit=80"
            klines = fetch_json(url, timeout=15)
            setup = score_symbol_1h(sym, pct, vol, klines)
            if setup:
                setups.append(setup)
        except Exception as exc:
            print(f"[skip] {sym}: {exc}")
        time.sleep(0.12)

    setups.sort(key=lambda x: x["score"], reverse=True)
    top = setups[:TOP_N_OUTPUT]

    if not top:
        msg = (
            f"[STEADY_1H] No signals with Score > {MIN_SCORE:g} "
            f"(checked {len(candidates)} pairs, cd {COOLDOWN_HOURS:g}h)"
        )
        print(msg)
        if SEND_EMPTY_REPORT:
            send_telegram(msg)
        save_state(STATE_FILE, state)
        return

    lines = [
        f"[STEADY_1H] Score > {MIN_SCORE:g} | Top {len(top)} (vol>=${MIN_QUOTE_VOL_24H/1e6:.0f}M, 1:{RR_RATIO:g})"
    ]
    for s in top:
        lines.append(
            f"• {s['symbol']} {s['side']} | Score {s['score']}/100 | RSI {s['rsi']:.1f} | "
            f"24h {s['pct_24h']:+.1f}% (${s['vol_m']:.0f}M)\n"
            f"  E:{format_price(s['entry'])} SL:{format_price(s['sl'])} TP:{format_price(s['tp'])}"
        )
        state[s["symbol"]] = now_ts

    msg = "\n".join(lines)
    print(msg)
    send_telegram(msg)
    save_state(STATE_FILE, state)


if __name__ == "__main__":
    main()
