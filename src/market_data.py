from __future__ import annotations

from pathlib import Path

import httpx

from src.config import DATA_DIR, ensure_dirs

UPLOADS_DIR = DATA_DIR / "uploads"


def get_uploads_dir() -> Path:
    ensure_dirs()
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    return UPLOADS_DIR


async def fetch_coindcx_live_price(symbol: str) -> float | None:
    """Fetch live last price from CoinDCX public ticker for basis check."""
    clean = symbol.upper().replace(".P", "").replace("/", "").replace("_", "")
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get("https://api.coindcx.com/exchange/ticker")
            resp.raise_for_status()
            tickers = resp.json()
        for t in tickers:
            if t.get("market", "").upper() == clean:
                return float(t["last_price"])
    except Exception:
        pass
    return None
