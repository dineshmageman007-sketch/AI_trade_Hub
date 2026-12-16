"""Run from AITradeHub root: python tools/test_step5.py"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from src.app import app  # noqa: E402
from src.config import DATA_DIR  # noqa: E402
from src.live_poller import build_tick_from_candles  # noqa: E402


def _make_candles(n: int = 30, start: float = 48000.0) -> list[dict]:
    out = []
    ts = 1765770000000
    p = start
    for i in range(n):
        c = p - 15.0
        out.append({"time": ts + i * 300_000, "open": p, "high": p + 10.0, "low": c - 10.0, "close": c, "volume": 100.0})
        p = c
    return out


def run_tests() -> None:
    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    candles = _make_candles(30)
    tick = build_tick_from_candles(candles, "5m", "SHORT", candle_closed=True)
    assert tick.candle_closed is True
    assert tick.vwap is not None and tick.rsi is not None
    assert tick.bos_in_favor is True  # Steadily falling closes break below 10-bar swing low

    with TestClient(app) as client:
        r = client.get("/api/fsm/state")
        assert r.status_code == 200
        assert "poller" in r.json()
        assert r.json()["poller"]["active"] is False

    # Verify VPS files exist
    assert (ROOT / "vps" / "Dockerfile").exists()
    assert (ROOT / "vps" / "docker-compose.yml").exists()
    assert (ROOT / "vps" / "DEPLOY_VPS.md").exists()

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)

    print("ALL STEP 5 TESTS PASSED")


if __name__ == "__main__":
    run_tests()
