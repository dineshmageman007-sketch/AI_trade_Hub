from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
import uuid
from typing import Any

import httpx

from src.config import HubSettings, load_settings

COINDCX_BASE = "https://api.coindcx.com"

MIN_ORDER_QTY = {
    "BTC": 0.001,
    "ETH": 0.01,
    "SOL": 0.1,
    "XRP": 1.0,
    "BNB": 0.01,
    "DOGE": 10.0,
    "XAU": 0.01,
    "XAG": 0.1,
}

_INSTRUMENT_CACHE: dict[str, tuple[float, dict[str, float]]] = {}


def get_min_order_qty(symbol: str) -> float:
    s = symbol.upper().replace(".P", "").replace("/", "").replace("USDT", "")
    return MIN_ORDER_QTY.get(s, 0.001)


def floor_to_step(qty: float, step_size: float) -> float:
    if step_size <= 0:
        return round(qty, 6)
    steps = math.floor((qty + 1e-12) / step_size)
    decimals = max(0, -int(math.floor(math.log10(step_size)))) if step_size < 1 else 0
    return round(steps * step_size, decimals)


async def fetch_instrument_specs(symbol: str) -> dict[str, float]:
    """Fetch min_quantity and quantity_increment from CoinDCX public instrument endpoint (10m cache)."""
    pair = to_coindcx_futures_pair(symbol)
    now = time.time()
    cached = _INSTRUMENT_CACHE.get(pair)
    if cached and (now - cached[0]) < 600:
        return cached[1]

    fallback = {"min_quantity": get_min_order_qty(symbol), "quantity_increment": get_min_order_qty(symbol)}
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(
                f"{COINDCX_BASE}/exchange/v1/derivatives/futures/data/instrument",
                params={"pair": pair, "margin_currency_short_name": "USDT"},
            )
            if resp.status_code == 200:
                data = resp.json()
                inst = data.get("instrument", data) if isinstance(data, dict) else {}
                min_q = float(inst.get("min_quantity") or fallback["min_quantity"])
                inc_q = float(inst.get("quantity_increment") or min_q)
                specs = {"min_quantity": min_q, "quantity_increment": inc_q}
                _INSTRUMENT_CACHE[pair] = (now, specs)
                return specs
    except Exception:
        pass
    return fallback


def to_coindcx_futures_pair(symbol: str) -> str:
    s = symbol.upper().replace(".P", "").replace("/", "").replace("_", "")
    if s.endswith("USDT"):
        return f"B-{s[:-4]}_USDT"
    return f"B-{s}_USDT"


def sign_coindcx_payload(body: dict[str, Any], secret: str) -> tuple[str, str]:
    json_body = json.dumps(body, separators=(",", ":"))
    sig = hmac.new(secret.encode("utf-8"), json_body.encode("utf-8"), hashlib.sha256).hexdigest()
    return json_body, sig


async def _post_signed(path: str, body: dict[str, Any], settings: HubSettings) -> Any:
    key = settings.coindcx_api_key.strip()
    secret = settings.coindcx_api_secret.strip()
    if not key or not secret:
        raise ValueError("CoinDCX API key/secret missing for LIVE order.")

    body["timestamp"] = int(round(time.time() * 1000))
    json_body, signature = sign_coindcx_payload(body, secret)
    headers = {
        "Content-Type": "application/json",
        "X-AUTH-APIKEY": key,
        "X-AUTH-SIGNATURE": signature,
    }
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(f"{COINDCX_BASE}{path}", content=json_body, headers=headers)
        resp.raise_for_status()
        return resp.json()


