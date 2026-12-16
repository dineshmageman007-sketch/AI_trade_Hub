from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import hmac
import secrets
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from src.chart_renderer import generate_4tf_charts
from src.ai_analyzer import (
    list_available_gemini_models,
    build_prompt_for_screenshots,
    parse_and_validate_ai_reply,
    run_gemini_api_with_screenshots,
)
from src.coindcx_client import fetch_instrument_specs, get_futures_wallet_balance
from src.config import BASE_DIR, DATA_DIR, PID_FILE, HubSettings, get_public_settings, load_settings, save_settings, update_settings_masked
from src.fsm import arm_setup_async, cancel_or_kill, check_portfolio_guardrails, get_portfolio_summary, load_all_fsms, load_fsm, process_tick
from src.learning_memory import append_learning, clear_learnings, list_learning_entries, read_learnings, save_learnings_text
from src.profiles import activate_profile, delete_profile, list_profiles, save_profile
from src.reconciler import reconcile_live_positions_on_startup
from src.shadow_tracker import get_shadow_stats
from src.ws_feed import get_ws_status, ws_feed_loop
from src.health import check_all_health
from src.journal_api import TradeEntry, create_journal_instance, list_trades, log_trade
from src.live_poller import compute_atr_pct, fetch_live_candles, get_poller_status, live_market_polling_loop
from src.market_data import get_uploads_dir
from src.prompt_manager import delete_prompt, list_prompts, read_prompt, save_prompt, seed_default_prompt
from src.risk_engine import TradeSetupInput, ValidatedSetup, validate_setup
from src.scheduler import (
    auto_analysis_scheduler_loop,
    get_scheduler_status,
    reset_scheduler_timer,
    run_scheduled_analysis_once,
)
from src.telegram_bot import send_telegram_alert, telegram_polling_loop
from src.vps_deployer import deploy_to_vps_sync
from src.trigger_dsl import MarketTick

WEB_INDEX = BASE_DIR / "web" / "index.html"
JOURNAL_INDEX = BASE_DIR / "web" / "journal_app.html"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    seed_default_prompt()
    load_settings()
    load_fsm()
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    try:
        await reconcile_live_positions_on_startup()
    except Exception:
        pass

    def _active_syms() -> list[str]:
        return [
            s for s, f in load_all_fsms().items()
            if f.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
        ]

    stop_event = asyncio.Event()
    tg_task = asyncio.create_task(
        telegram_polling_loop(
            stop_event,
            load_fsm,
            cancel_or_kill,
            portfolio_fn=get_portfolio_summary,
            scan_fn=run_scheduled_analysis_once,
        )
    )
    ws_task = asyncio.create_task(ws_feed_loop(stop_event, _active_syms))
    poll_task = asyncio.create_task(live_market_polling_loop(stop_event))
    sched_task = asyncio.create_task(auto_analysis_scheduler_loop(stop_event))
    yield
    stop_event.set()
    tg_task.cancel()
    ws_task.cancel()
    poll_task.cancel()
    sched_task.cancel()
    if PID_FILE.exists():
        try:
            PID_FILE.unlink()
        except Exception:
            pass


app = FastAPI(title="AI Trade Hub", version="0.5.0", lifespan=lifespan)


@app.middleware("http")
async def hub_auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        settings = load_settings()
        token = settings.hub_auth_token.strip()
        if settings.deployment_mode == "VPS_HEADLESS" and not token:
            token = secrets.token_urlsafe(24)
            update_settings_masked({"hub_auth_token": token})
        if token:
            provided = request.headers.get("X-Hub-Token", "") or request.cookies.get("hub_token", "")
            if not provided or not hmac.compare_digest(provided, token):
                return JSONResponse({"detail": "Unauthorized: valid X-Hub-Token required."}, status_code=401)
    return await call_next(request)


class PromptSaveRequest(BaseModel):
    name: str
    content: str


class CancelRequest(BaseModel):
    reason: str = "Manual Cancel / Kill Switch"
    symbol: str | None = None


class ImportReplyRequest(BaseModel):
    raw_reply: str
    auto_arm: bool = True


@app.get("/")
def serve_ui():
    if not WEB_INDEX.exists():
        raise HTTPException(status_code=404, detail="UI file missing")
    return FileResponse(WEB_INDEX)


@app.get("/journal-app")
def serve_journal_app():
    if not JOURNAL_INDEX.exists():
        raise HTTPException(status_code=404, detail="Journal app missing")
    return FileResponse(JOURNAL_INDEX)


@app.get("/api/journal/sync-config")
def api_journal_sync_config():
    s = load_settings()
    return {
        "repo": s.journal_github_repo,
        "token": s.journal_github_token,
        "profile": s.journal_profile,
    }


