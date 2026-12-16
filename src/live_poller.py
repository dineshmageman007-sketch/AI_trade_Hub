from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from src.coindcx_client import to_coindcx_futures_pair
from src.config import load_settings
from src.fsm import load_all_fsms, load_fsm, process_tick
from src.ws_feed import get_ws_price, get_ws_status
from src.trigger_dsl import MarketTick

IST = timezone(timedelta(hours=5, minutes=30))

_RESOLUTION_MAP = {
    "5m": ("5", 300),
    "15m": ("15", 900),
    "1h": ("60", 3600),
    "1d": ("1D", 86400),
}

_candle_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}

_poller_status: dict[str, Any] = {
    "active": False,
    "last_poll_ist": "",
    "last_price": None,
    "last_error": "",
    "ws": {},
}


def get_poller_status() -> dict[str, Any]:
    return dict(_poller_status)


def _compute_rsi(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
    if avg_l == 0:
        return 100.0
    return round(100.0 - (100.0 / (1.0 + avg_g / avg_l)), 2)


def _compute_session_vwap(candles: list[dict[str, Any]], reset_daily_ist: bool = True) -> float | None:
    if not candles:
        return None
    cum_pv = 0.0
    cum_v = 0.0
    last_day = ""
    for c in candles:
        day_str = datetime.fromtimestamp(c["time"] / 1000.0, tz=IST).strftime("%Y-%m-%d")
        if reset_daily_ist and day_str != last_day:
            cum_pv = 0.0
            cum_v = 0.0
            last_day = day_str
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        vol = max(c["volume"], 1e-9)
        cum_pv += typical * vol
        cum_v += vol
    return cum_pv / cum_v if cum_v > 0 else None




def compute_atr_pct(candles: list[dict[str, Any]], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[-period:]) / period
    last_close = candles[-1]["close"]
    if last_close <= 0:
        return None
    return round((atr / last_close) * 100.0, 4)

def _detect_bos(candles: list[dict[str, Any]], direction: str) -> bool:
    """Mechanical BOS: latest closed candle closes beyond prior 10-bar swing high/low."""
    if len(candles) < 12:
        return False
    closed = candles[-2]
    window = candles[-12:-2]
    if direction == "LONG":
        return closed["close"] > max(c["high"] for c in window)
    return closed["close"] < min(c["low"] for c in window)


async def fetch_live_candles(
    symbol: str,
    interval: str = "5m",
    limit: int = 60,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, Any]]:
    pair = to_coindcx_futures_pair(symbol)
    res_str, sec_per_bar = _RESOLUTION_MAP.get(interval, ("5", 300))
    now_sec = int(time.time())
    from_sec = now_sec - sec_per_bar * (limit + 5)
    if limit >= 100 and interval in ("5m", "15m"):
        ist_midnight = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        from_sec = min(from_sec, int(ist_midnight.timestamp()))

    async def _do_get(c: httpx.AsyncClient) -> httpx.Response:
        return await c.get(
            "https://public.coindcx.com/market_data/candlesticks",
            params={"pair": pair, "from": str(from_sec), "to": str(now_sec), "resolution": res_str, "pcode": "f"},
        )

    if client is not None:
        resp = await _do_get(client)
    else:
        async with httpx.AsyncClient(timeout=10.0) as tmp_client:
            resp = await _do_get(tmp_client)

    if resp.status_code == 200:
        body = resp.json()
        rows = body.get("data", []) if isinstance(body, dict) else body
        if isinstance(rows, list) and rows:
            out = []
            for c in rows:
                t = int(c["time"])
                if t < 10_000_000_000:
                    t *= 1000
                out.append(
                    {
                        "time": t,
                        "open": float(c["open"]),
                        "high": float(c["high"]),
                        "low": float(c["low"]),
                        "close": float(c["close"]),
                        "volume": float(c.get("volume", 0.0)),
                    }
                )
            return sorted(out, key=lambda x: x["time"])[-limit:]
    raise ValueError(f"Unable to fetch live candles for {pair} ({interval}).")


