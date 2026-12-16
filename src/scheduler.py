from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any

from src.ai_analyzer import (
    build_prompt_for_screenshots,
    parse_and_validate_ai_reply,
    run_gemini_api_with_screenshots,
)
from src.chart_renderer import generate_4tf_charts
from src.coindcx_client import fetch_instrument_specs
from src.config import load_settings
from src.fsm import arm_setup_async, get_portfolio_summary, load_fsm
from src.regime_gate import evaluate_regime
from src.live_poller import compute_atr_pct, fetch_live_candles
from src.market_data import get_uploads_dir
from src.risk_engine import ValidatedSetup

_sched_lock = asyncio.Lock()
_sched_state: dict[str, Any] = {
    "running": False,
    "last_run_at": "",
    "last_outcome": "Never run",
    "last_symbol": "",
    "last_model": "",
    "next_run_ts": 0.0,
    "last_fired_slot": "",
    "last_config_sig": "",
    "generated_charts": [],
}


def parse_fixed_times(raw: str) -> list[tuple[int, int]]:
    slots: set[tuple[int, int]] = set()
    for part in (raw or "").replace(";", ",").split(","):
        token = part.strip()
        if ":" not in token:
            continue
        try:
            hh_s, mm_s = token.split(":", 1)
            hh, mm = int(hh_s), int(mm_s)
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                slots.add((hh, mm))
        except ValueError:
            continue
    return sorted(slots)


def compute_next_fixed_dt(slots: list[tuple[int, int]], now: datetime | None = None) -> datetime | None:
    if not slots:
        return None
    now = now or datetime.now()
    for hh, mm in slots:
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now:
            return cand
    hh, mm = slots[0]
    tomorrow = now + timedelta(days=1)
    return tomorrow.replace(hour=hh, minute=mm, second=0, microsecond=0)


def reset_scheduler_timer() -> None:
    settings = load_settings()
    if settings.auto_schedule_mode == "INTERVAL":
        interval_sec = max(5, int(settings.auto_schedule_interval_min or 60)) * 60
        _sched_state["next_run_ts"] = time.time() + interval_sec
    else:
        _sched_state["next_run_ts"] = 0.0
    _sched_state["last_config_sig"] = (
        f"{settings.auto_schedule_enabled}|{settings.auto_schedule_mode}|"
        f"{settings.auto_schedule_interval_min}|{settings.auto_schedule_fixed_times}"
    )


def get_scheduler_status() -> dict[str, Any]:
    settings = load_settings()
    fsm = load_fsm()
    now = datetime.now()
    now_ts = time.time()

    next_label = "OFF"
    if settings.auto_schedule_enabled:
        if settings.analysis_mode != "FULL_AUTO_API":
            next_label = "Paused (Manual Bridge Mode)"
        elif fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION"):
            next_label = f"Paused ({fsm.state})"
        elif settings.auto_schedule_mode == "INTERVAL":
            rem = max(0, int(_sched_state["next_run_ts"] - now_ts)) if _sched_state["next_run_ts"] else 0
            mins, secs = divmod(rem, 60)
            hrs, mins = divmod(mins, 60)
            if hrs > 0:
                next_label = f"in {hrs}h {mins}m"
            elif mins > 0:
                next_label = f"in {mins}m {secs:02d}s"
            else:
                next_label = f"in {secs}s"
        else:
            slots = parse_fixed_times(settings.auto_schedule_fixed_times)
            nxt = compute_next_fixed_dt(slots, now)
            if nxt is None:
                next_label = "No valid HH:MM times"
            elif nxt.date() == now.date():
                next_label = f"Today {nxt.strftime('%H:%M')}"
            else:
                next_label = f"Tomorrow {nxt.strftime('%H:%M')}"

    return {
        "enabled": settings.auto_schedule_enabled,
        "mode": settings.auto_schedule_mode,
        "interval_min": settings.auto_schedule_interval_min,
        "fixed_times": settings.auto_schedule_fixed_times,
        "symbol": settings.auto_schedule_symbol,
        "running": _sched_state["running"],
        "next_label": next_label,
        "last_run_at": _sched_state["last_run_at"],
        "last_outcome": _sched_state["last_outcome"],
        "last_symbol": _sched_state["last_symbol"],
        "last_model": _sched_state["last_model"],
        "generated_charts": _sched_state["generated_charts"],
    }