@app.get("/api/health")
async def api_health(offline: bool = False):
    return await check_all_health(offline_mock=offline)


@app.get("/api/settings")
def api_get_settings():
    return get_public_settings()


@app.get("/api/settings/export")
def api_export_settings():
    return JSONResponse(
        content=load_settings().model_dump(),
        headers={"Content-Disposition": 'attachment; filename="aitradehub_settings.json"'},
    )


@app.post("/api/settings/import")
def api_import_settings(payload: dict):
    try:
        imported = HubSettings.model_validate(payload)
        save_settings(imported)
        return {"status": "imported", "settings": get_public_settings()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/settings")
def api_update_settings(patch: dict):
    update_settings_masked(patch)
    return {"status": "saved", "settings": get_public_settings()}


@app.get("/api/gemini/models")
async def api_gemini_models():
    settings = load_settings()
    try:
        return {"models": await list_available_gemini_models(settings.gemini_api_key)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/coindcx/balance")
async def api_coindcx_balance():
    try:
        return await get_futures_wallet_balance()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class VpsDeployRequest(BaseModel):
    host: str
    port: int = 22
    username: str = "ubuntu"
    password: str = ""
    ssh_key_pem: str = ""


@app.post("/api/vps/deploy")
async def api_vps_deploy(req: VpsDeployRequest):
    try:
        return await asyncio.to_thread(
            deploy_to_vps_sync,
            req.host,
            req.port,
            req.username,
            req.password,
            req.ssh_key_pem,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/telegram/test")
async def api_telegram_test():
    res = await send_telegram_alert("<b>AI Trade Hub:</b> Telegram connection verified!")
    if not res.get("sent"):
        raise HTTPException(status_code=400, detail=res.get("reason", "Failed to send"))
    return res


@app.get("/api/prompts")
def api_list_prompts():
    return {"prompts": list_prompts()}


@app.get("/api/prompts/{name}")
def api_read_prompt(name: str):
    try:
        return {"name": name, "content": read_prompt(name)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/prompts")
def api_save_prompt(req: PromptSaveRequest):
    try:
        return {"status": "saved", "prompt": save_prompt(req.name, req.content)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/prompts/{name}")
def api_delete_prompt(name: str):
    try:
        delete_prompt(name)
        return {"status": "deleted", "name": name}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class JournalInstanceCreateRequest(BaseModel):
    category: str = "paper"
    name: str
    account_id: str = ""
    set_active: bool = True


class JournalSelectRequest(BaseModel):
    category: str
    account_id: str


@app.get("/api/journal/trades")
async def api_journal_trades(category: str | None = None, account_id: str | None = None):
    try:
        return await list_trades(category=category, account_id=account_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/journal/instances")
async def api_journal_create_instance(req: JournalInstanceCreateRequest):
    try:
        res = await create_journal_instance(req.category, req.name, req.account_id or None)
        if req.set_active:
            update_settings_masked({
                "journal_category": res["category"],
                "journal_account_id": res["instance"]["id"],
            })
        return res
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/journal/select")
def api_journal_select(req: JournalSelectRequest):
    update_settings_masked({
        "journal_category": req.category,
        "journal_account_id": req.account_id,
    })
    return {"status": "selected", "category": req.category, "account_id": req.account_id}


@app.post("/api/journal/trades")
async def api_journal_log_trade(entry: TradeEntry, category: str | None = None, account_id: str | None = None):
    try:
        return await log_trade(entry, category=category, account_id=account_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/uploads/{filename}")
def api_get_upload(filename: str):
    safe = Path(filename).name
    target = get_uploads_dir() / safe
    if not target.exists():
        raise HTTPException(status_code=404, detail="Chart not found")
    return FileResponse(target)


@app.get("/api/analyze/prompt_bundle")
def api_prompt_bundle(symbol: str = "BTCUSDT", prompt_name: str | None = None):
    settings = load_settings()
    pname = prompt_name or settings.active_prompt
    try:
        return {"prompt_bundle": build_prompt_for_screenshots(pname, symbol, settings=settings, daily_pnl_r=load_fsm().daily_pnl_r)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/analyze/upload")
async def api_analyze_upload(
    symbol: str = Form("BTCUSDT"),
    prompt_name: str = Form(""),
    auto_arm: bool = Form(True),
    files: list[UploadFile] = File(default=[]),
):
    settings = load_settings()
    fsm = load_fsm()
    pname = prompt_name or settings.active_prompt
    uploads_dir = get_uploads_dir()

    for old in uploads_dir.glob("*"):
        if old.is_file():
            old.unlink()

    saved_paths: list[Path] = []
    for idx, f in enumerate(files[:4]):
        ext = Path(f.filename or "ss.png").suffix or ".png"
        dest = uploads_dir / f"tf_{idx + 1}{ext}"
        dest.write_bytes(await f.read())
        saved_paths.append(dest)

    auto_generated_urls: list[str] = []
    if not saved_paths:
        if settings.analysis_mode == "FULL_AUTO_API":
            try:
                saved_paths = await generate_4tf_charts(symbol, limit=150)
                auto_generated_urls = [f"/api/uploads/{p.name}" for p in saved_paths]
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Auto-chart generation failed: {exc}") from exc
        else:
            raise HTTPException(status_code=400, detail="Please attach 1 to 4 TradingView screenshots.")

    prompt_text = build_prompt_for_screenshots(pname, symbol, settings=settings, daily_pnl_r=fsm.daily_pnl_r)

    if settings.analysis_mode == "MANUAL_BRIDGE":
        return {
            "mode": "MANUAL_BRIDGE",
            "prompt_bundle": prompt_text,
            "screenshots_count": len(saved_paths),
            "message": "Prompt copied! Paste your 4 screenshots + this prompt into Gemini Plus, then paste the reply below.",
        }

    try:
        model_meta: dict[str, Any] = {}
        raw_reply = await run_gemini_api_with_screenshots(prompt_text, saved_paths, settings, meta_out=model_meta)
        live_px, live_atr, inst_specs = None, None, None
        try:
            c15 = await fetch_live_candles(symbol, "15m", limit=20)
            if c15:
                live_px = c15[-1]["close"]
                live_atr = compute_atr_pct(c15, 14)
        except Exception:
            pass
        if settings.trading_mode == "LIVE":
            try:
                inst_specs = await fetch_instrument_specs(symbol)
            except Exception:
                pass
        has_open = fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
        result = parse_and_validate_ai_reply(
            raw_reply,
            settings=settings,
            daily_pnl_r=fsm.daily_pnl_r,
            consecutive_full_losses=fsm.consecutive_full_losses,
            has_open_trade=has_open,
            live_coindcx_price=live_px,
            live_atr_15m_pct=live_atr,
            instrument_specs=inst_specs,
        )
        armed = False
        if auto_arm and result["validated"] and result["validated"]["approved"]:
            await arm_setup_async(ValidatedSetup.model_validate(result["validated"]))
            armed = True

        return {
            "mode": "FULL_AUTO_API",
            "raw_reply": raw_reply,
            "result": result,
            "armed": armed,
            "generated_charts": auto_generated_urls,
            "model_used": model_meta.get("used_model"),
            "fallback_from": model_meta.get("fallback_from"),
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/analyze/import")
async def api_analyze_import(req: ImportReplyRequest):
    settings = load_settings()
    fsm = load_fsm()
    has_open = fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
    try:
        result = parse_and_validate_ai_reply(
            req.raw_reply,
            settings=settings,
            daily_pnl_r=fsm.daily_pnl_r,
            consecutive_full_losses=fsm.consecutive_full_losses,
            has_open_trade=has_open,
        )
        armed = False
        if req.auto_arm and result["validated"] and result["validated"]["approved"]:
            await arm_setup_async(ValidatedSetup.model_validate(result["validated"]))
            armed = True
        return {"result": result, "armed": armed}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/fsm/state")
def api_fsm_state(symbol: str | None = None):
    data = load_fsm(symbol).model_dump()
    data["poller"] = get_poller_status()
    data["scheduler"] = get_scheduler_status()
    data["portfolio"] = get_portfolio_summary()
    data["ws"] = get_ws_status()
    return data


@app.get("/api/fsm/all")
def api_fsm_all():
    return {
        "portfolio": get_portfolio_summary(),
        "poller": get_poller_status(),
        "ws": get_ws_status(),
    }


@app.post("/api/fsm/reconcile")
async def api_fsm_reconcile():
    return await reconcile_live_positions_on_startup()


class SchedulerConfigRequest(BaseModel):
    auto_schedule_enabled: bool
    auto_schedule_mode: str = "INTERVAL"
    auto_schedule_interval_min: int = 60
    auto_schedule_fixed_times: str = "09:15, 13:30, 18:00"
    auto_schedule_symbol: str = "BTCUSDT"


@app.get("/api/scheduler/status")
def api_scheduler_status():
    return get_scheduler_status()


@app.post("/api/scheduler/config")
def api_scheduler_config(req: SchedulerConfigRequest):
    mode = "FIXED_TIMES" if req.auto_schedule_mode == "FIXED_TIMES" else "INTERVAL"
    update_settings_masked({
        "auto_schedule_enabled": bool(req.auto_schedule_enabled),
        "auto_schedule_mode": mode,
        "auto_schedule_interval_min": max(5, int(req.auto_schedule_interval_min or 60)),
        "auto_schedule_fixed_times": req.auto_schedule_fixed_times.strip(),
        "auto_schedule_symbol": (req.auto_schedule_symbol or "BTCUSDT").upper(),
    })
    reset_scheduler_timer()
    return get_scheduler_status()


@app.post("/api/scheduler/run-now")
async def api_scheduler_run_now():
    res = await run_scheduled_analysis_once(force=True)
    return {"result": res, "scheduler": get_scheduler_status()}


@app.post("/api/fsm/validate")
def api_fsm_validate(setup: TradeSetupInput):
    settings = load_settings()
    fsm = load_fsm()
    has_open = fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
    return validate_setup(
        setup,
        settings,
        daily_pnl_r=fsm.daily_pnl_r,
        consecutive_full_losses=fsm.consecutive_full_losses,
        has_open_trade=has_open,
    )


@app.post("/api/fsm/arm")
async def api_fsm_arm(setup: TradeSetupInput):
    settings = load_settings()
    fsm = load_fsm()
    has_open = fsm.state in ("ARMED", "LIMIT_PLACED", "IN_POSITION")
    validated = validate_setup(
        setup,
        settings,
        daily_pnl_r=fsm.daily_pnl_r,
        consecutive_full_losses=fsm.consecutive_full_losses,
        has_open_trade=has_open,
    )
    if not validated.approved:
        raise HTTPException(status_code=400, detail=validated.reject_reason)
    return await arm_setup_async(validated)


@app.post("/api/fsm/tick")
async def api_fsm_tick(tick: MarketTick):
    return await process_tick(tick)


@app.post("/api/fsm/cancel")
async def api_fsm_cancel(req: CancelRequest | None = None):
    reason = req.reason if req else "Manual Cancel / Kill Switch"
    sym = req.symbol if req else None
    return await cancel_or_kill(reason, symbol=sym)



class LearningSaveRequest(BaseModel):
    content: str = ""
    append_lesson: str = ""
    symbol: str = ""


@app.get("/api/learnings")
def api_get_learnings():
    return {
        "markdown": read_learnings(max_chars=12000),
        "entries": list_learning_entries(),
    }


@app.post("/api/learnings")
def api_save_learnings(req: LearningSaveRequest):
    if req.append_lesson.strip():
        entry = append_learning(req.append_lesson, symbol=req.symbol, source="manual")
        return {"status": "appended", "entry": entry, "markdown": read_learnings(max_chars=12000)}
    saved = save_learnings_text(req.content)
    return {"status": "saved", "markdown": saved}


@app.delete("/api/learnings")
def api_clear_learnings():
    clear_learnings()
    return {"status": "cleared"}


@app.get("/api/shadow/stats")
def api_shadow_stats():
    return get_shadow_stats()


class ProfileSaveRequest(BaseModel):
    name: str
    patch: dict = {}


class ProfileActivateRequest(BaseModel):
    name: str


@app.get("/api/profiles")
def api_list_profiles():
    return list_profiles()


@app.post("/api/profiles")
def api_save_profile(req: ProfileSaveRequest):
    try:
        return save_profile(req.name, req.patch or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/profiles/activate")
def api_activate_profile(req: ProfileActivateRequest):
    try:
        return activate_profile(req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/profiles/{name}")
def api_delete_profile(name: str):
    try:
        return delete_profile(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/shutdown")
def api_shutdown():
    def _stop():
        time.sleep(0.4)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop, daemon=True).start()
    return JSONResponse({"status": "shutting_down"})


if __name__ == "__main__":
    import socket
    import sys
    import webbrowser
    import uvicorn

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    log_path = DATA_DIR / "hub.log"

    # If already running on 127.0.0.1:8765, open the UI in browser and exit cleanly
    try:
        with socket.create_connection(("127.0.0.1", 8765), timeout=0.4):
            if "--no-browser" not in sys.argv:
                webbrowser.open("http://127.0.0.1:8765")
            sys.exit(0)
    except OSError:
        pass

    if sys.stdout is None or sys.stderr is None or getattr(sys, "frozen", False) or "--log-file" in sys.argv:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None or getattr(sys, "frozen", False) or "--log-file" in sys.argv:
            sys.stdout = log_file
        if sys.stderr is None or getattr(sys, "frozen", False) or "--log-file" in sys.argv:
            sys.stderr = log_file

    if "--no-browser" not in sys.argv:
        def _open_ui():
            time.sleep(1.2)
            try:
                webbrowser.open("http://127.0.0.1:8765")
            except Exception:
                pass
        threading.Thread(target=_open_ui, daemon=True).start()

    uvicorn.run(app, host="127.0.0.1", port=8765)
