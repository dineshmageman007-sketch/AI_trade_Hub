from __future__ import annotations

from typing import Any

from src.config import HubSettings, load_settings
from src.live_poller import _compute_session_vwap, compute_atr_pct


def evaluate_regime(
    candles_15m: list[dict[str, Any]],
    settings: HubSettings | None = None,
) -> dict[str, Any]:
    """Cheap local pre-filter before calling Gemini API."""
    settings = settings or load_settings()
    if not candles_15m or len(candles_15m) < 16:
        return {
            "passed": True,
            "reason": "Insufficient candles for regime gate; allowing scan.",
            "atr_15m_pct": None,
            "vol_ratio": None,
            "vwap_dist_pct": None,
        }

    atr_pct = compute_atr_pct(candles_15m, 14)
    recent_vols = [max(0.0, float(c.get("volume", 0.0))) for c in candles_15m[-4:]]
    base_vols = [max(0.0, float(c.get("volume", 0.0))) for c in candles_15m[-24:-4]] or recent_vols
    avg_recent = sum(recent_vols) / max(len(recent_vols), 1)
    avg_base = sum(base_vols) / max(len(base_vols), 1)
    vol_ratio = round(avg_recent / avg_base, 2) if avg_base > 0 else 1.0

    vwap = _compute_session_vwap(candles_15m, reset_daily_ist=True)
    last_close = float(candles_15m[-1]["close"])
    vwap_dist_pct = round(abs(last_close - vwap) / vwap * 100.0, 3) if vwap and vwap > 0 else 0.0

    reasons: list[str] = []
    if atr_pct is not None and atr_pct < settings.regime_min_atr_15m_pct:
        reasons.append(f"15m ATR {atr_pct:.3f}% < min {settings.regime_min_atr_15m_pct:.3f}% (compressed)")
    if avg_base > 0 and vol_ratio < settings.regime_min_vol_ratio:
        reasons.append(f"Volume ratio {vol_ratio:.2f}x < min {settings.regime_min_vol_ratio:.2f}x (illiquid)")

    passed = len(reasons) == 0
    return {
        "passed": passed,
        "reason": "Regime OK" if passed else "; ".join(reasons),
        "atr_15m_pct": atr_pct,
        "vol_ratio": vol_ratio,
        "vwap_dist_pct": vwap_dist_pct,
    }
