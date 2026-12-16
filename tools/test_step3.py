"""Run from AITradeHub root: python tools/test_step3.py"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from src.ai_analyzer import build_prompt_for_screenshots, extract_json_block  # noqa: E402
from src.app import app  # noqa: E402
from src.config import DATA_DIR  # noqa: E402


def run_tests() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    prompt_text = build_prompt_for_screenshots("v14_2_risk_first_futures.txt", "BTCUSDT")
    assert "AI TRADE ANALYST (v14.2" in prompt_text
    assert "MACHINE-EXECUTABLE OUTPUT CONTRACT" in prompt_text

    messy_reply = """
    ```json
    {
      "decision": "TRADE",
      "no_trade_reason": "",
      "symbol": "BTCUSDT",
      "direction": "SHORT",
      "order_type": "LIMIT",
      "entry_price": 47880,
      "stop_loss": 48150,
      "take_profit": 47250,
      "score_before_trigger": 64,
      "score_after_trigger": 78,
      "reason": "Sweep + 1H VWAP rejection",
      "trigger_rule": {
        "mode": "SEQUENCE",
        "conditions": [
          {"op": "TOUCH_ABOVE", "timeframe": "15m", "value": 47900},
          {"op": "CANDLE_CLOSE_BELOW_VWAP", "timeframe": "1h"}
        ]
      }
    }
    ```
    """
    assert extract_json_block(messy_reply)["decision"] == "TRADE"

    with TestClient(app) as client:
        # 1. Prompt bundle endpoint
        r = client.get("/api/analyze/prompt_bundle?symbol=BTCUSDT")
        assert r.status_code == 200 and "BTCUSDT" in r.json()["prompt_bundle"]

        # 2. Manual Bridge upload returns prompt bundle
        client.post("/api/settings", json={"analysis_mode": "MANUAL_BRIDGE"})
        r = client.post(
            "/api/analyze/upload",
            data={"symbol": "BTCUSDT", "prompt_name": "v14_2_risk_first_futures.txt", "auto_arm": "true"},
            files=[("files", ("chart1.png", b"\x89PNG\r\n\x1a\nfake", "image/png"))],
        )
        assert r.status_code == 200 and r.json()["mode"] == "MANUAL_BRIDGE"

        # 3. Import & Auto-Arm into FSM
        r = client.post("/api/analyze/import", json={"raw_reply": messy_reply, "auto_arm": True})
        assert r.status_code == 200 and r.json()["armed"] is True

        fsm = client.get("/api/fsm/state").json()
        assert fsm["state"] == "ARMED" and fsm["setup"]["symbol"] == "BTCUSDT"

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    print("ALL STEP 3 TESTS PASSED")


if __name__ == "__main__":
    run_tests()
