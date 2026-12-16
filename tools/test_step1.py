"""Run from AITradeHub root: python tools/test_step1.py"""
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
        # 1. UI serves cleanly
        r = client.get("/")
        assert r.status_code == 200 and "AI Trade Hub" in r.text

        # 2. Offline health check returns all 5 dots
        r = client.get("/api/health?offline=true")
        assert r.status_code == 200
        health = r.json()
        for key in ("gemini", "coindcx", "telegram", "journal", "market_feed"):
            assert key in health and health[key]["status"] in ("green", "yellow", "red")

        # 3. Default v14.2 prompt is seeded & readable
        r = client.get("/api/prompts")
        assert r.status_code == 200
        names = [p["name"] for p in r.json()["prompts"]]
        assert "v14_2_risk_first_futures.txt" in names

        # 4. Save & delete custom prompt
        r = client.post("/api/prompts", json={"name": "test_scalp", "content": "Test prompt body"})
        assert r.status_code == 200 and r.json()["prompt"]["name"] == "test_scalp.txt"

        r = client.delete("/api/prompts/test_scalp.txt")
        assert r.status_code == 200

        # 5. Settings update preserves masked secrets
        r = client.post("/api/settings", json={"gemini_api_key": "AIzaSyTestKey123456", "equity_inr": 2500.0})
        assert r.status_code == 200
        assert r.json()["settings"]["gemini_api_key"] == "AIza...3456"
        assert r.json()["settings"]["equity_inr"] == 2500.0

        # Sending masked value back must NOT overwrite real key
        r = client.post("/api/settings", json={"gemini_api_key": "AIza...3456", "max_leverage": 4})
        assert r.status_code == 200
        assert r.json()["settings"]["gemini_api_key"] == "AIza...3456"
        assert r.json()["settings"]["max_leverage"] == 4

        # 6. Journal local cache trade logging matches AI_trade_journal schema
        r = client.post(
            "/api/journal/trades",
            json={
                "date": "2026-12-15",
                "dur": "20m",
                "mkt": "Coins",
                "type": "Long",
                "exit": "Maker",
                "cap": "1000",
                "lev": "2",
                "open": "95000",
                "close": "96500",
                "fund": "0",
                "reason": "Unit Test",
                "conf": "80",
                "ratio": "1.75",
            },
        )
        assert r.status_code == 200 and r.json()["status"] == "logged"

        r = client.get("/api/journal/trades")
        assert r.status_code == 200 and r.json()["count"] == 1
        assert r.json()["trades"][0]["reason"] == "Unit Test"

        # 7. Export & Import Settings round-trip
        exp = client.get("/api/settings/export")
        assert exp.status_code == 200 and exp.json()["gemini_api_key"] == "AIzaSyTestKey123456"
        imp = client.post("/api/settings/import", json=exp.json())
        assert imp.status_code == 200 and imp.json()["status"] == "imported"

    # Clean up test data dir so shipped zip starts fresh
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    print("ALL STEP 1 TESTS PASSED")


if __name__ == "__main__":
    run_tests()
