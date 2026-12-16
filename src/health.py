from __future__ import annotations

import time
from typing import Any

import httpx

from src.coindcx_client import get_futures_wallet_balance
from src.config import HubSettings, load_settings


async def _check_gemini(settings: HubSettings) -> dict[str, Any]:
    key = settings.gemini_api_key.strip()
    if not key:
        if settings.analysis_mode == "MANUAL_BRIDGE":
            return {"status": "yellow", "label": "Manual Bridge Mode", "latency_ms": None}
        return {"status": "red", "label": "API key missing", "latency_ms": None}

    t0 = time.perf_counter()
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={key}"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url)
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            return {"status": "green", "label": f"Connected ({settings.gemini_model})", "latency_ms": ms}
        return {"status": "red", "label": f"HTTP {resp.status_code}", "latency_ms": ms}
    except Exception as exc:
        return {"status": "red", "label": str(exc)[:60], "latency_ms": None}


async def _get_public_ip() -> str:
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            r = await client.get("https://api.ipify.org")
            if r.status_code == 200:
                return r.text.strip()
    except Exception:
        pass
    return ""


async def _check_coindcx(settings: HubSettings) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get("https://api.coindcx.com/exchange/ticker")
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code != 200:
            return {"status": "red", "label": f"Public API HTTP {resp.status_code}", "latency_ms": ms}
        if not settings.coindcx_api_key.strip() or not settings.coindcx_api_secret.strip():
            return {"status": "yellow", "label": "Public feed OK (Paper / keys not set)", "latency_ms": ms}
        try:
            await get_futures_wallet_balance(settings)
            return {"status": "green", "label": "Connected (Futures Wallet OK)", "latency_ms": ms}
        except Exception:
            cur_ip = await _get_public_ip()
            ip_hint = f" ({cur_ip})" if cur_ip else ""
            return {
                "status": "orange",
                "label": f"Key rejected — check your current IP{ip_hint} vs CoinDCX API key IP",
                "latency_ms": ms,
            }
    except Exception as exc:
        return {"status": "red", "label": str(exc)[:60], "latency_ms": None}


async def _check_telegram(settings: HubSettings) -> dict[str, Any]:
    token = settings.telegram_bot_token.strip()
    if not token:
        return {"status": "red", "label": "Bot token missing", "latency_ms": None}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(f"https://api.telegram.org/bot{token}/getMe")
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200 and resp.json().get("ok"):
            bot_name = resp.json()["result"].get("username", "bot")
            return {"status": "green", "label": f"@{bot_name}", "latency_ms": ms}
        return {"status": "red", "label": f"HTTP {resp.status_code}", "latency_ms": ms}
    except Exception as exc:
        return {"status": "red", "label": str(exc)[:60], "latency_ms": None}


async def _check_journal(settings: HubSettings) -> dict[str, Any]:
    repo = settings.journal_github_repo.strip()
    token = settings.journal_github_token.strip()
    if not repo or not token:
        return {"status": "yellow", "label": "Local cache only (GitHub repo/token unset)", "latency_ms": None}
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            is_private = resp.json().get("private", False)
            if not is_private:
                return {"status": "red", "label": "Refused: Repo must be Private", "latency_ms": ms}
            return {"status": "green", "label": f"Synced ({repo})", "latency_ms": ms}
        return {"status": "red", "label": f"GitHub HTTP {resp.status_code}", "latency_ms": ms}
    except Exception as exc:
        return {"status": "red", "label": str(exc)[:60], "latency_ms": None}


async def _check_market_feed() -> dict[str, Any]:
    """Use CoinDCX Public Market Data candles (works natively in India without VPN)."""
    t0 = time.perf_counter()
    url = "https://public.coindcx.com/market_data/candles?pair=B-BTC_USDT&interval=15m&limit=5"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url)
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, list) and len(data) > 0:
                return {"status": "green", "label": "CoinDCX Public Candles OK", "latency_ms": ms}
            return {"status": "yellow", "label": "CoinDCX returned empty candles", "latency_ms": ms}
        return {"status": "red", "label": f"CoinDCX Candles HTTP {resp.status_code}", "latency_ms": ms}
    except Exception as exc:
        return {"status": "red", "label": str(exc)[:60], "latency_ms": None}


async def check_all_health(offline_mock: bool = False) -> dict[str, Any]:
    settings = load_settings()
    if offline_mock:
        return {
            "gemini": {"status": "green" if settings.gemini_api_key else "yellow", "label": "Offline check", "latency_ms": 0},
            "coindcx": {"status": "green" if settings.coindcx_api_key else "yellow", "label": "Offline check", "latency_ms": 0},
            "telegram": {"status": "green" if settings.telegram_bot_token else "red", "label": "Offline check", "latency_ms": 0},
            "journal": {"status": "green" if settings.journal_github_repo else "yellow", "label": "Local cache OK", "latency_ms": 0},
            "market_feed": {"status": "green", "label": "CoinDCX Offline check", "latency_ms": 0},
        }

    return {
        "gemini": await _check_gemini(settings),
        "coindcx": await _check_coindcx(settings),
        "telegram": await _check_telegram(settings),
        "journal": await _check_journal(settings),
        "market_feed": await _check_market_feed(),
    }
