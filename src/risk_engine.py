from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.coindcx_client import floor_to_step, get_min_order_qty
from src.config import HubSettings

COMMODITY_SYMBOLS = {"XAU", "XAG", "CL", "BZ", "NATGAS", "XAUUSDT", "XAGUSDT", "CLUSDT", "BZUSDT", "NATGASUSDT"}


class TriggerCondition(BaseModel):
    op: Literal[
        "IMMEDIATE",
        "TOUCH_ABOVE",
        "TOUCH_BELOW",
        "CANDLE_CLOSE_ABOVE",
        "CANDLE_CLOSE_BELOW",
        "CANDLE_CLOSE_ABOVE_VWAP",
        "CANDLE_CLOSE_BELOW_VWAP",
        "RSI_ABOVE",
        "RSI_BELOW",
    ]
    timeframe: Literal["5m", "15m", "1h", "1d"] = "15m"
    value: float | None = None
    description: str = ""


class TriggerSpec(BaseModel):
    mode: Literal["ALL", "ANY", "SEQUENCE"] = "SEQUENCE"
    conditions: list[TriggerCondition] = Field(default_factory=list)


class TradeSetupInput(BaseModel):
    symbol: str
    direction: Literal["LONG", "SHORT"]
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    entry_price: float
    stop_loss: float
    take_profit: float
    tp1: float | None = None
    tp2: float | None = None
    score_before_trigger: int = Field(ge=0, le=100, default=60)
    score_after_trigger: int = Field(ge=0, le=100, default=75)
    valid_until_ist: str = ""
    atr_15m_pct: float | None = None
    reference_price: float | None = None
    coindcx_price: float | None = None
    trigger_rule: TriggerSpec = Field(default_factory=TriggerSpec)
    reason: str = "AI Trade Analyst v14.2"


class ValidatedSetup(BaseModel):
    approved: bool
    reject_reason: str = ""
    symbol: str
    market_category: Literal["Coins", "Commodities"]
    direction: Literal["LONG", "SHORT"]
    order_type: Literal["LIMIT", "MARKET"]
    entry_price: float
    stop_loss: float
    take_profit: float
    tp1: float | None = None
    tp2: float | None = None
    basis_shifted: bool = False
    basis_pct: float = 0.0
    risk_r: float
    risk_amount_inr: float
    raw_sl_pct: float
    loss_friction_pct: float
    win_friction_pct: float
    net_sl_pct: float
    net_reward_pct: float
    net_rr: float
    raw_rr: float
    position_notional_inr: float
    leverage: int
    capital_margin_inr: float
    score_before_trigger: int
    score_after_trigger: int
    valid_until_ist: str
    trigger_rule: TriggerSpec
    reason: str



IST_TZ = timezone(timedelta(hours=5, minutes=30))


def parse_valid_until_ist(raw: str) -> datetime | None:
    cleaned = (raw or "").replace("IST", "").strip()
    if not cleaned or cleaned.startswith("YYYY"):
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=IST_TZ)
        except ValueError:
            continue
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            t = datetime.strptime(cleaned, fmt)
            now = datetime.now(IST_TZ)
            return now.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
        except ValueError:
            continue
    return None

def is_commodity(symbol: str) -> bool:
    s = symbol.upper().replace(".P", "").replace("/", "")
    return s in COMMODITY_SYMBOLS or any(s.startswith(c) for c in ("XAU", "XAG", "CL", "BZ", "NATGAS"))


