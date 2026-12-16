"""Run from AITradeHub root: python tools/test_step4.py"""
from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from src.app import app  # noqa: E402
from src.coindcx_client import cancel_futures_order, place_futures_order, sign_coindcx_payload  # noqa: E402
from src.config import DATA_DIR, HubSettings  # noqa: E402
from src.fsm import load_fsm  # noqa: E402
from src.telegram_bot import format_setup_alert, handle_telegram_command  # noqa: E402


async def _async_checks() -> None:
    # 1. HMAC-SHA256 signing check
    body, sig = sign_coindcx_payload({"id": "123", "timestamp": 1700000000000}, "my_secret")
    assert body == '{"id":"123","timestamp":1700000000000}'
    assert len(sig) == 64

    # 2. Paper order placement & cancellation
    settings = HubSettings(trading_mode="PAPER")
    order = await place_futures_order("BTCUSDT", "SHORT", "LIMIT", 47950.0, 0.01, 2, settings)
    assert order["mode"] == "PAPER" and order["order_id"].startswith("paper_")
    cancelled = await cancel_futures_order(order["order_id"], settings)
    assert cancelled["status"] == "cancelled"

    # 3. Telegram alert formatting & /status command
    msg = format_setup_alert("SETUP ARMED", {"direction": "SHORT", "symbol": "BTCUSDT", "entry_price": 47950, "stop_loss": 48200, "take_profit": 47250, "leverage": 2, "capital_margin_inr": 753.11, "net_rr": 1.91})
    assert "SHORT BTCUSDT" in msg

    async def _dummy_cancel(reason: str):
        return load_fsm()

    reply = await handle_telegram_command("/status", load_fsm, _dummy_cancel)
    assert "AI Trade Hub" in reply


def run_tests() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    asyncio.run(_async_checks())

    # 4. Full FSM Paper Order Routing integration via FastAPI
    with TestClient(app) as client:
        setup = {
            "symbol": "BTCUSDT",
            "direction": "SHORT",
            "order_type": "LIMIT",
            "entry_price": 47950,
            "stop_loss": 48200,
            "take_profit": 47250,
            "score_after_trigger": 78,
            "trigger_rule": {
                "mode": "SEQUENCE",
                "conditions": [{"op": "TOUCH_ABOVE", "timeframe": "15m", "value": 47900}],
            },
        }
        r = client.post("/api/fsm/arm", json=setup)
        assert r.status_code == 200

        # Trigger fires (47910 >= 47900) -> places PAPER limit order at 47950 (not yet filled)
        r = client.post("/api/fsm/tick", json={"price": 47910, "high": 47910, "low": 47890})
        fsm = r.json()
        assert fsm["state"] == "LIMIT_PLACED"
        assert fsm["active_order_id"].startswith("paper_")

        # Kill switch cancels paper order
        r = client.post("/api/fsm/cancel", json={"reason": "Test kill"})
        assert r.json()["state"] == "CANCELLED"

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    print("ALL STEP 4 TESTS PASSED")


if __name__ == "__main__":
    run_tests()
