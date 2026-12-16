from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from src.ai_analyzer import build_prompt_for_screenshots
from src.app import app
from src.config import DATA_DIR, HubSettings, load_settings, save_settings
from src.fsm import arm_setup, cancel_or_kill, get_portfolio_summary, load_all_fsms, load_fsm, process_tick, save_fsm
from src.learning_memory import append_learning, clear_learnings, read_learnings
from src.profiles import activate_profile, delete_profile, list_profiles, save_profile
from src.prompt_manager import read_prompt, seed_default_prompt
from src.reconciler import reconcile_live_positions_on_startup
from src.regime_gate import evaluate_regime
from src.risk_engine import TradeSetupInput, validate_setup
from src.shadow_tracker import get_shadow_stats, record_shadow_close, record_shadow_fill
from src.telegram_bot import handle_telegram_command
from src.trigger_dsl import MarketTick, TriggerCondition, TriggerSpec
from src.ws_feed import get_ws_price, update_ws_price


def _mk_setup(symbol: str, direction: str, entry: float, sl: float, tp: float) -> TradeSetupInput:
    return TradeSetupInput(
        symbol=symbol,
        direction=direction,
        order_type="LIMIT",
        entry_price=entry,
        stop_loss=sl,
        take_profit=tp,
        score_before_trigger=70,
        score_after_trigger=78,
        trigger_rule=TriggerSpec(mode="SEQUENCE", conditions=[TriggerCondition(op="IMMEDIATE", timeframe="15m")]),
    )


