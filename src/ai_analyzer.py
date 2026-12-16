from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import re
from pathlib import Path
from typing import Any

import httpx

from src.config import HubSettings, load_settings
from src.learning_memory import read_learnings
from src.prompt_manager import read_prompt
from src.risk_engine import TradeSetupInput, ValidatedSetup, validate_setup

JSON_CONTRACT_FOOTER = """
=== MACHINE-EXECUTABLE OUTPUT CONTRACT ===
At the end of your analysis, output ONE valid JSON object (wrapped in ```json ... ```) using this exact schema:

```json
{
  "decision": "TRADE or NO_TRADE",
  "no_trade_reason": "Required if NO_TRADE, else empty string",
  "symbol": "BTCUSDT",
  "direction": "LONG or SHORT",
  "order_type": "LIMIT",
  "entry_price": 0.0,
  "stop_loss": 0.0,
  "take_profit": 0.0,
  "tp1": null,
  "tp2": null,
  "score_before_trigger": 65,
  "score_after_trigger": 78,
  "valid_until_ist": "YYYY-MM-DD HH:MM IST",
  "atr_15m_pct": 0.45,
  "reason": "One-line summary of setup & liquidity",
  "trigger_rule": {
    "mode": "SEQUENCE",
    "conditions": [
      {"op": "IMMEDIATE", "timeframe": "15m", "description": "Resting Maker LIMIT order at structural level"}
    ]
  }
}
```
Allowed trigger `op` values: `IMMEDIATE`, `TOUCH_ABOVE`, `TOUCH_BELOW`, `CANDLE_CLOSE_ABOVE`, `CANDLE_CLOSE_BELOW`, `CANDLE_CLOSE_ABOVE_VWAP`, `CANDLE_CLOSE_BELOW_VWAP`, `RSI_ABOVE`, `RSI_BELOW`.

Trigger Guidance:
- `trigger_rule` decides when the Maker `LIMIT` order at `entry_price` is placed on the book.
- Use `IMMEDIATE` when placing a resting Maker `LIMIT` order directly at a structural pullback/liquidity level, or design a pre-entry confirmation (such as a sweep, candle close, VWAP, or RSI shift) that fires before or right around `entry_price` so the limit order is placed in time to get filled.
- Avoid post-entry conditions that only fire after price has already traveled far past `entry_price` toward `take_profit`.
"""


def build_prompt_for_screenshots(
    prompt_name: str,
    symbol: str,
    settings: HubSettings | None = None,
    daily_pnl_r: float = 0.0,
) -> str:
    settings = settings or load_settings()
    base_prompt = read_prompt(prompt_name)
    risk_1r_inr = round(settings.equity_inr * (settings.risk_per_trade_pct / 100.0), 2)
    risk_05r_inr = round(risk_1r_inr * 0.5, 2)
    ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M IST")
    context_block = (
        f"=== LIVE ACCOUNT & RISK CONTEXT ===\n"
        f"Current Date/Time (IST): {ist_now} (Use this exact year/date for valid_until_ist)\n"
        f"Target Symbol: {symbol.upper()}\n"
        f"Total Capital / Equity: INR {settings.equity_inr:.2f}\n"
        f"1.0R Risk Budget: INR {risk_1r_inr:.2f} ({settings.risk_per_trade_pct:.2f}%) | 0.5R Half-Risk: INR {risk_05r_inr:.2f}\n"
        f"Max Leverage Allowed: {settings.max_leverage}x | Min Net R:R: {settings.min_net_rr:.2f} | Daily Stop: {settings.daily_stop_r:.2f}R\n"
        f"Current Daily PnL: {daily_pnl_r:+.2f}R"
    )
    learnings_block = ""
    if getattr(settings, "learnings_enabled", True):
        l_txt = read_learnings()
        if l_txt:
            learnings_block = f"\n\n=== SEPARATE PLAYBOOK LEARNINGS (READ-ONLY) ===\n{l_txt}"
    return f"{base_prompt.strip()}\n\n{context_block}{learnings_block}\n{JSON_CONTRACT_FOOTER}"


