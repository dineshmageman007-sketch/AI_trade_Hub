from __future__ import annotations

import asyncio
import io
import json
import sys
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.coindcx_client import floor_to_step
from src.config import HubSettings
from src.fsm import arm_setup, cancel_or_kill, load_fsm, process_tick, save_fsm
from src.live_poller import build_tick_from_candles, fetch_live_candles
from src.risk_engine import TradeSetupInput, parse_valid_until_ist, validate_setup
from src.trigger_dsl import MarketTick, TriggerCondition, TriggerSpec
from src.vps_deployer import build_deploy_tarball


def main() -> None:
    # 1. Shared-client fetch_live_candles
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "data": [
            {"time": 1700000000, "open": 45000, "high": 45500, "low": 44800, "close": 45100, "volume": 10},
            {"time": 1700000300, "open": 45100, "high": 45900, "low": 44700, "close": 45200, "volume": 12},
        ]
    }
    mock_client = AsyncMock()
    mock_client.get.return_value = mock_resp
    candles = asyncio.run(fetch_live_candles("BTCUSDT", "5m", limit=5, client=mock_client))
    assert len(candles) == 2 and candles[-1]["close"] == 45200.0

    # 2. Step-size flooring
    assert floor_to_step(0.0013, 0.001) == 0.001
    assert floor_to_step(1.29, 0.1) == 1.2

    # 3. LIVE ARMED -> LIMIT_PLACED must NOT fill on price touch alone
    asyncio.run(cancel_or_kill("test_reset"))
    s_live = HubSettings(trading_mode="LIVE", equity_inr=20000.0, inr_per_usdt=85.0)
    v = validate_setup(
        TradeSetupInput(
            symbol="BTCUSDT",
            direction="SHORT",
            order_type="LIMIT",
            entry_price=45850.0,
            stop_loss=46300.0,
            take_profit=44700.0,
            score_before_trigger=70,
            score_after_trigger=78,
            trigger_rule=TriggerSpec(mode="SEQUENCE", conditions=[TriggerCondition(op="IMMEDIATE", timeframe="15m")]),
        ),
        s_live,
    )
    assert v.approved
    arm_setup(v)

    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.fetch_instrument_specs", new=AsyncMock(return_value={"min_quantity": 0.001, "quantity_increment": 0.001})),
        patch("src.fsm.place_futures_order", new=AsyncMock(return_value={"mode": "LIVE", "order_id": "ord_123"})),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()),
    ):
        st = asyncio.run(process_tick(MarketTick(price=45900.0, high=45900.0, low=45800.0, timeframe="15m")))
        assert st.state == "LIMIT_PLACED", f"LIVE LIMIT must stay LIMIT_PLACED, got {st.state}"

    # 4. Kill while IN_POSITION: failure stays IN_POSITION + loud alert; success updates daily_pnl_r & closes
    st.state = "IN_POSITION"
    save_fsm(st)

    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.close_futures_position", new=AsyncMock(side_effect=RuntimeError("CoinDCX timeout"))),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()) as tg_mock,
    ):
        st_fail = asyncio.run(cancel_or_kill("Manual Kill"))
        assert st_fail.state == "IN_POSITION", f"Failed kill must stay IN_POSITION, got {st_fail.state}"
        assert tg_mock.called and "URGENT" in tg_mock.call_args[0][0]

    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.close_futures_position", new=AsyncMock(return_value={"mode": "LIVE", "status": "closed", "position": {"mark_price": 46000.0}})),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()),
    ):
        st_ok = asyncio.run(cancel_or_kill("Manual Kill"))
        assert st_ok.state == "CLOSED" and st_ok.daily_pnl_r < 0, f"Expected CLOSED with negative R, got {st_ok}"

    # 5. VPS tarball pre-seeds hub_auth_token
    tb = build_deploy_tarball(hub_auth_token="tok_test_xyz")
    with tarfile.open(fileobj=io.BytesIO(tb), mode="r:gz") as tf:
        cfg_data = json.loads(tf.extractfile("data/settings.json").read().decode("utf-8"))
        assert cfg_data["hub_auth_token"] == "tok_test_xyz"
        assert cfg_data["deployment_mode"] == "VPS_HEADLESS"

    # 6. valid_until_ist: past date rejected at validation; time-only parses; armed setup expires on tick
    assert parse_valid_until_ist("18:00 IST") is not None
    v_past = validate_setup(
        TradeSetupInput(
            symbol="BTCUSDT",
            direction="SHORT",
            order_type="LIMIT",
            entry_price=45850.0,
            stop_loss=46300.0,
            take_profit=44700.0,
            score_before_trigger=70,
            score_after_trigger=78,
            valid_until_ist="2020-01-01 00:00 IST",
            trigger_rule=TriggerSpec(mode="SEQUENCE", conditions=[TriggerCondition(op="IMMEDIATE", timeframe="15m")]),
        ),
        HubSettings(trading_mode="PAPER"),
    )
    assert not v_past.approved and "already expired" in v_past.reject_reason.lower()

    v_exp = validate_setup(
        TradeSetupInput(
            symbol="BTCUSDT",
            direction="SHORT",
            order_type="LIMIT",
            entry_price=45850.0,
            stop_loss=46300.0,
            take_profit=44700.0,
            score_before_trigger=70,
            score_after_trigger=78,
            trigger_rule=TriggerSpec(mode="SEQUENCE", conditions=[TriggerCondition(op="IMMEDIATE", timeframe="15m")]),
        ),
        HubSettings(trading_mode="PAPER"),
    )
    assert v_exp.approved
    v_exp.valid_until_ist = "2020-01-01 00:00 IST"
    arm_setup(v_exp)
    with patch("src.fsm.send_telegram_alert", new=AsyncMock()):
        st_exp = asyncio.run(process_tick(MarketTick(price=45800.0, timeframe="15m")))
        assert st_exp.state == "CANCELLED" and st_exp.close_reason == "SETUP_EXPIRED"

    # 7. Software SL hit in LIVE mode closes open position on exchange
    arm_setup(v)
    st_live = load_fsm()
    st_live.state = "IN_POSITION"
    st_live.order_quantity = 0.002
    save_fsm(st_live)
    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.get_futures_position", new=AsyncMock(return_value={"id": "pos_1", "active_pos": -0.002})),
        patch("src.fsm.close_futures_position", new=AsyncMock(return_value={"mode": "LIVE", "status": "closed"})) as close_mock,
        patch("src.fsm.send_telegram_alert", new=AsyncMock()),
    ):
        st_sl = asyncio.run(process_tick(MarketTick(price=46350.0, high=46350.0, low=46200.0, timeframe="5m")))
        assert st_sl.state == "CLOSED" and close_mock.called

    # 8. TP1 partial close calls reduce_futures_position & updates remaining quantity
    v_tp1 = validate_setup(
        TradeSetupInput(
            symbol="BTCUSDT",
            direction="SHORT",
            order_type="LIMIT",
            entry_price=45850.0,
            stop_loss=46300.0,
            take_profit=44700.0,
            tp1=45200.0,
            tp2=44700.0,
            score_before_trigger=70,
            score_after_trigger=78,
            trigger_rule=TriggerSpec(mode="SEQUENCE", conditions=[TriggerCondition(op="IMMEDIATE", timeframe="15m")]),
        ),
        s_live,
    )
    assert v_tp1.approved
    arm_setup(v_tp1)
    st_tp1 = load_fsm()
    st_tp1.state = "IN_POSITION"
    st_tp1.order_quantity = 0.004
    save_fsm(st_tp1)
    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.reduce_futures_position", new=AsyncMock(return_value={"mode": "LIVE", "quantity": 0.002})) as red_mock,
        patch("src.fsm.set_position_tpsl", new=AsyncMock(return_value={"mode": "LIVE", "status": "ok"})),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()),
    ):
        st_after_tp1 = asyncio.run(process_tick(MarketTick(price=45150.0, high=45300.0, low=45150.0, timeframe="5m")))
        assert red_mock.called and red_mock.call_args[0][2] == 0.002
        assert st_after_tp1.tp1_hit and st_after_tp1.order_quantity == 0.002

    # 9. Emergency-close on set_position_tpsl failure computes real non-zero R and returns early
    st_tp1.state = 'IDLE'; save_fsm(st_tp1)
    arm_setup(v_tp1)
    st_em = load_fsm()
    st_em.state = "IN_POSITION"
    st_em.order_quantity = 0.004
    st_em.last_known_price = 46050.0
    save_fsm(st_em)
    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.reduce_futures_position", new=AsyncMock(return_value={"mode": "LIVE", "quantity": 0.002})),
        patch("src.fsm.set_position_tpsl", new=AsyncMock(side_effect=RuntimeError("tpsl error"))),
        patch("src.fsm.close_futures_position", new=AsyncMock(return_value={"mode": "LIVE", "position": {"mark_price": 46050.0}})),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()),
    ):
        st_em_res = asyncio.run(process_tick(MarketTick(price=45150.0, high=45300.0, low=45150.0, timeframe="5m")))
        assert st_em_res.state == "CLOSED" and st_em_res.close_reason == "TPSL_ATTACH_FAILED_CLOSED"
        assert st_em_res.realized_r is not None and st_em_res.realized_r != 0.0

    # 10. _close_trade 30s Telegram cooldown + 5-retry cap on LIVE exit failure
    arm_setup(v)
    st_cap = load_fsm()
    st_cap.state = "IN_POSITION"
    st_cap.order_quantity = 0.002
    save_fsm(st_cap)
    with (
        patch("src.fsm.load_settings", return_value=s_live),
        patch("src.fsm.get_futures_position", new=AsyncMock(side_effect=RuntimeError("API down"))),
        patch("src.fsm.send_telegram_alert", new=AsyncMock()) as tg_cap_mock,
    ):
        for _ in range(7):
            st_cap = asyncio.run(process_tick(MarketTick(price=46350.0, high=46350.0, low=46200.0, timeframe="5m")))
        assert st_cap.exit_retry_count == 5
        # Only 2 alerts should fire: 1st failure + 5th (cap) failure, throttled in between
        assert tg_cap_mock.call_count == 2

    asyncio.run(cancel_or_kill("cleanup"))
    print("STEP 6 HARDENING TESTS PASSED!")


if __name__ == "__main__":
    main()