def main() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)
    seed_default_prompt()
    s = HubSettings(
        trading_mode="PAPER",
        equity_inr=20000.0,
        max_concurrent_positions=2,
        portfolio_daily_stop_r=-2.0,
        correlation_guard_enabled=True,
    )
    save_settings(s)

    # 1. Concurrent Multi-Symbol FSMs + Portfolio Guardrails
    v_btc = validate_setup(_mk_setup("BTCUSDT", "SHORT", 45850.0, 46300.0, 44700.0), s)
    assert v_btc.approved
    arm_setup(v_btc)

    # Correlation guard blocks same-direction ETHUSDT SHORT when BTCUSDT SHORT is active
    v_eth_same = validate_setup(_mk_setup("ETHUSDT", "SHORT", 3000.0, 3050.0, 2850.0), s)
    assert v_eth_same.approved
    try:
        arm_setup(v_eth_same)
        raise AssertionError("Expected correlation guard to block same-direction ETHUSDT")
    except ValueError as exc:
        assert "Correlation guard" in str(exc)

    # Opposite-direction SOLUSDT LONG is allowed
    v_sol = validate_setup(_mk_setup("SOLUSDT", "LONG", 150.0, 146.0, 160.0), s)
    assert v_sol.approved
    arm_setup(v_sol)

    # Max concurrent positions (2) blocks 3rd symbol XAUUSDT
    v_xau = validate_setup(_mk_setup("XAUUSDT", "LONG", 2600.0, 2580.0, 2650.0), s)
    assert v_xau.approved
    try:
        arm_setup(v_xau)
        raise AssertionError("Expected max_concurrent_positions cap")
    except ValueError as exc:
        assert "Portfolio cap" in str(exc)

    port = get_portfolio_summary()
    assert port["active_count"] == 2 and set(port["active_symbols"]) == {"BTCUSDT", "SOLUSDT"}

    # 2. WebSocket Price Cache
    update_ws_price("BTCUSDT", 45912.5)
    assert get_ws_price("BTCUSDT") == 45912.5

    # 3. Separate Learning Memory (never modifies main prompt)
    main_before = read_prompt(s.active_prompt)
    clear_learnings()
    append_learning("Avoid shorting BTC into rising 1H VWAP.", symbol="BTCUSDT", realized_r=-1.0, source="test")
    assert "Avoid shorting BTC" in read_learnings()
    bundle = build_prompt_for_screenshots(s.active_prompt, "BTCUSDT", settings=s)
    assert "Current Date/Time (IST):" in bundle
    assert "SEPARATE PLAYBOOK LEARNINGS (READ-ONLY)" in bundle
    assert "Avoid shorting BTC" in bundle
    assert read_prompt(s.active_prompt) == main_before, "Main prompt must NEVER be modified by learnings!"

    # 4. Dynamic Regime Gate
    flat_candles = [
        {"time": i * 900000, "open": 100.0, "high": 100.02, "low": 99.99, "close": 100.0, "volume": 10.0}
        for i in range(25)
    ]
    gate_fail = evaluate_regime(flat_candles, s)
    assert not gate_fail["passed"] and "compressed" in gate_fail["reason"].lower()

    active_candles = [
        {"time": i * 900000, "open": 100.0, "high": 100.4, "low": 99.8, "close": 100.2, "volume": 100.0}
        for i in range(25)
    ]
    gate_pass = evaluate_regime(active_candles, s)
    assert gate_pass["passed"]

    # 5. Shadow Paper Tracker
    record_shadow_fill("BTCUSDT", "SHORT", 45850.0, 45840.0)
    record_shadow_close("BTCUSDT", 1.8, 2.0, "TP_HIT")
    sh = get_shadow_stats()
    assert sh["closed_count"] == 1 and sh["net_r_drag"] == -0.2

    # 6. CoinDCX Startup Reconciliation
    asyncio.run(cancel_or_kill("reset", symbol="ALL"))
    s_live = HubSettings(trading_mode="LIVE", equity_inr=20000.0)
    save_settings(s_live)
    arm_setup(v_btc)
    st_btc = load_fsm("BTCUSDT")
    st_btc.state = "LIMIT_PLACED"
    st_btc.active_order_id = "ord_rec_1"
    save_fsm(st_btc, symbol="BTCUSDT")

    with (
        patch("src.reconciler.get_futures_order_status", new=AsyncMock(return_value={"status": "filled"})),
        patch("src.fsm.set_position_tpsl", new=AsyncMock(return_value={"status": "ok"})),
        patch("src.reconciler.send_telegram_alert", new=AsyncMock()),
    ):
        rec = asyncio.run(reconcile_live_positions_on_startup(s_live))
        assert rec["status"] == "reconciled" and len(rec["changes"]) == 1
        assert load_fsm("BTCUSDT").state == "IN_POSITION"

    # 7. Richer Telegram Commands (/risk, /pause, /resume, /scan, /kill ALL)
    save_settings(s)
    risk_reply = asyncio.run(handle_telegram_command("/risk", load_fsm, cancel_or_kill, portfolio_fn=get_portfolio_summary))
    assert "Portfolio Risk" in risk_reply

    pause_reply = asyncio.run(handle_telegram_command("/pause", load_fsm, cancel_or_kill))
    assert "Paused" in pause_reply and not load_settings().auto_schedule_enabled

    resume_reply = asyncio.run(handle_telegram_command("/resume", load_fsm, cancel_or_kill))
    assert "Resumed" in resume_reply and load_settings().auto_schedule_enabled

    async def _mock_scan(force=True, symbol_override=None):
        return {"status": "no_trade", "message": f"Scanned {symbol_override}"}

    scan_reply = asyncio.run(handle_telegram_command("/scan ETHUSDT", load_fsm, cancel_or_kill, scan_fn=_mock_scan))
    assert "ETHUSDT" in scan_reply

    # 8. Multi-Account / Strategy Profiles + FastAPI Endpoints
    save_profile("scalp_5x", {"equity_inr": 50000.0, "max_leverage": 5})
    profs = list_profiles()
    assert any(p["name"] == "scalp_5x" for p in profs["profiles"])
    activate_profile("scalp_5x")
    assert load_settings().equity_inr == 50000.0
    delete_profile("scalp_5x")
    assert load_settings().active_profile == "default"

    with TestClient(app) as client:
        assert client.get("/api/fsm/all").status_code == 200
        assert client.get("/api/learnings").status_code == 200
        assert client.get("/api/shadow/stats").status_code == 200
        assert client.get("/api/profiles").status_code == 200

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)
    print("STEP 7 SCALING TESTS PASSED!")


if __name__ == "__main__":
    main()