def validate_setup(
    setup: TradeSetupInput,
    settings: HubSettings,
    daily_pnl_r: float = 0.0,
    consecutive_full_losses: int = 0,
    has_open_trade: bool = False,
    instrument_specs: dict[str, float] | None = None,
) -> ValidatedSetup:
    commodity = is_commodity(setup.symbol)
    mkt_cat: Literal["Coins", "Commodities"] = "Commodities" if commodity else "Coins"
    win_fric = 0.0004 if commodity else 0.0005
    loss_fric = 0.0004 if commodity else 0.0010

    def _reject(msg: str, entry: float, sl: float, tp: float, raw_sl: float = 0.0, net_rr: float = 0.0) -> ValidatedSetup:
        return ValidatedSetup(
            approved=False,
            reject_reason=msg,
            symbol=setup.symbol.upper(),
            market_category=mkt_cat,
            direction=setup.direction,
            order_type=setup.order_type,
            entry_price=round(entry, 6),
            stop_loss=round(sl, 6),
            take_profit=round(tp, 6),
            tp1=setup.tp1,
            tp2=setup.tp2,
            risk_r=0.0,
            risk_amount_inr=0.0,
            raw_sl_pct=round(raw_sl * 100, 4),
            loss_friction_pct=round(loss_fric * 100, 4),
            win_friction_pct=round(win_fric * 100, 4),
            net_sl_pct=0.0,
            net_reward_pct=0.0,
            net_rr=round(net_rr, 2),
            raw_rr=0.0,
            position_notional_inr=0.0,
            leverage=1,
            capital_margin_inr=0.0,
            score_before_trigger=setup.score_before_trigger,
            score_after_trigger=setup.score_after_trigger,
            valid_until_ist=setup.valid_until_ist,
            trigger_rule=setup.trigger_rule,
            reason=setup.reason,
        )

    # 0. Expiry check (reject hallucinated past valid_until_ist at validation time)
    exp_dt = parse_valid_until_ist(setup.valid_until_ist)
    if exp_dt is not None and datetime.now(IST_TZ) > exp_dt:
        return _reject(
            f"Setup already expired (valid_until_ist '{setup.valid_until_ist}' is in the past).",
            setup.entry_price, setup.stop_loss, setup.take_profit,
        )

    # 1. Circuit breakers
    if has_open_trade:
        return _reject("Circuit breaker: Max 1 open/armed trade at a time.", setup.entry_price, setup.stop_loss, setup.take_profit)
    if daily_pnl_r <= settings.daily_stop_r:
        return _reject(f"Daily stop hit ({daily_pnl_r:.2f}R <= {settings.daily_stop_r:.2f}R).", setup.entry_price, setup.stop_loss, setup.take_profit)
    if consecutive_full_losses >= 2:
        return _reject("Daily stop hit: 2 consecutive -1.0R losses.", setup.entry_price, setup.stop_loss, setup.take_profit)

    # 2. Score tier check
    if setup.score_after_trigger < 55:
        return _reject(f"Score after trigger {setup.score_after_trigger} < 55 (NO TRADE).", setup.entry_price, setup.stop_loss, setup.take_profit)
    risk_r = 1.0 if setup.score_after_trigger >= 70 else 0.5
    risk_amount = settings.equity_inr * (settings.risk_per_trade_pct / 100.0) * risk_r

    # 2b. Trigger Sanity Guard: reject LIMIT triggers already >25% of the way from entry toward TP
    if setup.order_type == "LIMIT":
        tp_dist = abs(setup.take_profit - setup.entry_price)
        if tp_dist > 0:
            for cond in setup.trigger_rule.conditions:
                if cond.op in ("TOUCH_ABOVE", "TOUCH_BELOW", "CANDLE_CLOSE_ABOVE", "CANDLE_CLOSE_BELOW") and cond.value is not None:
                    if setup.direction == "SHORT" and cond.value < setup.entry_price:
                        prog = (setup.entry_price - cond.value) / tp_dist
                        if prog > 0.35:
                            return _reject(
                                f"Invalid trigger: SHORT trigger {cond.value} is already {prog * 100:.0f}% toward TP ({setup.take_profit}).",
                                setup.entry_price, setup.stop_loss, setup.take_profit,
                            )
                    if setup.direction == "LONG" and cond.value > setup.entry_price:
                        prog = (cond.value - setup.entry_price) / tp_dist
                        if prog > 0.35:
                            return _reject(
                                f"Invalid trigger: LONG trigger {cond.value} is already {prog * 100:.0f}% toward TP ({setup.take_profit}).",
                                setup.entry_price, setup.stop_loss, setup.take_profit,
                            )

    # 3. CoinDCX basis offset auto-shift (> 0.1%)
    entry = setup.entry_price
    sl = setup.stop_loss
    tp = setup.take_profit
    tp1 = setup.tp1
    tp2 = setup.tp2
    trigger_rule = setup.trigger_rule.model_copy(deep=True)
    basis_shifted = False
    basis_pct = 0.0

    if setup.reference_price and setup.coindcx_price and setup.reference_price > 0:
        delta = setup.coindcx_price - setup.reference_price
        basis_pct = (delta / setup.reference_price) * 100.0
        if abs(basis_pct) > 0.1:
            basis_shifted = True
            entry += delta
            sl += delta
            tp += delta
            if tp1 is not None:
                tp1 += delta
            if tp2 is not None:
                tp2 += delta
            for cond in trigger_rule.conditions:
                if cond.value is not None and cond.op in (
                    "TOUCH_ABOVE",
                    "TOUCH_BELOW",
                    "CANDLE_CLOSE_ABOVE",
                    "CANDLE_CLOSE_BELOW",
                ):
                    cond.value += delta

    # 4. Directional geometry check
    if entry <= 0:
        return _reject("Entry price must be > 0.", entry, sl, tp)
    if setup.direction == "LONG":
        if not (sl < entry < tp):
            return _reject("Invalid LONG geometry: require SL < Entry < TP.", entry, sl, tp)
        raw_sl_pct = (entry - sl) / entry
        raw_tp_pct = (tp - entry) / entry
    else:
        if not (tp < entry < sl):
            return _reject("Invalid SHORT geometry: require TP < Entry < SL.", entry, sl, tp)
        raw_sl_pct = (sl - entry) / entry
        raw_tp_pct = (entry - tp) / entry

    # Blended TP if TP1/TP2 provided
    if tp1 is not None and tp2 is not None:
        if setup.direction == "LONG":
            r1 = (tp1 - entry) / entry
            r2 = (tp2 - entry) / entry
        else:
            r1 = (entry - tp1) / entry
            r2 = (entry - tp2) / entry
        raw_tp_pct = 0.5 * r1 + 0.5 * r2

    # 5. Structural Stop Floor (>= 0.40% and >= 0.8x 15m ATR)
    if raw_sl_pct < 0.0040:
        return _reject(f"Structural stop floor failed: Raw SL {raw_sl_pct*100:.2f}% < 0.40%.", entry, sl, tp, raw_sl_pct)
    if setup.atr_15m_pct is not None and raw_sl_pct < 0.8 * (setup.atr_15m_pct / 100.0):
        return _reject(
            f"Noise-prone stop: Raw SL {raw_sl_pct*100:.2f}% < 0.8x 15m ATR ({0.8*setup.atr_15m_pct:.2f}%).",
            entry, sl, tp, raw_sl_pct,
        )

    # 6. TP distance >= 4x Loss Friction
    if raw_tp_pct < 4.0 * loss_fric:
        return _reject(f"TP too close: Raw TP {raw_tp_pct*100:.2f}% < 4x Loss Friction ({loss_fric*400:.2f}%).", entry, sl, tp, raw_sl_pct)

    # 7. Net R:R Filter
    net_sl_pct = raw_sl_pct + loss_fric
    net_reward_pct = raw_tp_pct - win_fric
    net_rr = net_reward_pct / net_sl_pct
    raw_rr = raw_tp_pct / raw_sl_pct

    if net_rr < settings.min_net_rr:
        return _reject(
            f"Net R:R {net_rr:.2f} < minimum {settings.min_net_rr:.2f} after CoinDCX fees + GST.",
            entry, sl, tp, raw_sl_pct, net_rr,
        )

    # 8. Position Notional & Lowest Whole-Number Leverage (1x - max_leverage)
    notional = risk_amount / net_sl_pct
    max_notional = settings.equity_inr * settings.max_leverage
    if notional > max_notional:
        notional = max_notional

    leverage = max(1, min(settings.max_leverage, math.ceil(notional / settings.equity_inr)))
    capital_margin = notional / leverage

    # 6b. Minimum-lot & step-size safeguard (in LIVE mode, floor to step_size and reject below exchange min)
    if settings.trading_mode == "LIVE":
        rate = float(settings.inr_per_usdt or 85.0)
        raw_qty = notional / max(entry * rate, 1e-6)
        min_qty = float((instrument_specs or {}).get("min_quantity") or get_min_order_qty(setup.symbol))
        step_qty = float((instrument_specs or {}).get("quantity_increment") or min_qty)
        floored_qty = floor_to_step(raw_qty, step_qty)
        if floored_qty < min_qty:
            return _reject(
                f"Minimum-lot safeguard: floored qty {floored_qty:.6f} (raw {raw_qty:.6f}) < exchange min {min_qty} for {setup.symbol.upper()} (would oversize risk).",
                entry, sl, tp, raw_sl_pct, net_rr,
            )

    return ValidatedSetup(
        approved=True,
        symbol=setup.symbol.upper(),
        market_category=mkt_cat,
        direction=setup.direction,
        order_type=setup.order_type,
        entry_price=round(entry, 6),
        stop_loss=round(sl, 6),
        take_profit=round(tp, 6),
        tp1=round(tp1, 6) if tp1 is not None else None,
        tp2=round(tp2, 6) if tp2 is not None else None,
        basis_shifted=basis_shifted,
        basis_pct=round(basis_pct, 4),
        risk_r=risk_r,
        risk_amount_inr=round(risk_amount, 2),
        raw_sl_pct=round(raw_sl_pct * 100, 4),
        loss_friction_pct=round(loss_fric * 100, 4),
        win_friction_pct=round(win_fric * 100, 4),
        net_sl_pct=round(net_sl_pct * 100, 4),
        net_reward_pct=round(net_reward_pct * 100, 4),
        net_rr=round(net_rr, 2),
        raw_rr=round(raw_rr, 2),
        position_notional_inr=round(notional, 2),
        leverage=leverage,
        capital_margin_inr=round(capital_margin, 2),
        score_before_trigger=setup.score_before_trigger,
        score_after_trigger=setup.score_after_trigger,
        valid_until_ist=setup.valid_until_ist,
        trigger_rule=trigger_rule,
        reason=setup.reason,
    )
