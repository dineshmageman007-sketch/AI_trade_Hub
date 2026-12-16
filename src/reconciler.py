from __future__ import annotations

from typing import Any

from src.coindcx_client import get_futures_order_status, get_futures_position
from src.config import HubSettings, load_settings
from src.fsm import _attach_tpsl_or_emergency_exit, _close_trade, _now_ist_str, load_all_fsms, save_fsm
from src.telegram_bot import send_telegram_alert


async def reconcile_live_positions_on_startup(settings: HubSettings | None = None) -> dict[str, Any]:
    """Re-sync active FSMs against CoinDCX orders/positions after a restart."""
    settings = settings or load_settings()
    if settings.trading_mode != "LIVE":
        return {"status": "skipped", "reason": "Not in LIVE mode", "changes": []}

    all_fsms = load_all_fsms()
    changes: list[str] = []

    for sym, fsm in all_fsms.items():
        if not fsm.setup or fsm.state not in ("LIMIT_PLACED", "IN_POSITION"):
            continue
        setup = fsm.setup
        if fsm.state == "LIMIT_PLACED" and fsm.active_order_id:
            try:
                ost = await get_futures_order_status(fsm.active_order_id, sym, settings)
                st = ost.get("status", "")
                if st in ("filled", "partially_filled"):
                    fsm.state = "IN_POSITION"
                    fsm.opened_at_ist = fsm.opened_at_ist or _now_ist_str()
                    save_fsm(fsm)
                    await _attach_tpsl_or_emergency_exit(fsm, setup.take_profit, setup.stop_loss, settings)
                    changes.append(f"{sym}: LIMIT_PLACED -> IN_POSITION (filled while offline)")
                elif st in ("cancelled", "rejected", "expired"):
                    fsm.state = "CANCELLED"
                    fsm.closed_at_ist = _now_ist_str()
                    fsm.close_reason = f"RECONCILED_{st.upper()}"
                    save_fsm(fsm)
                    changes.append(f"{sym}: LIMIT_PLACED -> CANCELLED ({st} while offline)")
            except Exception as exc:
                changes.append(f"{sym}: order reconcile error ({exc})")

        elif fsm.state == "IN_POSITION":
            try:
                pos = await get_futures_position(sym, settings)
                if pos is None:
                    # Position closed on exchange while hub was offline
                    close_px = fsm.last_known_price or setup.entry_price
                    await _close_trade(fsm, close_px, 0.0, "RECONCILED_OFFLINE_EXIT", already_exited=True)
                    changes.append(f"{sym}: IN_POSITION -> CLOSED (exited on exchange while offline)")
            except Exception as exc:
                changes.append(f"{sym}: position reconcile error ({exc})")

    if changes:
        await send_telegram_alert("<b>CoinDCX Startup Reconciliation</b>\n" + "\n".join(changes))
    return {"status": "reconciled", "changes": changes}
