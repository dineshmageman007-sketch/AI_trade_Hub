from __future__ import annotations

from pydantic import BaseModel

from src.risk_engine import TriggerCondition, TriggerSpec


class MarketTick(BaseModel):
    price: float
    symbol: str = ""
    high: float | None = None
    low: float | None = None
    timeframe: str = "15m"
    candle_closed: bool = False
    candle_close: float | None = None
    vwap: float | None = None
    rsi: float | None = None
    bos_in_favor: bool = False


def describe_condition(cond: TriggerCondition) -> str:
    tf = cond.timeframe
    val = f"{cond.value:g}" if cond.value is not None else ""
    op_map = {
        "IMMEDIATE": "Immediate entry",
        "TOUCH_ABOVE": f"{tf} price touches >= {val}",
        "TOUCH_BELOW": f"{tf} price touches <= {val}",
        "CANDLE_CLOSE_ABOVE": f"{tf} candle closes above {val}",
        "CANDLE_CLOSE_BELOW": f"{tf} candle closes below {val}",
        "CANDLE_CLOSE_ABOVE_VWAP": f"{tf} candle closes above VWAP",
        "CANDLE_CLOSE_BELOW_VWAP": f"{tf} candle closes below VWAP",
        "RSI_ABOVE": f"{tf} RSI >= {val}",
        "RSI_BELOW": f"{tf} RSI <= {val}",
    }
    base = op_map.get(cond.op, f"{cond.op} {val} ({tf})".strip())
    if cond.description:
        return f"{base} ({cond.description})"
    return base


def evaluate_condition(cond: TriggerCondition, tick: MarketTick) -> bool:
    high = tick.high if tick.high is not None else tick.price
    low = tick.low if tick.low is not None else tick.price
    close = tick.candle_close if tick.candle_close is not None else tick.price

    if cond.op == "IMMEDIATE":
        return True
    if cond.op == "TOUCH_ABOVE":
        return cond.value is not None and high >= cond.value
    if cond.op == "TOUCH_BELOW":
        return cond.value is not None and low <= cond.value

    # Candle-close conditions require matching timeframe and closed candle
    if not tick.candle_closed or tick.timeframe != cond.timeframe:
        return False

    if cond.op == "CANDLE_CLOSE_ABOVE":
        return cond.value is not None and close > cond.value
    if cond.op == "CANDLE_CLOSE_BELOW":
        return cond.value is not None and close < cond.value
    if cond.op == "CANDLE_CLOSE_ABOVE_VWAP":
        return tick.vwap is not None and close > tick.vwap
    if cond.op == "CANDLE_CLOSE_BELOW_VWAP":
        return tick.vwap is not None and close < tick.vwap
    if cond.op == "RSI_ABOVE":
        return tick.rsi is not None and cond.value is not None and tick.rsi >= cond.value
    if cond.op == "RSI_BELOW":
        return tick.rsi is not None and cond.value is not None and tick.rsi <= cond.value
    return False


def evaluate_trigger(
    spec: TriggerSpec,
    completed_steps: list[bool],
    tick: MarketTick,
) -> tuple[bool, list[bool], str]:
    """Evaluate TriggerSpec deterministically. Returns (triggered, updated_steps, note)."""
    conds = spec.conditions
    if not conds:
        return True, [], "No extra trigger conditions; ready to place order."

    steps = list(completed_steps)
    if len(steps) != len(conds):
        steps = [False] * len(conds)

    if spec.mode == "SEQUENCE":
        for idx, cond in enumerate(conds):
            if steps[idx]:
                continue
            if evaluate_condition(cond, tick):
                steps[idx] = True
                if all(steps):
                    return True, steps, f"Step {idx + 1}/{len(conds)} passed: {describe_condition(cond)}. All triggers met!"
                next_desc = describe_condition(conds[idx + 1])
                return False, steps, f"Step {idx + 1}/{len(conds)} passed! Now waiting on Step {idx + 2}/{len(conds)}: {next_desc}"
            return False, steps, f"Waiting on Step {idx + 1}/{len(conds)}: {describe_condition(cond)}"
        return True, steps, "All trigger steps completed."

    if spec.mode == "ALL":
        for idx, cond in enumerate(conds):
            if not steps[idx] and evaluate_condition(cond, tick):
                steps[idx] = True
        passed = sum(1 for s in steps if s)
        pending = [describe_condition(c) for s, c in zip(steps, conds) if not s]
        if all(steps):
            return True, steps, f"All {len(conds)}/{len(conds)} trigger conditions met!"
        return False, steps, f"{passed}/{len(conds)} met. Waiting on: {'; '.join(pending)}"

    # ANY
    for idx, cond in enumerate(conds):
        if evaluate_condition(cond, tick):
            steps[idx] = True
            return True, steps, f"Triggered: {describe_condition(cond)}"
    opts = "; ".join(describe_condition(c) for c in conds)
    return False, steps, f"Waiting for any trigger: {opts}"
