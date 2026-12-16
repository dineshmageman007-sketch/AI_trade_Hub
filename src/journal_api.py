from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import BaseModel

from src.config import JOURNAL_CACHE_FILE, HubSettings, ensure_dirs, load_settings

GITHUB_API = "https://api.github.com"
DEFAULT_CATEGORIES = ["journal", "paper", "compound", "strategic", "auto", "examples"]


class TradeEntry(BaseModel):
    date: str
    dur: str = ""
    mkt: str = "Coins"  # Coins | Commodities
    type: str = "Long"  # Long | Short
    exit: str = "Maker"  # Maker | Taker
    cap: str
    lev: str
    open: str
    close: str
    fund: str = "0"
    reason: str = "AI Trade Hub"
    conf: str = ""
    ratio: str = ""
    charts: list[str] = []


def _default_journal_payload(account_id: str = "i1") -> dict[str, Any]:
    return {
        "journal": {
            "act": account_id,
            "list": [
                {
                    "id": account_id,
                    "name": "CoinDCX futures",
                    "trades": [],
                }
            ],
        },
        "paper": {
            "act": account_id,
            "list": [
                {
                    "id": account_id,
                    "name": "CoinDCX futures (Paper)",
                    "trades": [],
                }
            ],
        },
        "updatedAt": int(datetime.now(timezone.utc).timestamp() * 1000),
    }


