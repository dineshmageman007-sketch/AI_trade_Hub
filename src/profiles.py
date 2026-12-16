from __future__ import annotations

import json
from typing import Any

from src.config import DATA_DIR, ensure_dirs, load_settings, update_settings_masked

PROFILES_FILE = DATA_DIR / "profiles.json"

PROFILE_FIELDS = (
    "equity_inr",
    "risk_per_trade_pct",
    "daily_stop_r",
    "portfolio_daily_stop_r",
    "max_leverage",
    "min_net_rr",
    "max_concurrent_positions",
    "active_prompt",
    "auto_schedule_symbol",
    "trading_mode",
    "coindcx_api_key",
    "coindcx_api_secret",
)


def _load_profiles_raw() -> dict[str, dict[str, Any]]:
    ensure_dirs()
    if PROFILES_FILE.exists():
        try:
            data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return data
        except Exception:
            pass
    s = load_settings().model_dump()
    default_prof = {k: s[k] for k in PROFILE_FIELDS if k in s}
    default_prof["name"] = "default"
    data = {"default": default_prof}
    PROFILES_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def _save_profiles_raw(data: dict[str, dict[str, Any]]) -> None:
    ensure_dirs()
    PROFILES_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def list_profiles() -> dict[str, Any]:
    raw = _load_profiles_raw()
    s = load_settings()
    safe_profiles = []
    for name, cfg in raw.items():
        item = dict(cfg)
        item["name"] = name
        if item.get("coindcx_api_key"):
            item["coindcx_api_key"] = "***"
        if item.get("coindcx_api_secret"):
            item["coindcx_api_secret"] = "***"
        safe_profiles.append(item)
    return {"active_profile": s.active_profile, "profiles": safe_profiles}


def save_profile(name: str, patch: dict[str, Any] | None = None) -> dict[str, Any]:
    clean = (name or "").strip().lower().replace(" ", "_")
    if not clean:
        raise ValueError("Profile name cannot be empty.")
    raw = _load_profiles_raw()
    base = dict(raw.get(clean) or {})
    cur_settings = load_settings().model_dump()
    for k in PROFILE_FIELDS:
        if patch and k in patch and patch[k] not in ("***", None):
            base[k] = patch[k]
        elif k not in base and k in cur_settings:
            base[k] = cur_settings[k]
    base["name"] = clean
    raw[clean] = base
    _save_profiles_raw(raw)
    return list_profiles()


def activate_profile(name: str) -> dict[str, Any]:
    clean = (name or "").strip().lower().replace(" ", "_")
    raw = _load_profiles_raw()
    if clean not in raw:
        raise ValueError(f"Profile '{clean}' not found.")
    prof = raw[clean]
    patch = {k: prof[k] for k in PROFILE_FIELDS if k in prof and prof[k] != "***"}
    patch["active_profile"] = clean
    update_settings_masked(patch)
    return list_profiles()


def delete_profile(name: str) -> dict[str, Any]:
    clean = (name or "").strip().lower().replace(" ", "_")
    if clean == "default":
        raise ValueError("Cannot delete default profile.")
    raw = _load_profiles_raw()
    if clean not in raw:
        raise ValueError(f"Profile '{clean}' not found.")
    del raw[clean]
    _save_profiles_raw(raw)
    if load_settings().active_profile == clean:
        activate_profile("default")
    return list_profiles()