async def place_futures_order(
    symbol: str,
    direction: str,
    order_type: str,
    price: float,
    total_quantity: float,
    leverage: int,
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    settings = settings or load_settings()
    pair = to_coindcx_futures_pair(symbol)
    side = "buy" if direction.upper() == "LONG" else "sell"

    if settings.trading_mode == "PAPER":
        return {
            "mode": "PAPER",
            "order_id": f"paper_{uuid.uuid4().hex[:10]}",
            "pair": pair,
            "side": side,
            "order_type": order_type.lower(),
            "price": price,
            "quantity": total_quantity,
            "leverage": leverage,
            "status": "open",
        }

    specs = await fetch_instrument_specs(symbol)
    step_qty = floor_to_step(total_quantity, specs["quantity_increment"])
    if step_qty < specs["min_quantity"]:
        raise ValueError(f"Quantity {step_qty} is below CoinDCX minimum {specs['min_quantity']} for {pair}.")

    payload: dict[str, Any] = {
        "order": {
            "side": side,
            "pair": pair,
            "order_type": "limit_order" if order_type.upper() == "LIMIT" else "market_order",
            "total_quantity": step_qty,
            "leverage": leverage,
            "notification": "no_notification",
            "time_in_force": "good_till_cancel",
            "hidden": False,
            "post_only": order_type.upper() == "LIMIT",
        }
    }
    if order_type.upper() == "LIMIT":
        payload["order"]["price"] = price

    try:
        res = await _post_signed("/exchange/v1/derivatives/futures/orders/create", payload, settings)
    except httpx.HTTPStatusError as exc:
        if order_type.upper() == "LIMIT" and payload["order"].get("post_only") and exc.response.status_code in (400, 422):
            payload["order"]["post_only"] = False
            res = await _post_signed("/exchange/v1/derivatives/futures/orders/create", payload, settings)
        else:
            raise
    order_id = res[0]["id"] if isinstance(res, list) and res else res.get("id", "")
    return {"mode": "LIVE", "order_id": order_id, "quantity": step_qty, "raw": res}


async def cancel_futures_order(order_id: str, settings: HubSettings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    if not order_id:
        return {"status": "skipped", "reason": "No order_id"}
    if settings.trading_mode == "PAPER" or order_id.startswith("paper_"):
        return {"mode": "PAPER", "order_id": order_id, "status": "cancelled"}

    res = await _post_signed(
        "/exchange/v1/derivatives/futures/orders/cancel",
        {"id": order_id},
        settings,
    )
    return {"mode": "LIVE", "order_id": order_id, "raw": res}


async def get_futures_position(symbol: str, settings: HubSettings | None = None) -> dict[str, Any] | None:
    settings = settings or load_settings()
    if settings.trading_mode == "PAPER":
        return None
    pair = to_coindcx_futures_pair(symbol)
    res = await _post_signed(
        "/exchange/v1/derivatives/futures/positions",
        {"page": "1", "size": "20", "margin_currency_short_name": ["USDT", "INR"]},
        settings,
    )
    rows = res if isinstance(res, list) else res.get("positions", [])
    for p in rows:
        if str(p.get("pair", "")) == pair and abs(float(p.get("active_pos", 0.0) or 0.0)) > 0:
            return p
    return None


async def close_futures_position(
    symbol: str,
    direction: str,
    total_quantity: float,
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    settings = settings or load_settings()
    pair = to_coindcx_futures_pair(symbol)
    close_side = "sell" if direction.upper() == "LONG" else "buy"
    if settings.trading_mode == "PAPER":
        return {"mode": "PAPER", "pair": pair, "side": close_side, "quantity": total_quantity, "status": "closed"}

    pos = await get_futures_position(symbol, settings)
    if pos and pos.get("id"):
        res = await _post_signed(
            "/exchange/v1/derivatives/futures/positions/exit",
            {"id": pos["id"]},
            settings,
        )
        return {"mode": "LIVE", "pair": pair, "status": "closed", "position": pos, "raw": res}

    raise RuntimeError(f"No open CoinDCX position ID found to exit for {pair}.")




async def reduce_futures_position(
    symbol: str,
    direction: str,
    partial_quantity: float,
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    settings = settings or load_settings()
    pair = to_coindcx_futures_pair(symbol)
    close_side = "sell" if direction.upper() == "LONG" else "buy"
    if settings.trading_mode == "PAPER":
        return {"mode": "PAPER", "pair": pair, "side": close_side, "quantity": partial_quantity, "status": "reduced"}

    specs = await fetch_instrument_specs(symbol)
    qty = floor_to_step(partial_quantity, specs["quantity_increment"])
    if qty < specs["min_quantity"]:
        return {"mode": "LIVE", "pair": pair, "quantity": 0.0, "status": "skipped_below_min"}

    payload: dict[str, Any] = {
        "order": {
            "side": close_side,
            "pair": pair,
            "order_type": "market_order",
            "total_quantity": qty,
            "notification": "no_notification",
            "reduce_only": True,
        }
    }
    res = await _post_signed("/exchange/v1/derivatives/futures/orders/create", payload, settings)
    return {"mode": "LIVE", "pair": pair, "quantity": qty, "status": "reduced", "raw": res}


async def get_futures_order_status(order_id: str, symbol: str = "", settings: HubSettings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    if not order_id or settings.trading_mode == "PAPER" or order_id.startswith("paper_"):
        return {"mode": "PAPER", "status": "simulated"}
    res = await _post_signed(
        "/exchange/v1/derivatives/futures/orders",
        {"status": "open,filled,partially_filled,cancelled,rejected", "side": "", "page": "1", "size": "20"},
        settings,
    )
    orders = res if isinstance(res, list) else res.get("orders", [])
    for o in orders:
        if str(o.get("id")) == str(order_id):
            return {
                "mode": "LIVE",
                "status": str(o.get("status", "")).lower(),
                "avg_price": float(o.get("avg_price") or o.get("price") or 0.0),
                "raw": o,
            }
    return {"mode": "LIVE", "status": "unknown"}


async def set_position_tpsl(
    pair: str,
    tp_price: float | None,
    sl_price: float | None,
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    settings = settings or load_settings()
    if settings.trading_mode == "PAPER":
        return {"mode": "PAPER", "pair": pair, "tp": tp_price, "sl": sl_price, "status": "updated"}

    body: dict[str, Any] = {"pair": pair}
    if tp_price is not None:
        body["take_profit"] = {"stop_price": tp_price, "order_type": "take_profit_limit"}
    if sl_price is not None:
        body["stop_loss"] = {"stop_price": sl_price, "order_type": "stop_market"}

    res = await _post_signed("/exchange/v1/derivatives/futures/positions/create_tpsl", body, settings)
    return {"mode": "LIVE", "raw": res}


async def get_futures_wallet_balance(settings: HubSettings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    key = settings.coindcx_api_key.strip()
    secret = settings.coindcx_api_secret.strip()
    if not key or not secret:
        raise ValueError("CoinDCX API key/secret missing.")

    body: dict[str, Any] = {"timestamp": int(round(time.time() * 1000))}
    json_body, signature = sign_coindcx_payload(body, secret)
    headers = {
        "Content-Type": "application/json",
        "X-AUTH-APIKEY": key,
        "X-AUTH-SIGNATURE": signature,
    }
    url = f"{COINDCX_BASE}/exchange/v1/derivatives/futures/wallets"
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.request("GET", url, content=json_body, headers=headers)
        if resp.status_code in (404, 405):
            body["timestamp"] = int(round(time.time() * 1000))
            json_body, signature = sign_coindcx_payload(body, secret)
            headers["X-AUTH-SIGNATURE"] = signature
            resp = await client.post(url, content=json_body, headers=headers)
        if resp.status_code != 200:
            raise ValueError(f"CoinDCX HTTP {resp.status_code}: {resp.text[:200]}")
        wallets = resp.json()

    inr_bal = 0.0
    usdt_bal = 0.0
    for w in wallets if isinstance(wallets, list) else []:
        cur = str(w.get("currency_short_name", "")).upper()
        bal = float(w.get("balance", 0.0) or 0.0) + float(w.get("locked_balance", 0.0) or 0.0)
        if cur == "INR":
            inr_bal += bal
        elif cur == "USDT":
            usdt_bal += bal

    rate = float(settings.inr_per_usdt or 85.0)
    estimated_inr = round(inr_bal + usdt_bal * rate, 2)
    return {
        "inr_balance": round(inr_bal, 2),
        "usdt_balance": round(usdt_bal, 4),
        "estimated_equity_inr": estimated_inr,
        "wallets": wallets,
    }
