from __future__ import annotations

import asyncio
from typing import Any

import httpx

from src.config import HubSettings, load_settings, update_settings_masked


async def send_telegram_alert(text: str, settings: HubSettings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    token = settings.telegram_bot_token.strip()
    chat_id = settings.telegram_chat_id.strip()
    if not token or not chat_id:
        return {"sent": False, "reason": "Telegram token or chat_id not configured"}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"})
            resp.raise_for_status()
            return {"sent": True, "result": resp.json()}
    except Exception as exc:
        return {"sent": False, "reason": str(exc)[:100]}


def format_setup_alert(event_title: str, setup_dict: dict[str, Any], extra: str = "") -> str:
    lines = [
        f"<b>AI Trade Hub — {event_title}</b>",
        f"<b>{setup_dict.get('direction')} {setup_dict.get('symbol')}</b>",
        f"Entry: <code>{setup_dict.get('entry_price')}</code> | SL: <code>{setup_dict.get('stop_loss')}</code> | TP: <code>{setup_dict.get('take_profit')}</code>",
        f"Lev: {setup_dict.get('leverage')}x | Cap: Rs {setup_dict.get('capital_margin_inr')} | Net R:R: {setup_dict.get('net_rr')}",
    ]
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def handle_telegram_command(
    cmd_text: str,
    get_fsm_fn,
    cancel_fn,
    portfolio_fn=None,
    scan_fn=None,
) -> str:
    parts = cmd_text.strip().split()
    cmd = parts[0].lower() if parts else ""
    arg = parts[1].upper() if len(parts) > 1 else ""

    if cmd == "/status":
        if portfolio_fn is not None:
            port = portfolio_fn()
            active_syms = port.get("active_symbols") or []
            if active_syms:
                blocks = []
                for sym in active_syms:
                    f_dict = port["symbols"].get(sym, {})
                    setup_d = f_dict.get("setup") or {}
                    blocks.append(
                        f"• <b>{sym}</b> ({f_dict.get('state')}): {setup_d.get('direction')} @ <code>{setup_d.get('entry_price')}</code> | SL <code>{f_dict.get('active_sl')}</code>"
                    )
                return (
                    f"<b>AI Trade Hub — Portfolio Status</b>\n"
                    + "\n".join(blocks)
                    + f"\nPortfolio Daily PnL: <code>{port.get('portfolio_daily_pnl_r', 0.0):+.2f}R</code>"
                )
        fsm = get_fsm_fn()
        if not fsm.setup:
            return f"<b>AI Trade Hub</b>\nState: <code>{fsm.state}</code>\nDaily PnL: <code>{fsm.daily_pnl_r:+.2f}R</code>"
        return format_setup_alert(
            f"STATUS ({fsm.state})",
            fsm.setup.model_dump(),
            extra=f"Active SL: <code>{fsm.active_sl}</code> | Daily PnL: <code>{fsm.daily_pnl_r:+.2f}R</code>",
        )

    if cmd == "/risk":
        settings = load_settings()
        if portfolio_fn is not None:
            port = portfolio_fn()
            return (
                f"<b>AI Trade Hub — Portfolio Risk</b>\n"
                f"Active Setups: <code>{port['active_count']}/{settings.max_concurrent_positions}</code> "
                f"(In Position: <code>{port['in_position_count']}</code>)\n"
                f"Margin Used: <code>Rs {port['margin_used_inr']:.2f}</code> / Equity <code>Rs {settings.equity_inr:.2f}</code>\n"
                f"Portfolio Daily PnL: <code>{port['portfolio_daily_pnl_r']:+.2f}R</code> (Stop: <code>{settings.portfolio_daily_stop_r:.2f}R</code>)"
            )
        fsm = get_fsm_fn()
        return f"<b>AI Trade Hub — Risk</b>\nDaily PnL: <code>{fsm.daily_pnl_r:+.2f}R</code>"

    if cmd == "/pause":
        update_settings_masked({"auto_schedule_enabled": False})
        return "<b>Auto-Schedule Paused</b>\nOpen trades remain protected; no new scheduled scans will run."

    if cmd == "/resume":
        update_settings_masked({"auto_schedule_enabled": True})
        return "<b>Auto-Schedule Resumed</b>"

    if cmd == "/scan":
        target = arg or load_settings().auto_schedule_symbol or "BTCUSDT"
        if scan_fn is None:
            return "Scan handler unavailable."
        res = await scan_fn(force=True, symbol_override=target)
        return f"<b>Scan {target}</b>\nStatus: <code>{res.get('status')}</code>\n{res.get('message', '')}"

    if cmd == "/kill":
        if arg:
            try:
                fsm = await cancel_fn("Telegram /kill command", symbol=arg)
            except TypeError:
                fsm = await cancel_fn("Telegram /kill command")
        else:
            fsm = await cancel_fn("Telegram /kill command")
        return f"<b>Kill Switch Executed</b>\nState: <code>{fsm.state}</code>"

    return (
        "<b>AI Trade Hub Commands:</b>\n"
        "/status — Active setups &amp; Daily R\n"
        "/risk — Concurrent positions, margin &amp; Daily R\n"
        "/pause — Pause Auto-Schedule (keeps open trades)\n"
        "/resume — Resume Auto-Schedule\n"
        "/scan BTCUSDT — Run on-demand 4-TF AI scan\n"
        "/kill [SYMBOL|ALL] — Cancel armed setup / close open trade"
    )


async def telegram_polling_loop(
    stop_event: asyncio.Event,
    get_fsm_fn,
    cancel_fn,
    portfolio_fn=None,
    scan_fn=None,
) -> None:
    offset = 0
    while not stop_event.is_set():
        settings = load_settings()
        token = settings.telegram_bot_token.strip()
        allowed_chat = settings.telegram_chat_id.strip()
        if token and allowed_chat:
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(
                        f"https://api.telegram.org/bot{token}/getUpdates",
                        params={"offset": offset, "timeout": 5},
                    )
                if resp.status_code == 200:
                    for upd in resp.json().get("result", []):
                        offset = upd["update_id"] + 1
                        msg = upd.get("message", {})
                        chat_id = str(msg.get("chat", {}).get("id", ""))
                        text = msg.get("text", "")
                        if chat_id == allowed_chat and text.startswith("/"):
                            reply = await handle_telegram_command(
                                text,
                                get_fsm_fn,
                                cancel_fn,
                                portfolio_fn=portfolio_fn,
                                scan_fn=scan_fn,
                            )
                            await send_telegram_alert(reply, settings)
            except Exception:
                pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass
