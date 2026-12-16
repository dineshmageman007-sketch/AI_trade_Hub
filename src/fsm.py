from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field

import time
from src.coindcx_client import (
    cancel_futures_order,
    close_futures_position,
    fetch_instrument_specs,
    floor_to_step,
    get_futures_order_status,
    get_futures_position,
    place_futures_order,
    reduce_futures_position,
    set_position_tpsl,
    to_coindcx_futures_pair,
)
from src.config import DATA_DIR, ensure_dirs, load_settings
from src.journal_api import TradeEntry, log_trade
from src.learning_memory import generate_post_trade_learning
from src.risk_engine import TradeSetupInput, ValidatedSetup, parse_valid_until_ist
from src.shadow_tracker import record_shadow_close, record_shadow_fill
from src.telegram_bot import format_setup_alert, send_telegram_alert
from src.trigger_dsl import MarketTick, evaluate_trigger

FSM_STATE_FILE = DATA_DIR / "fsm_state.json"
FSM_STATES_DIR = DATA_DIR / "fsm_states"
CORRELATED_MAJORS = {"BTCUSDT", "ETHUSDT", "SOLUSDT"}
IST = timezone(timedelta(hours=5, minutes=30))


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _now_ist_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


class FSMState(BaseModel):
    state: Literal["IDLE", "ARMED", "LIMIT_PLACED", "IN_POSITION", "CLOSED", "CANCELLED"] = "IDLE"
    daily_date_ist: str = Field(default_factory=_today_ist)
    daily_pnl_r: float = 0.0
    consecutive_full_losses: int = 0
    setup: ValidatedSetup | None = None
    completed_trigger_steps: list[bool] = Field(default_factory=list)
    armed_at_ms: int = 0
    post_arm_high: float | None = None
    post_arm_low: float | None = None
    last_known_price: float | None = None
    active_order_id: str = ""
    order_quantity: float = 0.0
    active_sl: float | None = None
    exit_retry_count: int = 0
    last_exit_error_ts: float = 0.0
    be_moved: bool = False
    tp1_hit: bool = False
    opened_at_ist: str = ""
    closed_at_ist: str = ""
    realized_r: float | None = None
    close_reason: str = ""
    events: list[str] = Field(default_factory=list)




def _is_setup_expired(valid_until_ist: str) -> bool:
    dt = parse_valid_until_ist(valid_until_ist)
    return dt is not None and datetime.now(IST) > dt


async def _attach_tpsl_or_emergency_exit(
    fsm: FSMState,
    tp_price: float | None,
    sl_price: float | None,
    settings,
) -> bool:
    setup = fsm.setup
    assert setup is not None
    pair = to_coindcx_futures_pair(setup.symbol)
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            await set_position_tpsl(pair, tp_price, sl_price, settings)
            return True
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(0.5)

    _append_event(fsm, f"URGENT: TP/SL ATTACH FAILED ({last_exc}) - attempting emergency close!")
    save_fsm(fsm)
    await send_telegram_alert(
        f"URGENT: Failed to attach TP/SL for {setup.symbol} ({last_exc}). Attempting emergency market close!"
    )
    if settings.trading_mode == "LIVE":
        try:
            qty = fsm.order_quantity or 0.0
            close_res = await close_futures_position(setup.symbol, setup.direction, qty, settings)
            pos = close_res.get("position") or {}
            close_px = float(pos.get("mark_price") or fsm.last_known_price or setup.entry_price)
            raw_move_pct = (
                (close_px - setup.entry_price) / setup.entry_price * 100.0
                if setup.direction == "LONG"
                else (setup.entry_price - close_px) / setup.entry_price * 100.0
            )
            fric = setup.win_friction_pct if raw_move_pct >= 0 else setup.loss_friction_pct
            em_r = round(((raw_move_pct - fric) / max(setup.net_sl_pct, 1e-6)) * setup.risk_r, 2)
            _append_event(fsm, f"Emergency close succeeded after TP/SL failure @ {close_px} ({em_r:+.2f}R).")
            await _close_trade(fsm, close_px, em_r, "TPSL_ATTACH_FAILED_CLOSED", already_exited=True)
        except Exception as close_exc:
            _append_event(fsm, f"CRITICAL: EMERGENCY CLOSE FAILED: {close_exc}")
            save_fsm(fsm)
            await send_telegram_alert(
                f"CRITICAL: BOTH TP/SL AND EMERGENCY CLOSE FAILED FOR {setup.symbol}! POSITION IS UNPROTECTED ON COINDCX: {close_exc}"
            )
    return False

def _append_event(fsm: FSMState, msg: str) -> None:
    if fsm.events:
        latest_body = fsm.events[0].split("] ", 1)[-1]
        if latest_body == msg:
            return
    fsm.events.insert(0, f"[{_now_ist_str()}] {msg}")
    fsm.events = fsm.events[:40]


def _fsm_file_for(symbol: str | None = None) -> Path:
    if symbol:
        return FSM_STATES_DIR / f"{symbol.upper()}.json"
    return FSM_STATE_FILE


def _apply_daily_reset(fsm: FSMState) -> bool:
    if fsm.daily_date_ist != _today_ist():
        fsm.daily_date_ist = _today_ist()
        fsm.daily_pnl_r = 0.0
        fsm.consecutive_full_losses = 0
        return True
    return False


def load_fsm(symbol: str | None = None) -> FSMState:
    ensure_dirs()
    target = _fsm_file_for(symbol)
    if target.exists():
        try:
            fsm = FSMState.model_validate(json.loads(target.read_text(encoding="utf-8")))
            if _apply_daily_reset(fsm):
                save_fsm(fsm, symbol=symbol)
            return fsm
        except Exception:
            pass
    fsm = FSMState()
    save_fsm(fsm, symbol=symbol)
    return fsm


def save_fsm(fsm: FSMState, symbol: str | None = None) -> FSMState:
    ensure_dirs()
    payload = json.dumps(fsm.model_dump(), indent=2)
    sym = (symbol or (fsm.setup.symbol if fsm.setup else "")).upper()
    if sym:
        (FSM_STATES_DIR / f"{sym}.json").write_text(payload, encoding="utf-8")
    if symbol is None or not sym:
        FSM_STATE_FILE.write_text(payload, encoding="utf-8")
    else:
        # Keep primary FSM_STATE_FILE synced if it tracks this same symbol or is idle
        try:
            if not FSM_STATE_FILE.exists():
                FSM_STATE_FILE.write_text(payload, encoding="utf-8")
            else:
                cur = json.loads(FSM_STATE_FILE.read_text(encoding="utf-8"))
                cur_sym = ((cur.get("setup") or {}).get("symbol") or "").upper()
                if cur_sym == sym or cur.get("state") in ("IDLE", "CLOSED", "CANCELLED"):
                    FSM_STATE_FILE.write_text(payload, encoding="utf-8")
        except Exception:
            FSM_STATE_FILE.write_text(payload, encoding="utf-8")
    return fsm


def load_all_fsms() -> dict[str, FSMState]:
    ensure_dirs()
    out: dict[str, FSMState] = {}
    for fp in sorted(FSM_STATES_DIR.glob("*.json")):
        try:
            fsm = FSMState.model_validate(json.loads(fp.read_text(encoding="utf-8")))
            if _apply_daily_reset(fsm):
                fp.write_text(json.dumps(fsm.model_dump(), indent=2), encoding="utf-8")
            out[fp.stem.upper()] = fsm
        except Exception:
            continue
    if FSM_STATE_FILE.exists():
        try:
            prim = FSMState.model_validate(json.loads(FSM_STATE_FILE.read_text(encoding="utf-8")))
            if prim.setup and prim.setup.symbol.upper() not in out:
                out[prim.setup.symbol.upper()] = prim
        except Exception:
            pass
    return out


def get_portfolio_summary() -> dict:
    all_fsms = load_all_fsms()
    active_states = ("ARMED", "LIMIT_PLACED", "IN_POSITION")
    active = {s: f for s, f in all_fsms.items() if f.state in active_states}
    in_pos = {s: f for s, f in all_fsms.items() if f.state == "IN_POSITION"}
    daily_r = round(sum(f.daily_pnl_r for f in all_fsms.values()), 2)
    if not all_fsms:
        daily_r = load_fsm().daily_pnl_r
    margin_used = round(sum((f.setup.capital_margin_inr if f.setup else 0.0) for f in active.values()), 2)
    return {
        "active_count": len(active),
        "in_position_count": len(in_pos),
        "active_symbols": sorted(active.keys()),
        "portfolio_daily_pnl_r": daily_r,
        "margin_used_inr": margin_used,
        "symbols": {s: f.model_dump() for s, f in all_fsms.items()},
    }


def check_portfolio_guardrails(setup: TradeSetupInput | ValidatedSetup, settings=None) -> tuple[bool, str]:
    settings = settings or load_settings()
    all_fsms = load_all_fsms()
    sym = setup.symbol.upper()
    active_states = ("ARMED", "LIMIT_PLACED", "IN_POSITION")
    if sym in all_fsms and all_fsms[sym].state in active_states:
        return False, f"Cannot arm {sym}: already {all_fsms[sym].state}."

    active_other = {s: f for s, f in all_fsms.items() if s != sym and f.state in active_states}
    max_pos = max(1, int(getattr(settings, "max_concurrent_positions", 2) or 2))
    if len(active_other) >= max_pos:
        return False, f"Portfolio cap reached ({len(active_other)}/{max_pos} active setups)."

    port_r = round(sum(f.daily_pnl_r for f in all_fsms.values()), 2)
    port_stop = float(getattr(settings, "portfolio_daily_stop_r", -2.0))
    if port_r <= port_stop:
        return False, f"Portfolio daily stop reached ({port_r:+.2f}R <= {port_stop:.2f}R)."

    if getattr(settings, "correlation_guard_enabled", True) and sym in CORRELATED_MAJORS:
        for other_sym, other_fsm in active_other.items():
            if other_sym in CORRELATED_MAJORS and other_fsm.setup and other_fsm.setup.direction == setup.direction:
                return False, f"Correlation guard: {other_sym} already active {setup.direction}."
    return True, "OK"


async def arm_setup_async(validated: ValidatedSetup) -> FSMState:
    fsm = arm_setup(validated)
    await send_telegram_alert(format_setup_alert("SETUP ARMED", validated.model_dump()))
    return fsm


def arm_setup(validated: ValidatedSetup) -> FSMState:
    if not validated.approved:
        raise ValueError(validated.reject_reason or "Setup is not approved.")
    settings = load_settings()
    ok_port, port_reason = check_portfolio_guardrails(validated, settings)
    if not ok_port:
        raise ValueError(port_reason)
    fsm = load_fsm(validated.symbol)
    if fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION"):
        raise ValueError(f"Cannot arm new setup while state is {fsm.state}.")

    steps = [False] * len(validated.trigger_rule.conditions)
    fsm.state = "ARMED"
    fsm.armed_at_ms = int(time.time() * 1000)
    fsm.post_arm_high = None
    fsm.post_arm_low = None
    fsm.last_known_price = None
    fsm.exit_retry_count = 0
    fsm.last_exit_error_ts = 0.0
    fsm.setup = validated
    fsm.completed_trigger_steps = steps
    fsm.active_order_id = ""
    fsm.order_quantity = 0.0
    fsm.active_sl = validated.stop_loss
    fsm.be_moved = False
    fsm.tp1_hit = False
    fsm.opened_at_ist = ""
    fsm.closed_at_ist = ""
    fsm.realized_r = None
    fsm.close_reason = ""
    _append_event(
        fsm,
        f"ARMED {validated.direction} {validated.symbol} | Entry {validated.entry_price} | SL {validated.stop_loss} | TP {validated.take_profit} | Net R:R {validated.net_rr}",
    )
    return save_fsm(fsm)


async def cancel_or_kill(reason: str = "Manual Cancel / Kill Switch", symbol: str | None = None) -> FSMState:
    if symbol and symbol.upper() == "ALL":
        last_fsm = load_fsm()
        for sym, f in load_all_fsms().items():
            if f.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION"):
                last_fsm = await cancel_or_kill(reason, symbol=sym)
        return last_fsm
    fsm = load_fsm(symbol)
    if fsm.state in ("IDLE", "CLOSED", "CANCELLED"):
        fsm.state = "IDLE"
        _append_event(fsm, f"Reset to IDLE ({reason}).")
        return save_fsm(fsm)

    if fsm.state == "IN_POSITION" and fsm.setup:
        settings = load_settings()
        qty = fsm.order_quantity or round(
            fsm.setup.position_notional_inr / max(fsm.setup.entry_price * float(settings.inr_per_usdt or 85.0), 1e-6),
            6,
        )
        try:
            close_res = await close_futures_position(fsm.setup.symbol, fsm.setup.direction, qty, settings)
        except Exception as exc:
            _append_event(fsm, f"URGENT: KILL FAILED - POSITION STILL OPEN: {exc}")
            save_fsm(fsm)
            await send_telegram_alert(
                f"URGENT: KILL FAILED for {fsm.setup.symbol} ({fsm.setup.direction})! Position may still be OPEN on CoinDCX: {exc}"
            )
            return fsm

        setup = fsm.setup
        pos = close_res.get("position") or {}
        close_px = float(pos.get("mark_price") or fsm.last_known_price or setup.entry_price)
        raw_move_pct = (
            (close_px - setup.entry_price) / setup.entry_price * 100.0
            if setup.direction == "LONG"
            else (setup.entry_price - close_px) / setup.entry_price * 100.0
        )
        fric = setup.win_friction_pct if raw_move_pct >= 0 else setup.loss_friction_pct
        realized_r = round(((raw_move_pct - fric) / max(setup.net_sl_pct, 1e-6)) * setup.risk_r, 2)
        return await _close_trade(fsm, close_px, realized_r, f"KILLED ({reason})", already_exited=True)

    if fsm.active_order_id:
        try:
            await cancel_futures_order(fsm.active_order_id)
            _append_event(fsm, f"Cancelled CoinDCX order {fsm.active_order_id}")
        except Exception as exc:
            _append_event(fsm, f"Order cancel warning: {exc}")

    fsm.state = "CANCELLED"
    fsm.closed_at_ist = _now_ist_str()
    fsm.close_reason = reason
    _append_event(fsm, f"CANCELLED: {reason}")
    save_fsm(fsm)
    if fsm.setup:
        await send_telegram_alert(format_setup_alert(f"CANCELLED ({reason})", fsm.setup.model_dump()))
    return fsm


def _tp_touched(setup: ValidatedSetup, tick: MarketTick) -> bool:
    high = tick.high if tick.high is not None else tick.price
    low = tick.low if tick.low is not None else tick.price
    if setup.direction == "LONG":
        return high >= setup.take_profit
    return low <= setup.take_profit


def _sl_touched(sl_price: float, direction: str, tick: MarketTick) -> bool:
    high = tick.high if tick.high is not None else tick.price
    low = tick.low if tick.low is not None else tick.price
    if direction == "LONG":
        return low <= sl_price
    return high >= sl_price


def _entry_touched(setup: ValidatedSetup, tick: MarketTick) -> bool:
    high = tick.high if tick.high is not None else tick.price
    low = tick.low if tick.low is not None else tick.price
    if setup.direction == "LONG":
        return low <= setup.entry_price
    return high >= setup.entry_price


