from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field


def _resolve_base_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent.parent


def _read_windows_reg_data_dir() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, r"Software\AITradeHub") as k:
                    val, _ = winreg.QueryValueEx(k, "DataDir")
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            except OSError:
                continue
    except Exception:
        pass
    return ""


def _resolve_data_dir(base_dir: Path) -> Path:
    env_dir = os.getenv("AITRADEHUB_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        reg_dir = _read_windows_reg_data_dir()
        if reg_dir:
            return Path(reg_dir).expanduser().resolve()
        local_app = os.getenv("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / "AITradeHub" / "data"
        return Path.home() / "AITradeHubData"
    return base_dir / "data"


BASE_DIR = _resolve_base_dir()
DATA_DIR = _resolve_data_dir(BASE_DIR)
PROMPTS_DIR = DATA_DIR / "prompts"
SETTINGS_FILE = DATA_DIR / "settings.json"
JOURNAL_CACHE_FILE = DATA_DIR / "journal_cache.json"
PID_FILE = DATA_DIR / ".hub.pid"

if (DATA_DIR / ".env").exists():
    load_dotenv(DATA_DIR / ".env")
if (BASE_DIR / ".env").exists():
    load_dotenv(BASE_DIR / ".env")


class HubSettings(BaseModel):
    # Execution & Analysis Modes
    deployment_mode: Literal["PC_LOCAL", "VPS_HEADLESS"] = "PC_LOCAL"
    trading_mode: Literal["PAPER", "LIVE"] = "PAPER"
    analysis_mode: Literal["FULL_AUTO_API", "MANUAL_BRIDGE"] = "FULL_AUTO_API"
    active_prompt: str = "v14_2_risk_first_futures.txt"
    watchlist: list[str] = Field(default_factory=lambda: ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XAUUSDT"])
    scan_interval_minutes: int = 15

    # Hands-Free Auto-Analysis Scheduler (Full Auto Mode only)
    auto_schedule_enabled: bool = False
    auto_schedule_mode: Literal["INTERVAL", "FIXED_TIMES"] = "INTERVAL"
    auto_schedule_interval_min: int = 60
    auto_schedule_fixed_times: str = "09:15, 13:30, 18:00"
    auto_schedule_symbol: str = "BTCUSDT"
    auto_schedule_symbols: list[str] = Field(default_factory=lambda: ["BTCUSDT"])

    # Scaling & Portfolio Guardrails
    max_concurrent_positions: int = 2
    portfolio_daily_stop_r: float = -2.0
    correlation_guard_enabled: bool = True
    regime_gate_enabled: bool = True
    regime_min_atr_15m_pct: float = 0.12
    regime_min_vol_ratio: float = 0.5
    ws_feed_enabled: bool = True
    learnings_enabled: bool = True
    learnings_auto_review: bool = True
    shadow_paper_enabled: bool = False
    active_profile: str = "default"

    # Risk Parameters (v14.2 defaults)
    equity_inr: float = 1000.0
    risk_per_trade_pct: float = 1.0
    daily_stop_r: float = -2.0
    max_leverage: int = 5
    min_net_rr: float = 1.50
    inr_per_usdt: float = 85.0
    hub_auth_token: str = Field(default_factory=lambda: os.getenv("HUB_AUTH_TOKEN", ""))

    # API Credentials
    gemini_api_key: str = Field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_model: str = Field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-4-hydrogen"))

    coindcx_api_key: str = Field(default_factory=lambda: os.getenv("COINDCX_API_KEY", ""))
    coindcx_api_secret: str = Field(default_factory=lambda: os.getenv("COINDCX_API_SECRET", ""))

    telegram_bot_token: str = Field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = Field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))

    # Trade Journal (AI_trade_journal GitHub Sync)
    journal_github_repo: str = Field(default_factory=lambda: os.getenv("JOURNAL_GITHUB_REPO", ""))
    journal_github_token: str = Field(default_factory=lambda: os.getenv("JOURNAL_GITHUB_TOKEN", ""))
    journal_profile: str = Field(default_factory=lambda: os.getenv("JOURNAL_PROFILE", "Dinesh"))
    journal_category: str = Field(default_factory=lambda: os.getenv("JOURNAL_CATEGORY", "journal"))
    journal_account_id: str = Field(default_factory=lambda: os.getenv("JOURNAL_ACCOUNT_ID", "i1"))
    journal_local_api_url: str = ""


SECRET_FIELDS = (
    "gemini_api_key",
    "coindcx_api_key",
    "coindcx_api_secret",
    "telegram_bot_token",
    "journal_github_token",
    "hub_auth_token",
)


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "fsm_states").mkdir(parents=True, exist_ok=True)


def load_settings() -> HubSettings:
    ensure_dirs()
    if SETTINGS_FILE.exists():
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            return HubSettings.model_validate(raw)
        except Exception:
            pass
    settings = HubSettings()
    save_settings(settings)
    return settings


def save_settings(settings: HubSettings) -> HubSettings:
    ensure_dirs()
    SETTINGS_FILE.write_text(
        json.dumps(settings.model_dump(), indent=2),
        encoding="utf-8",
    )
    return settings


def update_settings_masked(patch: dict) -> HubSettings:
    current = load_settings().model_dump()
    for key, val in patch.items():
        if key not in current:
            continue
        if key in SECRET_FIELDS and isinstance(val, str):
            # Keep existing secret if UI sends back masked placeholder
            if "..." in val or (val and set(val) == {"*"}):
                continue
        current[key] = val
    updated = HubSettings.model_validate(current)
    return save_settings(updated)


def get_public_settings() -> dict:
    data = load_settings().model_dump()
    for field in SECRET_FIELDS:
        data[field] = mask_secret(data.get(field, ""))
    return data
