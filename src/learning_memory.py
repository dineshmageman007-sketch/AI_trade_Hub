from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from src.config import DATA_DIR, HubSettings, ensure_dirs, load_settings

IST = timezone(timedelta(hours=5, minutes=30))
LEARNINGS_MD_FILE = DATA_DIR / "ai_learnings.md"
LEARNINGS_JSON_FILE = DATA_DIR / "ai_learnings.json"


def _now_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M IST")


def read_learnings(max_chars: int = 2400) -> str:
    ensure_dirs()
    if not LEARNINGS_MD_FILE.exists():
        return ""
    txt = LEARNINGS_MD_FILE.read_text(encoding="utf-8").strip()
    if not txt:
        return ""
    if len(txt) > max_chars:
        return "...\n" + txt[-max_chars:]
    return txt


def save_learnings_text(text: str) -> str:
    ensure_dirs()
    cleaned = (text or "").strip()
    LEARNINGS_MD_FILE.write_text(cleaned + ("\n" if cleaned else ""), encoding="utf-8")
    return cleaned


def list_learning_entries() -> list[dict[str, Any]]:
    ensure_dirs()
    if not LEARNINGS_JSON_FILE.exists():
        return []
    try:
        data = json.loads(LEARNINGS_JSON_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_learning(lesson: str, symbol: str = "", realized_r: float | None = None, source: str = "auto") -> dict[str, Any]:
    ensure_dirs()
    clean = " ".join((lesson or "").strip().split())
    if not clean:
        raise ValueError("Learning text cannot be empty.")
    ts = _now_ist()
    entries = list_learning_entries()
    entry = {
        "timestamp_ist": ts,
        "symbol": symbol.upper() if symbol else "",
        "realized_r": realized_r,
        "source": source,
        "lesson": clean,
    }
    entries.insert(0, entry)
    entries = entries[:60]
    LEARNINGS_JSON_FILE.write_text(json.dumps(entries, indent=2), encoding="utf-8")

    tag = f"[{ts}]"
    if symbol:
        tag += f" [{symbol.upper()}]"
    if realized_r is not None:
        tag += f" [{realized_r:+.2f}R]"
    line = f"- {tag} {clean}"
    existing = LEARNINGS_MD_FILE.read_text(encoding="utf-8").strip() if LEARNINGS_MD_FILE.exists() else ""
    if not existing:
        header = "# AI Trade Hub — Separate Playbook Learnings\n# (Appended as read-only context; main prompt is never modified.)\n\n"
        LEARNINGS_MD_FILE.write_text(header + line + "\n", encoding="utf-8")
    else:
        lines = existing.splitlines()
        lines.append(line)
        # Keep header + most recent 40 lessons
        if len(lines) > 45:
            lines = lines[:3] + lines[-40:]
        LEARNINGS_MD_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return entry


def clear_learnings() -> None:
    ensure_dirs()
    if LEARNINGS_MD_FILE.exists():
        LEARNINGS_MD_FILE.unlink()
    if LEARNINGS_JSON_FILE.exists():
        LEARNINGS_JSON_FILE.unlink()


async def generate_post_trade_learning(
    *,
    symbol: str,
    direction: str,
    entry_price: float,
    close_price: float,
    realized_r: float,
    close_reason: str,
    setup_reason: str = "",
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    """Generate a concise post-trade lesson into ai_learnings.md (never touches main prompt)."""
    settings = settings or load_settings()
    lesson = ""
    api_key = (settings.gemini_api_key or "").strip()
    if api_key and settings.learnings_auto_review:
        prompt = (
            "You are reviewing a completed crypto futures trade. Write ONE crisp, actionable 1-sentence trading lesson "
            "(max 28 words, no markdown headers) based on the outcome:\n"
            f"Symbol: {symbol} | Direction: {direction} | Entry: {entry_price} | Close: {close_price} | "
            f"Outcome: {realized_r:+.2f}R ({close_reason}) | Setup Rationale: {setup_reason}"
        )
        model = (settings.gemini_model or "gemini-2.5-flash").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                )
                if resp.status_code == 200:
                    cands = resp.json().get("candidates", [])
                    if cands:
                        parts = cands[0].get("content", {}).get("parts", [])
                        lesson = " ".join(p.get("text", "") for p in parts).strip()
        except Exception:
            lesson = ""

    if not lesson:
        outcome_word = "worked" if realized_r > 0 else ("scratched at BE" if abs(realized_r) < 0.05 else "failed")
        lesson = (
            f"{direction} {symbol} {outcome_word} ({realized_r:+.2f}R via {close_reason}); "
            f"context: {setup_reason[:90] or 'N/A'}."
        )
    return append_learning(lesson, symbol=symbol, realized_r=realized_r, source="post_trade")