async def process_tick(tick: MarketTick, symbol: str | None = None) -> FSMState:
    sym_key = (symbol or getattr(tick, "symbol", "") or "").upper() or None
    fsm = load_fsm(sym_key)
    setup = fsm.setup
    if setup is None or fsm.state in ("IDLE", "CLOSED", "CANCELLED"):
        return fsm

    settings = load_settings()
    fsm.last_known_price = tick.price
    cur_hi = tick.high if tick.high is not None else tick.price
    cur_lo = tick.low if tick.low is not None else tick.price
    fsm.post_arm_high = cur_hi if fsm.post_arm_high is None else max(fsm.post_arm_high, cur_hi)
    fsm.post_arm_low = cur_lo if fsm.post_arm_low is None else min(fsm.post_arm_low, cur_lo)

    # 1. Pre-fill invalidation: expiry, TP, or SL hit before fill -> immediate cancel
    if fsm.state in ("ARMED", "LIMIT_PLACED"):
        if _is_setup_expired(setup.valid_until_ist):
            return await cancel_or_kill("SETUP_EXPIRED", symbol=setup.symbol)
        if _tp_touched(setup, tick):
            return await cancel_or_kill("TP_BEFORE_FILL", symbol=setup.symbol)
        if _sl_touched(setup.stop_loss, setup.direction, tick):
            return await cancel_or_kill("SL_BEFORE_FILL", symbol=setup.symbol)

    # 2. ARMED -> Evaluate Trigger DSL & Route Order
    if fsm.state == "ARMED":
        triggered, updated_steps, note = evaluate_trigger(setup.trigger_rule, fsm.completed_trigger_steps, tick)
        fsm.completed_trigger_steps = updated_steps
        if not triggered:
            _append_event(fsm, note)
            return save_fsm(fsm)

        rate = float(settings.inr_per_usdt or 85.0)
        raw_qty = setup.position_notional_inr / max(setup.entry_price * rate, 1e-6)
        if settings.trading_mode == "LIVE":
            specs = await fetch_instrument_specs(setup.symbol)
            qty = floor_to_step(raw_qty, specs["quantity_increment"])
        else:
            qty = round(raw_qty, 6)
        fsm.order_quantity = qty
        try:
            order_res = await place_futures_order(
                symbol=setup.symbol,
                direction=setup.direction,
                order_type=setup.order_type,
                price=setup.entry_price,
                total_quantity=qty,
                leverage=setup.leverage,
                settings=settings,
            )
        except Exception as exc:
            return await cancel_or_kill(f"ORDER_PLACE_FAILED: {exc}", symbol=setup.symbol)

        fsm.active_order_id = order_res.get("order_id", "")
        if order_res.get("quantity"):
            fsm.order_quantity = float(order_res["quantity"])

        if setup.order_type == "MARKET":
            fsm.state = "IN_POSITION"
            fsm.opened_at_ist = _now_ist_str()
            fsm.post_arm_high = None
            fsm.post_arm_low = None
            fsm.armed_at_ms = int(time.time() * 1000)
            ok = await _attach_tpsl_or_emergency_exit(fsm, setup.take_profit, setup.stop_loss, settings)
            if not ok and settings.trading_mode == "LIVE":
                return load_fsm()
            _append_event(fsm, f"TRIGGERED & FILLED ({order_res['mode']}) @ {tick.price}")
            await send_telegram_alert(format_setup_alert("FILLED (MARKET)", setup.model_dump()))
            return save_fsm(fsm)

        fsm.state = "LIMIT_PLACED"
        _append_event(fsm, f"TRIGGERED -> LIMIT ORDER PLACED ({order_res['mode']} {fsm.active_order_id}) @ {setup.entry_price}")
        await send_telegram_alert(format_setup_alert("LIMIT ORDER PLACED", setup.model_dump()))

        if settings.trading_mode == "PAPER" and _entry_touched(setup, tick):
            fsm.state = "IN_POSITION"
            fsm.opened_at_ist = _now_ist_str()
            fsm.post_arm_high = None
            fsm.post_arm_low = None
            fsm.armed_at_ms = int(time.time() * 1000)
            await _attach_tpsl_or_emergency_exit(fsm, setup.take_profit, setup.stop_loss, settings)
            if settings.trading_mode == "LIVE" and getattr(settings, "shadow_paper_enabled", False):
                try:
                    record_shadow_fill(setup.symbol, setup.direction, setup.entry_price, tick.price)
                except Exception:
                    pass
            _append_event(fsm, f"LIMIT FILLED @ {setup.entry_price}")
            await send_telegram_alert(format_setup_alert("LIMIT FILLED -> IN POSITION", setup.model_dump()))
        return save_fsm(fsm)

    # 3. LIMIT_PLACED -> Check fill (reconcile with CoinDCX in LIVE mode)
    if fsm.state == "LIMIT_PLACED":
        filled = _entry_touched(setup, tick) if settings.trading_mode == "PAPER" else False
        if settings.trading_mode == "LIVE" and fsm.active_order_id:
            try:
                ost = await get_futures_order_status(fsm.active_order_id, setup.symbol, settings)
                st = ost.get("status", "")
                if st in ("filled", "partially_filled"):
                    filled = True
                elif st in ("cancelled", "rejected", "expired"):
                    return await cancel_or_kill(f"EXCHANGE_ORDER_{st.upper()}", symbol=setup.symbol)
                elif st == "unknown":
                    _append_event(fsm, f"Order {fsm.active_order_id} status unknown on CoinDCX; still monitoring.")
            except Exception as exc:
                _append_event(fsm, f"Order status reconciliation error: {exc}")
        if filled:
            fsm.state = "IN_POSITION"
            fsm.opened_at_ist = _now_ist_str()
            fsm.post_arm_high = None
            fsm.post_arm_low = None
            fsm.armed_at_ms = int(time.time() * 1000)
            ok = await _attach_tpsl_or_emergency_exit(fsm, setup.take_profit, setup.stop_loss, settings)
            if not ok and settings.trading_mode == "LIVE":
                return load_fsm()
            _append_event(fsm, f"LIMIT FILLED @ {setup.entry_price}")
            await send_telegram_alert(format_setup_alert("LIMIT FILLED -> IN POSITION", setup.model_dump()))
            return save_fsm(fsm)
        return save_fsm(fsm)

    # 4. IN_POSITION -> Monitor SL (conservative first), BE rule, TP1, TP
    if fsm.state == "IN_POSITION":
        active_sl = fsm.active_sl if fsm.active_sl is not None else setup.stop_loss

        if _sl_touched(active_sl, setup.direction, tick):
            realized = 0.0 if fsm.be_moved else -setup.risk_r
            if fsm.tp1_hit and setup.tp1 is not None:
                tp1_pct = abs(setup.tp1 - setup.entry_price) / setup.entry_price * 100.0
                tp1_r = ((tp1_pct - setup.win_friction_pct) / setup.net_sl_pct) * setup.risk_r
                realized = round(0.5 * tp1_r, 2)
            return await _close_trade(fsm, active_sl, realized, "BE_HIT" if fsm.be_moved else "SL_HIT")

        if setup.tp1 is not None and not fsm.tp1_hit:
            tp1_reached = (tick.high or tick.price) >= setup.tp1 if setup.direction == "LONG" else (tick.low or tick.price) <= setup.tp1
            if tp1_reached:
                half_qty = round((fsm.order_quantity or 0.0) * 0.5, 6)
                if settings.trading_mode == "LIVE" and half_qty > 0:
                    try:
                        red = await reduce_futures_position(setup.symbol, setup.direction, half_qty, settings)
                        closed_q = float(red.get("quantity") or 0.0)
                        if closed_q > 0:
                            fsm.order_quantity = round(max(0.0, (fsm.order_quantity or 0.0) - closed_q), 6)
                    except Exception as exc:
                        _append_event(fsm, f"TP1 partial reduce error: {exc}")
                fsm.tp1_hit = True
                fsm.be_moved = True
                be_offset = setup.entry_price * (setup.win_friction_pct / 100.0)
                fsm.active_sl = round(
                    setup.entry_price + be_offset if setup.direction == "LONG" else setup.entry_price - be_offset,
                    6,
                )
                ok = await _attach_tpsl_or_emergency_exit(fsm, setup.tp2 or setup.take_profit, fsm.active_sl, settings)
                if not ok and settings.trading_mode == "LIVE":
                    return load_fsm()
                _append_event(fsm, f"TP1 HIT @ {setup.tp1}: Closed 50%, SL moved to BE ({fsm.active_sl}).")
                await send_telegram_alert(format_setup_alert("TP1 HIT -> SL AT BE", setup.model_dump()))

        if not fsm.be_moved:
            move_pct = (
                (tick.price - setup.entry_price) / setup.entry_price * 100.0
                if setup.direction == "LONG"
                else (setup.entry_price - tick.price) / setup.entry_price * 100.0
            )
            unrealized_r = (move_pct - setup.win_friction_pct) / setup.net_sl_pct * setup.risk_r
            if unrealized_r >= 1.0 and tick.bos_in_favor:
                fsm.be_moved = True
                be_offset = setup.entry_price * (setup.win_friction_pct / 100.0)
                fsm.active_sl = round(
                    setup.entry_price + be_offset if setup.direction == "LONG" else setup.entry_price - be_offset,
                    6,
                )
                ok = await _attach_tpsl_or_emergency_exit(fsm, setup.take_profit, fsm.active_sl, settings)
                if not ok and settings.trading_mode == "LIVE":
                    return load_fsm()
                _append_event(fsm, f"BE RULE TRIGGERED (+1.0R + BOS): SL moved to {fsm.active_sl}.")
                await send_telegram_alert(format_setup_alert("SL MOVED TO BREAK-EVEN", setup.model_dump()))

        final_tp = setup.tp2 if setup.tp2 is not None else setup.take_profit
        tp_reached = (tick.high or tick.price) >= final_tp if setup.direction == "LONG" else (tick.low or tick.price) <= final_tp
        if tp_reached:
            realized = round(setup.risk_r * setup.net_rr, 2)
            return await _close_trade(fsm, final_tp, realized, "TP_HIT")

        return save_fsm(fsm)

    return fsm


