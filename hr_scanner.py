"""Standalone high-risk, all-coin Binance USDT perpetual scanner.

Scans every available USDT perpetual symbol with no liquidity, age, or RSI
filters, ranks aggressive breakout/sweep moves, and sends Telegram alerts.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import requests

FAPI_EXCHANGE_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"
FAPI_TICKER_24H = "https://fapi.binance.com/fapi/v1/ticker/24hr"
FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"
VISION_EXCHANGE_INFO = "https://data-api.binance.vision/api/v3/exchangeInfo"
VISION_TICKER_24H = "https://data-api.binance.vision/api/v3/ticker/24hr"
VISION_KLINES = "https://data-api.binance.vision/api/v3/klines"


@dataclass
class HighRiskSignal:
    symbol: str
    side: str  # "LONG" or "SHORT"
    price: float
    chg_24h_pct: float
    range_pct: float
    stop: float
    target: float
    rr: float
    score: float


def _get_json(url: str, params: Optional[dict] = None, timeout: int = 12):
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_all_symbols() -> Tuple[List[str], str]:
    """Return all USDT symbols without any age or liquidity filtering."""
    try:
        info = _get_json(FAPI_EXCHANGE_INFO)
        syms = [
            s["symbol"]
            for s in info.get("symbols", [])
            if s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"
        ]
        if syms:
            return syms, "fapi"
    except Exception:
        pass

    info = _get_json(VISION_EXCHANGE_INFO)
    syms = [
        s["symbol"]
        for s in info.get("symbols", [])
        if s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"
    ]
    return syms, "vision"


def fetch_24h_map(mode: str) -> Dict[str, Tuple[float, float]]:
    """Map symbol -> (priceChangePercent, quoteVolume)."""
    url = FAPI_TICKER_24H if mode == "fapi" else VISION_TICKER_24H
    rows = _get_json(url)
    out: Dict[str, Tuple[float, float]] = {}
    for r in rows:
        sym = r.get("symbol")
        if not sym:
            continue
        try:
            pct = float(r.get("priceChangePercent", 0.0))
            qv = float(r.get("quoteVolume", 0.0))
            out[sym] = (pct, qv)
        except Exception:
            continue
    return out


def fetch_klines(symbol: str, mode: str, interval: str = "1h", limit: int = 30):
    url = FAPI_KLINES if mode == "fapi" else VISION_KLINES
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    return _get_json(url, params=params, timeout=10)


def score_symbol(symbol: str, mode: str, pct_24h: float) -> Optional[HighRiskSignal]:
    """Aggressive momentum + wick-sweep scorer (no minimum liquidity/age gate)."""
    try:
        kl = fetch_klines(symbol, mode, interval="1h", limit=24)
    except Exception:
        return None
    if not kl or len(kl) < 10:
        return None

    highs = [float(c[2]) for c in kl]
    lows = [float(c[3]) for c in kl]
    closes = [float(c[4]) for c in kl]
    opens = [float(c[1]) for c in kl]

    last_open = opens[-1]
    last_high = highs[-1]
    last_low = lows[-1]
    last_close = closes[-1]
    if last_close <= 0:
        return None

    prev_high = max(highs[-7:-1])
    prev_low = min(lows[-7:-1])
    range_pct = ((max(highs[-12:]) - min(lows[-12:])) / last_close) * 100.0

    # High-risk LONG: breakout above recent 6-bar high OR aggressive reclaim wick
    if last_close > prev_high or (last_low < prev_low and last_close > last_open):
        side = "LONG"
        stop = min(last_low, prev_low) * 0.985
        risk = max(last_close - stop, last_close * 0.01)
        rr = 3.0 if abs(pct_24h) >= 12 else 2.5
        target = last_close + risk * rr
        score = abs(pct_24h) * 1.4 + range_pct * 1.8 + (15.0 if last_close > prev_high else 8.0)
        return HighRiskSignal(symbol, side, last_close, pct_24h, range_pct, stop, target, rr, score)

    # High-risk SHORT: breakdown below recent 6-bar low OR parabolic rejection wick
    if last_close < prev_low or (last_high > prev_high and last_close < last_open):
        side = "SHORT"
        stop = max(last_high, prev_high) * 1.015
        risk = max(stop - last_close, last_close * 0.01)
        rr = 3.0 if abs(pct_24h) >= 12 else 2.5
        target = last_close - risk * rr
        score = abs(pct_24h) * 1.4 + range_pct * 1.8 + (15.0 if last_close < prev_low else 8.0)
        return HighRiskSignal(symbol, side, last_close, pct_24h, range_pct, stop, target, rr, score)

    return None


def send_telegram(text: str) -> None:
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        print("[telegram] missing token/chat_id", flush=True)
        return
    resp = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=20,
    )
    resp.raise_for_status()


def main() -> None:
    symbols, mode = fetch_all_symbols()
    ticker_map = fetch_24h_map(mode)

    # Sort purely by absolute 24h move so unfiltered top movers are checked first.
    ranked_syms = sorted(
        symbols,
        key=lambda s: abs(ticker_map.get(s, (0.0, 0.0))[0]),
        reverse=True,
    )

    max_check = int(os.getenv("MAX_SCAN_SYMBOLS", "250"))
    signals: List[HighRiskSignal] = []

    for sym in ranked_syms[:max_check]:
        pct_24h, _ = ticker_map.get(sym, (0.0, 0.0))
        sig = score_symbol(sym, mode, pct_24h)
        if sig is not None:
            signals.append(sig)
        time.sleep(0.04)

    signals.sort(key=lambda s: s.score, reverse=True)
    top = signals[:5]

    if not top:
        msg = f"[ALLCOIN_HR] Checked {min(len(ranked_syms), max_check)}/{len(symbols)} coins ({mode}) — 0 setups."
        print(msg, flush=True)
        send_telegram(msg)
        return

    lines = [f"[ALLCOIN_HR] Unfiltered Top {len(top)} ({mode}, scanned {min(len(ranked_syms), max_check)}/{len(symbols)})"]
    for s in top:
        lines.append(
            f"• {s.symbol} {s.side} | 24h {s.chg_24h_pct:+.1f}% | E:{s.price:.6g} SL:{s.stop:.6g} TP:{s.target:.6g} (1:{s.rr})"
        )
    msg = "\n".join(lines)
    print(msg, flush=True)
    send_telegram(msg)


if __name__ == "__main__":
    main()
