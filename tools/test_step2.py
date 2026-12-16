"""Run from AITradeHub root: python tools/test_step2.py"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from src.app import app  # noqa: E402
from src.config import DATA_DIR  # noqa: E402


def run_tests() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    with TestClient(app) as client:
        # 1. Reject setup with Net R:R < 1.50
        bad_rr = {
            "symbol": "BTCUSDT",
            "direction": "SHORT",
            "entry_price": 47880,
            "stop_loss": 48200,
            "take_profit": 47600,
            "score_after_trigger": 78,
        }
        r = client.post("/api/fsm/validate", json=bad_rr)
        assert r.status_code == 200 and r.json()["approved"] is False

        # 2. Valid BTC SHORT with 2-step SEQUENCE trigger + CoinDCX basis offset > 0.1%
        good_setup = {
            "symbol": "BTCUSDT",
            "direction": "SHORT",
            "order_type": "LIMIT",
            "entry_price": 47880,
            "stop_loss": 48150,
            "take_profit": 47250,
            "score_before_trigger": 62,
            "score_after_trigger": 78,
            "reference_price": 47880,
            "coindcx_price": 47980,  # +100 basis (> 0.1%)
            "trigger_rule": {
                "mode": "SEQUENCE",
                "conditions": [
                    {"op": "TOUCH_ABOVE", "timeframe": "15m", "value": 47900},
                    {"op": "CANDLE_CLOSE_BELOW_VWAP", "timeframe": "1h"},
                ],
            },
        }
        r = client.post("/api/fsm/validate", json=good_setup)
        v = r.json()
        assert v["approved"] is True
        assert v["basis_shifted"] is True
        assert v["entry_price"] == 47980.0
        assert 1 <= v["leverage"] <= 5
        assert v["net_rr"] >= 1.5

        # 3. Test TP_BEFORE_FILL auto-cancellation
        r = client.post("/api/fsm/arm", json=good_setup)
        assert r.status_code == 200 and r.json()["state"] == "ARMED"
        r = client.post("/api/fsm/tick", json={"price": 47300, "low": 47300, "high": 47400})
        assert r.json()["state"] == "CANCELLED"
        assert r.json()["close_reason"] == "TP_BEFORE_FILL"

        # 4. Full lifecycle: ARMED -> Step1 -> Step2 (LIMIT_PLACED) -> FILL -> BE -> TP_HIT -> Journal
        no_basis_setup = {
            "symbol": "BTCUSDT",
            "direction": "SHORT",
            "order_type": "LIMIT",
            "entry_price": 47880,
            "stop_loss": 48150,
            "take_profit": 47250,
            "score_after_trigger": 78,
            "trigger_rule": {
                "mode": "SEQUENCE",
                "conditions": [
                    {"op": "TOUCH_ABOVE", "timeframe": "15m", "value": 47900},
                    {"op": "CANDLE_CLOSE_BELOW_VWAP", "timeframe": "1h"},
                ],
            },
        }
        r = client.post("/api/fsm/arm", json=no_basis_setup)
        assert r.json()["state"] == "ARMED"

        # Step 1: Pullback touches 47910
        r = client.post("/api/fsm/tick", json={"price": 47905, "high": 47910, "low": 47890, "timeframe": "15m"})
        assert r.json()["state"] == "ARMED"
        assert r.json()["completed_trigger_steps"] == [True, False]

        # Step 2: 1H candle closes below 1H VWAP (and touches entry 47880 -> fills!)
        r = client.post(
            "/api/fsm/tick",
            json={"price": 47875, "high": 47895, "low": 47870, "timeframe": "1h", "candle_closed": True, "vwap": 47890},
        )
        assert r.json()["state"] == "IN_POSITION"

        # Move to +1.0R+ with BOS -> BE triggered
        r = client.post(
            "/api/fsm/tick",
            json={"price": 47500, "high": 47550, "low": 47490, "timeframe": "5m", "candle_closed": True, "bos_in_favor": True},
        )
        assert r.json()["be_moved"] is True

        # Hit TP 47250 -> CLOSED & auto-logged to Journal
        r = client.post("/api/fsm/tick", json={"price": 47240, "high": 47300, "low": 47240})
        assert r.json()["state"] == "CLOSED"
        assert r.json()["close_reason"] == "TP_HIT"
        assert r.json()["daily_pnl_r"] > 1.5

        j = client.get("/api/journal/trades").json()
        assert j["count"] == 1 and "TP_HIT" in j["trades"][0]["reason"]

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    print("ALL STEP 2 TESTS PASSED")


if __name__ == "__main__":
    run_tests()