def extract_json_block(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    raw = fenced.group(1) if fenced else ""
    if not raw:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            raw = text[start : end + 1]
    if not raw:
        raise ValueError("No JSON object found in AI response.")
    return json.loads(raw)


def parse_and_validate_ai_reply(
    raw_text: str,
    settings: HubSettings | None = None,
    daily_pnl_r: float = 0.0,
    consecutive_full_losses: int = 0,
    has_open_trade: bool = False,
    live_coindcx_price: float | None = None,
    live_atr_15m_pct: float | None = None,
    instrument_specs: dict[str, float] | None = None,
) -> dict[str, Any]:
    settings = settings or load_settings()
    parsed = extract_json_block(raw_text)
    decision = str(parsed.get("decision", "NO_TRADE")).upper()
    if decision != "TRADE":
        return {
            "decision": "NO_TRADE",
            "no_trade_reason": parsed.get("no_trade_reason") or parsed.get("reason") or "AI returned NO_TRADE.",
            "raw_json": parsed,
            "validated": None,
        }

    if live_coindcx_price and not parsed.get("coindcx_price"):
        parsed["coindcx_price"] = live_coindcx_price
    if live_atr_15m_pct is not None:
        parsed["atr_15m_pct"] = live_atr_15m_pct
    setup_input = TradeSetupInput.model_validate(parsed)
    validated: ValidatedSetup = validate_setup(
        setup_input,
        settings,
        daily_pnl_r=daily_pnl_r,
        consecutive_full_losses=consecutive_full_losses,
        has_open_trade=has_open_trade,
        instrument_specs=instrument_specs,
    )
    return {
        "decision": "TRADE" if validated.approved else "NO_TRADE",
        "no_trade_reason": "" if validated.approved else validated.reject_reason,
        "raw_json": parsed,
        "validated": validated.model_dump(),
    }


async def list_available_gemini_models(api_key: str) -> list[str]:
    key = api_key.strip()
    if not key:
        return []
    url = "https://generativelanguage.googleapis.com/v1beta/models"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url, headers={"x-goog-api-key": key})
        resp.raise_for_status()
        data = resp.json()
    models = []
    for m in data.get("models", []):
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods:
            name = m.get("name", "").replace("models/", "")
            if "gemini" in name:
                models.append(name)
    return models


def _pick_fallback_model(models: list[str], preferred: str) -> str | None:
    candidates = [
        m for m in models
        if m != preferred
        and "tts" not in m
        and "image" not in m
        and "transcribe" not in m
        and "robotics" not in m
        and "computer-use" not in m
        and "embedding" not in m
    ]
    if not candidates:
        return None
    for kw in (
        "4-hydrogen",
        "3.8-flash",
        "3.6-flash",
        "3-flash",
        "3.5-flash-lite",
        "3.1-flash-lite",
        "flash-latest",
        "flash",
    ):
        for m in candidates:
            if kw in m:
                return m
    return candidates[0]


async def run_gemini_api_with_screenshots(
    prompt_text: str,
    image_paths: list[Path],
    settings: HubSettings,
    meta_out: dict[str, Any] | None = None,
) -> str:
    key = settings.gemini_api_key.strip()
    if not key:
        raise ValueError("Gemini API key is missing. Add it in Settings & APIs or switch to Manual Bridge mode.")

    parts: list[dict[str, Any]] = [{"text": prompt_text}]
    for img_path in image_paths:
        if img_path.exists():
            ext = img_path.suffix.lower().lstrip(".")
            mime = "image/jpeg" if ext in ("jpg", "jpeg") else "image/png"
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})

    async def _call_model(model_id: str, use_search: bool = True) -> httpx.Response:
        clean_id = model_id.strip().replace("models/", "")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{clean_id}:generateContent"
        payload: dict[str, Any] = {
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": 0.2},
        }
        if use_search:
            payload["tools"] = [{"google_search": {}}]
        async with httpx.AsyncClient(timeout=60.0) as client:
            return await client.post(url, headers={"x-goog-api-key": key}, json=payload)

    target_model = settings.gemini_model or "gemini-4-hydrogen"
    used_model = target_model
    fallback_from: str | None = None
    resp = await _call_model(target_model, use_search=True)

    # Google AI Studio Free Tier has 0 quota for google_search grounding on Gemini 4 Hydrogen / 3.x
    # and returns HTTP 429 or 400 when tools=[{"google_search": {}}] is included. Retry without tools.
    if resp.status_code in (400, 429):
        resp = await _call_model(target_model, use_search=False)

    if resp.status_code in (404, 429, 500, 502, 503, 504):
        available = await list_available_gemini_models(key)
        fallback = _pick_fallback_model(available, target_model)
        if fallback:
            fallback_from = target_model
            used_model = fallback
            resp = await _call_model(fallback, use_search=True)
            if resp.status_code in (400, 429):
                resp = await _call_model(fallback, use_search=False)
        if resp.status_code == 404:
            tried = f"{target_model} (and fallback {fallback})" if fallback else target_model
            raise ValueError(
                f"Gemini model '{tried}' returned 404. Available models on your key: {', '.join(available[:8])}"
            )

    if resp.status_code != 200:
        try:
            err_msg = resp.json().get("error", {}).get("message", f"HTTP {resp.status_code}")
        except Exception:
            err_msg = f"Gemini HTTP {resp.status_code}"
        if fallback_from:
            err_msg = f"{err_msg} (after falling back from '{fallback_from}' to '{used_model}')"
        raise ValueError(err_msg)

    data = resp.json()
    candidates = data.get("candidates", [])
    if not candidates:
        raise ValueError("Gemini returned no candidates.")
    if meta_out is not None:
        meta_out["requested_model"] = target_model
        meta_out["used_model"] = used_model
        meta_out["fallback_from"] = fallback_from
    text_parts = [p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []) if "text" in p]
    return "\n".join(text_parts).strip()
