from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import websockets

from src.coindcx_client import to_coindcx_futures_pair
from src.config import load_settings

IST = timezone(timedelta(hours=5, minutes=30))
COINDCX_WS_URL = "wss://stream.coindcx.com/socket.io/?EIO=4&transport=websocket"

_ws_prices: dict[str, tuple[float, float]] = {}
_ws_status: dict[str, Any] = {
    "connected": False,
    "last_msg_ist": "",
    "last_error": "",
    "subscribed_pairs": [],
}


def update_ws_price(symbol: str, price: float) -> None:
    _ws_prices[symbol.upper()] = (float(price), time.time())
    _ws_status["last_msg_ist"] = datetime.now(IST).strftime("%H:%M:%S IST")


def get_ws_price(symbol: str, max_age_sec: float = 5.0) -> float | None:
    item = _ws_prices.get(symbol.upper())
    if not item:
        return None
    px, ts = item
    if (time.time() - ts) > max_age_sec:
        return None
    return px


def get_ws_status() -> dict[str, Any]:
    return dict(_ws_status)


def _pair_to_symbol(pair: str) -> str:
    # B-BTC_USDT -> BTCUSDT
    s = (pair or "").upper()
    if s.startswith("B-"):
        s = s[2:]
    return s.replace("_", "")


async def ws_feed_loop(stop_event: asyncio.Event, get_active_symbols_fn) -> None:
    """Connects to CoinDCX public Socket.IO v4 WebSocket for sub-second price updates; falls back cleanly to REST."""
    while not stop_event.is_set():
        settings = load_settings()
        if not settings.ws_feed_enabled:
            _ws_status["connected"] = False
            _ws_status["subscribed_pairs"] = []
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            continue

        symbols = list(dict.fromkeys([s.upper() for s in (get_active_symbols_fn() or []) if s]))
        if not symbols:
            _ws_status["connected"] = False
            _ws_status["subscribed_pairs"] = []
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=4.0)
            except asyncio.TimeoutError:
                pass
            continue

        pairs = [to_coindcx_futures_pair(s) for s in symbols]
        try:
            async with websockets.connect(COINDCX_WS_URL, open_timeout=8, ping_interval=None) as ws:
                _ws_status["connected"] = True
                _ws_status["last_error"] = ""
                _ws_status["subscribed_pairs"] = pairs
                # Socket.IO v4 handshake: expect "0{...}" then send "40"
                await asyncio.wait_for(ws.recv(), timeout=5.0)
                await ws.send("40")
                for pair in pairs:
                    chan = f"{pair}@prices-futures"
                    await ws.send(f'42["join",{{"channelName":"{chan}"}}]')

                last_check = time.time()
                while not stop_event.is_set():
                    if time.time() - last_check > 10.0:
                        cur_syms = list(dict.fromkeys([s.upper() for s in (get_active_symbols_fn() or []) if s]))
                        if set(cur_syms) != set(symbols):
                            break
                        last_check = time.time()
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    except asyncio.TimeoutError:
                        continue
                    if raw == "2":
                        await ws.send("3")
                        continue
                    if isinstance(raw, str) and raw.startswith("42"):
                        try:
                            payload = json.loads(raw[2:])
                            if isinstance(payload, list) and len(payload) >= 2 and isinstance(payload[1], dict):
                                data = payload[1].get("data") or payload[1]
                                if isinstance(data, str):
                                    data = json.loads(data)
                                if isinstance(data, dict):
                                    px = data.get("p") or data.get("mp") or data.get("c") or data.get("last_price")
                                    ch = str(payload[1].get("channel") or payload[1].get("pair") or "")
                                    sym = _pair_to_symbol(ch.split("@")[0]) if ch else ""
                                    if px is not None and sym:
                                        update_ws_price(sym, float(px))
                        except Exception:
                            pass
        except Exception as exc:
            _ws_status["connected"] = False
            _ws_status["last_error"] = str(exc)[:80]
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