async def _close_trade(
    fsm: FSMState,
    close_price: float,
    realized_r: float,
    reason: str,
    already_exited: bool = False,
) -> FSMState:
    setup = fsm.setup
    assert setup is not None
    settings = load_settings()
    if settings.trading_mode == "LIVE" and not already_exited:
        if fsm.exit_retry_count >= 5:
            return fsm
        try:
            pos = await get_futures_position(setup.symbol, settings)
            if pos:
                await close_futures_position(setup.symbol, setup.direction, fsm.order_quantity or 0.0, settings)
                _append_event(fsm, f"Verified & closed remaining LIVE position on {setup.symbol} ({reason}).")
            fsm.exit_retry_count = 0
        except Exception as exc:
            fsm.exit_retry_count += 1
            now_ts = time.time()
            should_alert = (now_ts - fsm.last_exit_error_ts) >= 30.0 or fsm.exit_retry_count >= 5
            if should_alert:
                fsm.last_exit_error_ts = now_ts
            _append_event(fsm, f"URGENT: EXIT FAILED ({fsm.exit_retry_count}/5) ON {reason}: {exc}")
            save_fsm(fsm)
            if should_alert:
                cap_note = " AUTO-RETRY PAUSED — close manually on CoinDCX!" if fsm.exit_retry_count >= 5 else ""
                await send_telegram_alert(
                    f"URGENT: {reason} triggered for {setup.symbol} but CoinDCX exit FAILED ({fsm.exit_retry_count}/5): {exc}.{cap_note}"
                )
            return fsm
    fsm.state = "CLOSED"
    fsm.closed_at_ist = _now_ist_str()
    fsm.realized_r = realized_r
    fsm.close_reason = reason
    fsm.daily_pnl_r = round(fsm.daily_pnl_r + realized_r, 2)
    if realized_r <= -0.95:
        fsm.consecutive_full_losses += 1
    elif realized_r > 0:
        fsm.consecutive_full_losses = 0

    _append_event(fsm, f"CLOSED ({reason}) @ {close_price} | Realized: {realized_r:+.2f}R | Daily: {fsm.daily_pnl_r:+.2f}R")
    save_fsm(fsm)
    await send_telegram_alert(
        format_setup_alert(
            f"CLOSED ({reason})",
            setup.model_dump(),
            extra=f"Close: <code>{close_price}</code> | Realized: <b>{realized_r:+.2f}R</b> | Daily: <b>{fsm.daily_pnl_r:+.2f}R</b>",
        )
    )

    if settings.trading_mode == "LIVE" and getattr(settings, "shadow_paper_enabled", False):
        try:
            record_shadow_close(setup.symbol, realized_r, realized_r, reason)
        except Exception:
            pass

    if getattr(settings, "learnings_enabled", True) and getattr(settings, "learnings_auto_review", True):
        try:
            await generate_post_trade_learning(
                symbol=setup.symbol,
                direction=setup.direction,
                entry_price=setup.entry_price,
                close_price=close_price,
                realized_r=realized_r,
                close_reason=reason,
                setup_reason=setup.reason,
                settings=settings,
            )
        except Exception:
            pass

    if settings.trading_mode in ("PAPER", "LIVE"):
        try:
            await log_trade(
                TradeEntry(
                    date=_today_ist(),
                    dur="Intraday",
                    mkt=setup.market_category,
                    type="Long" if setup.direction == "LONG" else "Short",
                    exit="Maker" if reason == "TP_HIT" else "Taker",
                    cap=str(setup.capital_margin_inr),
                    lev=str(setup.leverage),
                    open=str(setup.entry_price),
                    close=str(close_price),
                    fund="0",
                    reason=f"[{settings.trading_mode}] {reason} ({realized_r:+.2f}R) - {setup.reason[:40]}",
                    conf=str(setup.score_after_trigger),
                    ratio=str(setup.net_rr),
                )
            )
        except Exception as exc:
            _append_event(fsm, f"Journal auto-log warning: {exc}")
            save_fsm(fsm)
    return fsm