def _load_local_cache(account_id: str = "i1") -> dict[str, Any]:
    ensure_dirs()
    if JOURNAL_CACHE_FILE.exists():
        try:
            data = json.loads(JOURNAL_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and ("journal" in data or "paper" in data):
                return data
        except Exception:
            pass
    return _default_journal_payload(account_id)


def _save_local_cache(payload: dict[str, Any]) -> None:
    ensure_dirs()
    JOURNAL_CACHE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _journal_path(settings: HubSettings) -> str:
    profile = (settings.journal_profile or "").strip()
    if profile:
        return f"p/{profile}/journal.json"
    return "journal.json"


async def fetch_remote_journal(settings: HubSettings) -> tuple[dict[str, Any], str | None, str]:
    """Fetch journal JSON and file SHA from private GitHub repo."""
    repo = settings.journal_github_repo.strip()
    token = settings.journal_github_token.strip()
    if not repo or not token:
        return _load_local_cache(settings.journal_account_id), None, "local_cache"

    path = _journal_path(settings)
    url = f"{GITHUB_API}/repos/{repo}/contents/{path}"
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.get(url, headers=_github_headers(token))
        if resp.status_code == 404:
            return _default_journal_payload(settings.journal_account_id), None, "github_new"
        resp.raise_for_status()
        body = resp.json()
        raw_text = base64.b64decode(body["content"]).decode("utf-8")
        data = json.loads(raw_text)
        _save_local_cache(data)
        return data, body.get("sha"), "github"


async def push_remote_journal(
    settings: HubSettings,
    payload: dict[str, Any],
    sha: str | None,
    commit_message: str = "AI Trade Hub: log trade",
) -> str:
    payload["updatedAt"] = int(datetime.now(timezone.utc).timestamp() * 1000)
    _save_local_cache(payload)

    repo = settings.journal_github_repo.strip()
    token = settings.journal_github_token.strip()
    if not repo or not token:
        return "local_cache"

    path = _journal_path(settings)
    url = f"{GITHUB_API}/repos/{repo}/contents/{path}"
    encoded = base64.b64encode(json.dumps(payload, indent=2).encode("utf-8")).decode("ascii")
    body: dict[str, Any] = {
        "message": commit_message,
        "content": encoded,
    }
    if sha:
        body["sha"] = sha

    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.put(url, headers=_github_headers(token), json=body)
        resp.raise_for_status()
    return "github"


def _extract_categories(data: dict[str, Any]) -> list[str]:
    cats: list[str] = []
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(v.get("list"), list):
            cats.append(k)
    for d in DEFAULT_CATEGORIES:
        if d not in cats:
            cats.append(d)
    return cats


async def list_trades(category: str | None = None, account_id: str | None = None) -> dict[str, Any]:
    settings = load_settings()
    data, _, source = await fetch_remote_journal(settings)

    cat = (category or settings.journal_category or "journal").strip()
    cat_obj = data.get(cat)
    if not isinstance(cat_obj, dict) or not isinstance(cat_obj.get("list"), list):
        cat_obj = {"act": account_id or settings.journal_account_id, "list": []}

    accounts = cat_obj.get("list", [])
    act_id = (account_id or settings.journal_account_id or cat_obj.get("act") or "i1").strip()

    instances = [
        {
            "id": str(acc.get("id", "")),
            "name": str(acc.get("name", acc.get("id", "Unnamed"))),
            "count": len(acc.get("trades", [])),
        }
        for acc in accounts
        if isinstance(acc, dict)
    ]

    trades: list[dict[str, Any]] = []
    matched_id = act_id
    found = False
    for acc in accounts:
        if acc.get("id") == act_id:
            trades = acc.get("trades", [])
            found = True
            break
    if not found and accounts:
        matched_id = str(accounts[0].get("id", act_id))
        trades = accounts[0].get("trades", [])

    return {
        "source": source,
        "profile": settings.journal_profile,
        "category": cat,
        "categories": _extract_categories(data),
        "account_id": matched_id,
        "instances": instances,
        "count": len(trades),
        "trades": list(reversed(trades)),
    }


async def create_journal_instance(category: str, name: str, account_id: str | None = None) -> dict[str, Any]:
    settings = load_settings()
    cat = (category or "paper").strip()
    inst_name = name.strip()
    if not inst_name:
        raise ValueError("Instance name is required.")

    data, sha, _ = await fetch_remote_journal(settings)
    cat_obj = data.get(cat)
    if not isinstance(cat_obj, dict) or not isinstance(cat_obj.get("list"), list):
        cat_obj = {"act": "", "list": []}
        data[cat] = cat_obj

    new_id = (account_id or "").strip() or f"i{uuid.uuid4().hex[:8]}"
    for existing in cat_obj["list"]:
        if existing.get("id") == new_id:
            raise ValueError(f"Instance ID '{new_id}' already exists in '{cat}'.")

    new_inst = {"id": new_id, "name": inst_name, "trades": []}
    cat_obj["list"].append(new_inst)
    cat_obj["act"] = new_id

    dest = await push_remote_journal(
        settings,
        data,
        sha,
        commit_message=f"AI Trade Hub: create {cat} instance {inst_name}",
    )
    return {
        "status": "created",
        "destination": dest,
        "category": cat,
        "instance": {"id": new_id, "name": inst_name, "count": 0},
    }


async def log_trade(
    entry: TradeEntry,
    category: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    settings = load_settings()
    data, sha, _ = await fetch_remote_journal(settings)

    cat = (category or settings.journal_category or "journal").strip()
    cat_obj = data.get(cat)
    if not isinstance(cat_obj, dict) or not isinstance(cat_obj.get("list"), list):
        cat_obj = {"act": settings.journal_account_id, "list": []}
        data[cat] = cat_obj

    accounts = cat_obj.setdefault("list", [])
    act_id = (account_id or settings.journal_account_id or cat_obj.get("act") or "i1").strip()

    target_acc = None
    for acc in accounts:
        if acc.get("id") == act_id:
            target_acc = acc
            break
    if target_acc is None:
        target_acc = {"id": act_id, "name": "CoinDCX futures", "trades": []}
        accounts.append(target_acc)

    target_acc.setdefault("trades", []).append(entry.model_dump())
    dest = await push_remote_journal(
        settings,
        data,
        sha,
        commit_message=f"AI Trade Hub ({cat}/{act_id}): {entry.type} {entry.mkt} @ {entry.open}",
    )
    return {"status": "logged", "destination": dest, "category": cat, "account_id": act_id, "trade": entry.model_dump()}