def build_tick_from_candles(
    candles: list[dict[str, Any]],
    timeframe: str,
    direction: str,
    candle_closed: bool,
    armed_at_ms: int = 0,
    post_arm_high: float | None = None,
    post_arm_low: float | None = None,
) -> MarketTick:
    live = candles[-1]
    closed = candles[-2] if len(candles) >= 2 else live
    closes = [c["close"] for c in (candles[:-1] if candle_closed and len(candles) >= 2 else candles)]
    # On pre-arm bars (e.g. 1H/1D), track live post-arm high/low across polls without pre-arm wicks
    pre_arm_bar = armed_at_ms > 0 and live["time"] < armed_at_ms
    eff_high = max(live["close"], post_arm_high) if (pre_arm_bar and post_arm_high is not None) else (live["close"] if pre_arm_bar else live["high"])
    eff_low = min(live["close"], post_arm_low) if (pre_arm_bar and post_arm_low is not None) else (live["close"] if pre_arm_bar else live["low"])
    return MarketTick(
        price=live["close"],
        high=eff_high,
        low=eff_low,
        timeframe=timeframe,
        candle_closed=candle_closed,
        candle_close=closed["close"] if candle_closed else live["close"],
        vwap=_compute_session_vwap(candles[:-1] if candle_closed and len(candles) >= 2 else candles, reset_daily_ist=(timeframe != "1d")),
        rsi=_compute_rsi(closes, 14),
        bos_in_favor=_detect_bos(candles, direction) if candle_closed else False,
    )


async def live_market_polling_loop(stop_event: asyncio.Event) -> None:
    last_closed_ts: dict[str, int] = {}
    async with httpx.AsyncClient(timeout=6.0) as shared_client:
        await _run_polling_loop(stop_event, last_closed_ts, shared_client)


async def _run_polling_loop(
    stop_event: asyncio.Event,
    last_closed_ts: dict[str, int],
    shared_client: httpx.AsyncClient,
) -> None:
    while not stop_event.is_set():
        settings = load_settings()
        all_fsms = load_all_fsms()
        active_fsms = [
            f for f in all_fsms.values()
            if f.setup and f.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
        ]
        _poller_status["ws"] = get_ws_status()
        if active_fsms:
            _poller_status["active"] = True
            for fsm in active_fsms:
                sym = fsm.setup.symbol.upper()
                tf = "5m"
                if fsm.state == "ARMED" and fsm.setup.trigger_rule.conditions:
                    for idx, done in enumerate(fsm.completed_trigger_steps):
                        if not done:
                            tf = fsm.setup.trigger_rule.conditions[idx].timeframe
                            break
                try:
                    need_ind = (fsm.state == "IN_POSITION") or any(
                        ("VWAP" in c.op or "RSI" in c.op) for c in fsm.setup.trigger_rule.conditions
                    )
                    cache_key = (sym, tf)
                    if need_ind:
                        cached = _candle_cache.get(cache_key)
                        if cached and len(cached) >= 100:
                            recent = await fetch_live_candles(sym, tf, limit=5, client=shared_client)
                            merged = {c["time"]: c for c in cached}
                            for c in recent:
                                merged[c["time"]] = c
                            candles = sorted(merged.values(), key=lambda x: x["time"])[-320:]
                        else:
                            candles = await fetch_live_candles(sym, tf, limit=300, client=shared_client)
                        _candle_cache[cache_key] = candles
                    else:
                        candles = await fetch_live_candles(sym, tf, limit=5, client=shared_client)

                    ws_px = get_ws_price(sym) if getattr(settings, "ws_feed_enabled", True) else None
                    if ws_px is not None and candles:
                        candles[-1]["close"] = ws_px
                        candles[-1]["high"] = max(candles[-1]["high"], ws_px)
                        candles[-1]["low"] = min(candles[-1]["low"], ws_px)

                    closed_ts = candles[-2]["time"] if len(candles) >= 2 else candles[-1]["time"]
                    ts_key = f"{sym}:{tf}"
                    is_new_close = last_closed_ts.get(ts_key) is not None and closed_ts > last_closed_ts[ts_key]
                    last_closed_ts[ts_key] = closed_ts

                    tick = build_tick_from_candles(
                        candles,
                        tf,
                        fsm.setup.direction,
                        candle_closed=is_new_close,
                        armed_at_ms=fsm.armed_at_ms,
                        post_arm_high=fsm.post_arm_high,
                        post_arm_low=fsm.post_arm_low,
                    )
                    tick.symbol = sym
                    _poller_status["last_price"] = tick.price
                    _poller_status["last_poll_ist"] = datetime.now(IST).strftime("%H:%M:%S IST")
                    _poller_status["last_error"] = ""
                    await process_tick(tick, symbol=sym)
                except Exception as exc:
                    _poller_status["last_error"] = f"{sym}: {str(exc)[:70]}"
        else:
            _poller_status["active"] = False
            last_closed_ts.clear()
            _candle_cache.clear()

        # Low-latency 1.2s watch while a setup is active (rate-limit safe); 5.0s idle check
        wait_sec = 1.2 if active_fsms else 5.0
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
        except asyncio.TimeoutError:
            pass