async def run_scheduled_analysis_once(force: bool = False, symbol_override: str | None = None) -> dict[str, Any]:
    if _sched_lock.locked():
        return {"status": "busy", "message": "Analysis already running."}

    async with _sched_lock:
        settings = load_settings()
        symbol = (symbol_override or settings.auto_schedule_symbol or "BTCUSDT").upper()
        fsm = load_fsm(symbol)
        now_str = datetime.now().strftime("%H:%M:%S")
        _sched_state["last_run_at"] = now_str
        _sched_state["last_symbol"] = symbol

        if settings.analysis_mode != "FULL_AUTO_API":
            msg = "Skipped (Switch to Full Auto API mode)"
            _sched_state["last_outcome"] = msg
            return {"status": "skipped", "message": msg}

        if not force and fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION"):
            msg = f"Skipped (Setup already {fsm.state})"
            _sched_state["last_outcome"] = msg
            return {"status": "skipped", "message": msg}

        port = get_portfolio_summary()
        if port["portfolio_daily_pnl_r"] <= settings.portfolio_daily_stop_r or fsm.daily_pnl_r <= settings.daily_stop_r or fsm.consecutive_full_losses >= 2:
            msg = "Skipped (Daily risk limit reached)"
            _sched_state["last_outcome"] = msg
            return {"status": "skipped", "message": msg}

        if not force and getattr(settings, "regime_gate_enabled", True):
            try:
                c15_gate = await fetch_live_candles(symbol, "15m", limit=30)
                gate = evaluate_regime(c15_gate, settings)
                if not gate["passed"]:
                    msg = f"Skipped by Regime Gate: {gate['reason']}"
                    _sched_state["last_outcome"] = msg
                    return {"status": "skipped", "message": msg, "regime": gate}
            except Exception:
                pass

        _sched_state["running"] = True
        try:
            uploads_dir = get_uploads_dir()
            for old in uploads_dir.glob("*"):
                if old.is_file():
                    old.unlink()

            saved_paths = await generate_4tf_charts(symbol, limit=150)
            chart_urls = [f"/api/uploads/{p.name}" for p in saved_paths]
            _sched_state["generated_charts"] = chart_urls

            prompt_text = build_prompt_for_screenshots(
                settings.active_prompt,
                symbol,
                settings=settings,
                daily_pnl_r=fsm.daily_pnl_r,
            )
            model_meta: dict[str, Any] = {}
            raw_reply = await run_gemini_api_with_screenshots(
                prompt_text,
                saved_paths,
                settings,
                meta_out=model_meta,
            )
            used_model = model_meta.get("used_model") or settings.gemini_model
            fb_from = model_meta.get("fallback_from")
            model_tag = f"{fb_from} -> {used_model}" if fb_from else used_model
            _sched_state["last_model"] = model_tag

            live_px, live_atr, inst_specs = None, None, None
            try:
                c15 = await fetch_live_candles(symbol, "15m", limit=20)
                if c15:
                    live_px = c15[-1]["close"]
                    live_atr = compute_atr_pct(c15, 14)
            except Exception:
                pass
            if settings.trading_mode == "LIVE":
                try:
                    inst_specs = await fetch_instrument_specs(symbol)
                except Exception:
                    pass
            has_open = fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
            result = parse_and_validate_ai_reply(
                raw_reply,
                settings=settings,
                daily_pnl_r=fsm.daily_pnl_r,
                consecutive_full_losses=fsm.consecutive_full_losses,
                has_open_trade=has_open,
                live_coindcx_price=live_px,
                live_atr_15m_pct=live_atr,
                instrument_specs=inst_specs,
            )

            if result["validated"] and result["validated"]["approved"]:
                v = result["validated"]
                await arm_setup_async(ValidatedSetup.model_validate(v))
                msg = f"ARMED {v['direction']} {symbol} @ {v['entry_price']} ({model_tag})"
                _sched_state["last_outcome"] = msg
                return {"status": "armed", "message": msg, "generated_charts": chart_urls}
            else:
                reason = result.get("no_trade_reason") or "NO TRADE"
                msg = f"NO TRADE: {reason[:90]} ({model_tag})"
                _sched_state["last_outcome"] = msg
                return {"status": "no_trade", "message": msg, "generated_charts": chart_urls}
        except Exception as exc:
            msg = f"Error: {str(exc)[:110]}"
            _sched_state["last_outcome"] = msg
            return {"status": "error", "message": msg}
        finally:
            _sched_state["running"] = False


async def auto_analysis_scheduler_loop(stop_event: asyncio.Event) -> None:
    reset_scheduler_timer()
    while not stop_event.is_set():
        try:
            settings = load_settings()
            sig = (
                f"{settings.auto_schedule_enabled}|{settings.auto_schedule_mode}|"
                f"{settings.auto_schedule_interval_min}|{settings.auto_schedule_fixed_times}"
            )
            if sig != _sched_state["last_config_sig"]:
                reset_scheduler_timer()

            if settings.auto_schedule_enabled and settings.analysis_mode == "FULL_AUTO_API":
                now_ts = time.time()
                if settings.auto_schedule_mode == "INTERVAL":
                    if _sched_state["next_run_ts"] <= 0:
                        reset_scheduler_timer()
                    elif now_ts >= _sched_state["next_run_ts"]:
                        interval_sec = max(5, int(settings.auto_schedule_interval_min or 60)) * 60
                        _sched_state["next_run_ts"] = now_ts + interval_sec
                        await run_scheduled_analysis_once(force=False)
                else:
                    now = datetime.now()
                    slots = parse_fixed_times(settings.auto_schedule_fixed_times)
                    cur_hm = (now.hour, now.minute)
                    slot_key = now.strftime("%Y-%m-%d %H:%M")
                    if cur_hm in slots and _sched_state["last_fired_slot"] != slot_key:
                        _sched_state["last_fired_slot"] = slot_key
                        await run_scheduled_analysis_once(force=False)
        except Exception:
            pass

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            pass
