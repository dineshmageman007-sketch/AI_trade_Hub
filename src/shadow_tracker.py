from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from src.config import DATA_DIR, ensure_dirs

IST = timezone(timedelta(hours=5, minutes=30))
SHADOW_LOG_FILE = DATA_DIR / "shadow_log.json"


def _now_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _load_shadow_rows() -> list[dict[str, Any]]:
    ensure_dirs()
    if not SHADOW_LOG_FILE.exists():
        return []
    try:
        data = json.loads(SHADOW_LOG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_shadow_rows(rows: list[dict[str, Any]]) -> None:
    ensure_dirs()
    SHADOW_LOG_FILE.write_text(json.dumps(rows[:100], indent=2), encoding="utf-8")


def record_shadow_fill(
    symbol: str,
    direction: str,
    live_entry: float,
    paper_touch_price: float,
) -> dict[str, Any]:
    rows = _load_shadow_rows()
    slippage_pct = round(abs(live_entry - paper_touch_price) / max(paper_touch_price, 1e-6) * 100.0, 4)
    entry = {
        "id": f"{symbol.upper()}_{int(datetime.now(IST).timestamp())}",
        "symbol": symbol.upper(),
        "direction": direction,
        "opened_at_ist": _now_ist(),
        "live_entry": live_entry,
        "paper_entry": paper_touch_price,
        "entry_slippage_pct": slippage_pct,
        "status": "OPEN",
        "live_r": None,
        "paper_r": None,
        "close_reason": "",
    }
    rows.insert(0, entry)
    _save_shadow_rows(rows)
    return entry


def record_shadow_close(
    symbol: str,
    live_r: float,
    paper_r: float,
    close_reason: str,
) -> dict[str, Any] | None:
    rows = _load_shadow_rows()
    sym = symbol.upper()
    for row in rows:
        if row.get("symbol") == sym and row.get("status") == "OPEN":
            row["status"] = "CLOSED"
            row["closed_at_ist"] = _now_ist()
            row["live_r"] = round(live_r, 2)
            row["paper_r"] = round(paper_r, 2)
            row["r_drag"] = round(live_r - paper_r, 2)
            row["close_reason"] = close_reason
            _save_shadow_rows(rows)
            return row
    entry = {
        "id": f"{sym}_{int(datetime.now(IST).timestamp())}",
        "symbol": sym,
        "closed_at_ist": _now_ist(),
        "status": "CLOSED",
        "live_r": round(live_r, 2),
        "paper_r": round(paper_r, 2),
        "r_drag": round(live_r - paper_r, 2),
        "close_reason": close_reason,
    }
    rows.insert(0, entry)
    _save_shadow_rows(rows)
    return entry


def get_shadow_stats() -> dict[str, Any]:
    rows = _load_shadow_rows()
    closed = [r for r in rows if r.get("status") == "CLOSED" and r.get("live_r") is not None]
    avg_slip = round(sum(float(r.get("entry_slippage_pct") or 0.0) for r in rows) / len(rows), 4) if rows else 0.0
    total_live_r = round(sum(float(r.get("live_r") or 0.0) for r in closed), 2)
    total_paper_r = round(sum(float(r.get("paper_r") or 0.0) for r in closed), 2)
    return {
        "total_records": len(rows),
        "closed_count": len(closed),
        "avg_entry_slippage_pct": avg_slip,
        "total_live_r": total_live_r,
        "total_paper_r": total_paper_r,
        "net_r_drag": round(total_live_r - total_paper_r, 2),
        "recent": rows[:15],
    }
