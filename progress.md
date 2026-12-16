# AI TRADE HUB — HANDOFF & PROGRESS
> Read this first after any context reset or zip update.
> Last updated: 2026-12-16 | Current version: v0.6.0 (Step 5.32)

## CURRENT STATE
- **All core modules & tests passing:** `test_step1.py` .. `test_step5.py` + `live_poller` shared-client, min-lot safeguard, pre-arm wick filter, LIVE kill-switch position close, and VPS auth middleware tests.
- **Full Auto & Manual Bridge:** Dual AI modes (`FULL_AUTO_API` with 150-bar 4-TF TradingView-style chart generation + click-to-expand lightbox + Hands-Free Auto-Schedule, and `MANUAL_BRIDGE` for Gemini Plus web).
- **Execution & Safety:** `v14.2` risk engine, `0.4s` persistent keep-alive CoinDCX watcher, pre-arm candle wick guard, LIVE min-lot safeguard, LIVE order reconciliation & kill-switch close, and VPS `X-Hub-Token` auth + `127.0.0.1` SSH-tunnel Docker binding.
- **Trade Journal & Ghost Launch:** Embedded `web/journal_app.html` (`/journal-app`) with GitHub sync, and windowless `pythonw.exe` launch (`start_hub.bat` / `start_hub_ghost.vbs`).

## VPS AUTH & TOKEN FLOW
- On **Deploy to VPS**, `src/vps_deployer.py` pre-generates a 24-byte `hub_auth_token` (if empty), embeds it into `data/settings.json` (`deployment_mode = "VPS_HEADLESS"`), verifies the host against `~/.ssh/known_hosts` (`RejectPolicy`), binds Docker to `127.0.0.1:8765:8765`, and returns `ssh_tunnel_cmd` + `hub_auth_token` to the UI.
- Open `ssh -L 8765:127.0.0.1:8765 user@host`, browse to `http://127.0.0.1:8765`, and enter the token when prompted (`X-Hub-Token` header saved in `localStorage`).

## REMAINING WORK
- Optional next phase (after user tests Paper Trading): package cross-platform `.msi` / `.apk` + GitHub Actions CI.

## FUTURE GOALS (SCALING ROADMAP)
- **Multi-Symbol Auto-Watching:** Run concurrent independent watchers & FSMs across multiple symbols (e.g., `BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `XAUUSDT`) instead of one active symbol at a time.
- **Per-Symbol Independent Schedules:** Separate interval and fixed-time AI analysis schedules per symbol (with portfolio-level daily risk & max concurrent exposure caps).
- **Scale With Capital:** Expand into dedicated static-IP VPS 24/7 execution, multi-account/multi-strategy routing, and cross-platform `.msi`/`.apk` builds as equity and worth grow.

---
# HISTORY
- 2026-12-15 (Step 1): Created `AITradeHub` skeleton, Trade Journal GitHub Sync API, Prompt Studio, 5-dot Health Monitor, clean Windows launchers.
- 2026-12-15 (Step 2): Fixed Market Feed to CoinDCX Public Candles, built `risk_engine.py`, `trigger_dsl.py`, `fsm.py`, and Paper Simulator.
- 2026-12-15 (Step 3): Switched to user-uploaded TradingView screenshots (`Ctrl+V`/drag-drop), simplified Dashboard to 2 clean cards, removed matplotlib.
- 2026-12-15 (Step 4): Built `coindcx_client.py` (HMAC-SHA256 orders + TP/SL + Paper mode) and `telegram_bot.py` (alerts + `/status` `/kill`).
- 2026-12-15 (Step 5): Built `live_poller.py` (5s hands-free CoinDCX watcher + VWAP/RSI/BOS) and `vps/` Docker deployment bundle; passed all 5 test suites.
- 2026-12-15 (Step 5.1): Added shared dependencies launcher, Settings Export/Import `.json`, Gemini `Fetch Models` picker, and automatic Free-Tier no-search fallback on 400/429.
- 2026-12-15 (Step 5.2): Deduplicated Activity Log entries (only logs on state/step changes), made trigger messages plain-English, added 5s timestamp to Watcher badge, and added 1-click CoinDCX Futures wallet balance Sync in Settings.
- 2026-12-15 (Step 5.3): Injected live Equity (INR), 1.0R/0.5R risk budget, max leverage, min Net R:R, and daily PnL directly into `build_prompt_for_screenshots` for both Full Auto and Manual Bridge.
- 2026-12-15 (Step 5.4): Added full multi-category (`journal`, `paper`, `compound`, `strategic`, `auto`, `examples`) and multi-instance switching + creation in `src/journal_api.py` and the Trade Journal tab.
- 2026-12-15 (Step 5.5): Added `src/vps_deployer.py`, `POST /api/vps/deploy`, and a 1-Click Deploy to VPS card in Settings & APIs (auto-installs Docker, uploads app + keys with `VPS_HEADLESS` mode, and starts 24/7).
- 2026-12-15 (Step 5.6): Hardened `src/vps_deployer.py` for universal Linux VPS support (Ubuntu/Debian/RHEL/Alma/Rocky, auto-install `curl` + Docker, auto-open `8765/tcp` on `ufw`/`firewalld`, supports password & Ed25519/RSA/ECDSA keys).
- 2026-12-15 (Step 5.7): Embedded the full `AI_trade_journal` web app (`web/journal_app.html` via `/journal-app`) inside the Trade Journal tab, removed the Auto Simulator section, and auto-seeded GitHub sync from `AITradeHub` Settings.
- 2026-12-15 (Step 5.8): Made Trade Journal tab full-bleed edge-to-edge, matched `AI Trade Hub` colors, and hid redundant inner `AI Trade Journal` / `My Trades` header so it blends seamlessly.
- 2026-12-15 (Step 5.9): Eliminated the outer scrollbar on the Trade Journal tab (flex `100vh` layout) and wired `journal_app.html` instance/category switches directly to `POST /api/journal/select` so auto-logged AI trades go to whichever instance you pick.
- 2026-12-15 (Step 5.10): Added GET/POST fallback and detailed CoinDCX error reporting to `get_futures_wallet_balance`, including `balance + locked_balance`.
- 2026-12-15 (Step 5.11): Added missing `syncCoinDCXBalance()` and `deployToVps()` JS functions in `web/index.html` and verified all 17 `onclick` handlers.
- 2026-12-15 (Step 5.12): Verified live CoinDCX private wallet access in `_check_coindcx`; shows an orange dot + current IP hint when CoinDCX rejects the key.
- 2026-12-15 (Step 5.13): Upgraded `live_poller.py` to 1.0s tick-level polling while `ARMED`/`LIMIT_PLACED`/`IN_POSITION` (5.0s idle) and 1.5s Dashboard Watcher badge refresh.
- 2026-12-15 (Step 5.14): Switched `live_poller.py` to a persistent HTTP keep-alive `AsyncClient` polling CoinDCX Futures every `0.4s` (~2.5 ticks/sec) when active.
- 2026-12-15 (Step 5.15): Added `src/chart_renderer.py` rendering 150-bar TradingView-style 4-TF charts (1D, 1H, 15m, 5m) with Session VWAP ±1σ bands, Volume histogram, RSI(14)+SMA, and right-axis price tags—automatically used in `FULL_AUTO_API` when no manual screenshots are attached.
- 2026-12-15 (Step 5.16): Added a Gemini Model selector + Fetch button directly inside the Dashboard's Full Auto box (auto-synced with Settings) and fixed `thumbRow` preview target for auto-generated 4-TF charts.
- 2026-12-15 (Step 5.17): Fixed `_pick_fallback_model` self-retry loop on 404 (excludes the failing model + non-vision `tts`/`image`/`embedding`/`robotics`/`computer-use` models) and filtered `fetchDashGeminiModels()` in Dashboard to vision-capable `generateContent` models.
- 2026-12-15 (Step 5.18): Added explicit fallback model reporting (`model_used`, `fallback_from`) in `src/ai_analyzer.py`, `/api/analyze/upload`, and the Dashboard status/toast notification so the UI shows which model was used or fell back to.
- 2026-12-15 (Step 5.19): Made Windows launch completely ghosted (`start_hub.bat` now launches `pythonw.exe -m src.app --log-file` and exits immediately; added `start_hub_ghost.vbs` for zero-window launch; logs go to `data/hub.log`).
- 2026-12-15 (Step 5.20): Added a click-to-expand chart lightbox modal (`#chartLightbox`) in `web/index.html` for both auto-generated 4-TF charts and uploaded screenshots, with Prev/Next arrows and `Esc`/Arrow-key navigation.
- 2026-12-15 (Step 5.21): Added **Hands-Free Auto-Schedule** (`src/scheduler.py`, `/api/scheduler/config`, `/api/scheduler/run-now`, and Dashboard Full Auto panel) supporting both **Interval** (`Every X Minutes`) and **Fixed Daily Times** (`HH:MM` 24h local time), auto-skipping when a setup is already `ARMED`/`LIMIT_PLACED`/`IN_POSITION` or daily risk limits are reached.
- 2026-12-15 (Step 5.22): Full codebase & zip audit—removed 5 dead legacy journal DOM references from `web/index.html`, synced `dashSymbol` changes directly to `auto_schedule_symbol`, verified zero missing HTML IDs / JS syntax errors via `node --check`, verified all FastAPI routes via `TestClient`, and passed all 5 test suites.
- 2026-12-15 (Step 5.23): Fixed the root cause of post-entry VWAP trigger hallucinations by replacing the misleading `TOUCH_ABOVE` + `CANDLE_CLOSE_BELOW_VWAP` schema example in `JSON_CONTRACT_FOOTER` (`src/ai_analyzer.py`) with `IMMEDIATE` + explicit Trigger-Before-Entry rules, updating `DEFAULT_V14_2_PROMPT`, and adding a Trigger Sanity Guard in `src/risk_engine.py` that rejects LIMIT triggers >25% of the way toward TP.
- 2026-12-15 (Step 5.24): Restored the full, unabridged original `AI TRADE ANALYST (v14.2, Risk-First Futures)` prompt (~7.7KB) into `src/prompt_manager.py` (with automatic upgrade from the earlier condensed default) plus gentle Trigger Guidance in `JSON_CONTRACT_FOOTER`.
- 2026-12-15 (Step 5.25): Merged full original `v14.2` analytical intelligence (`FIND THE SETUP`, `RESEARCH`, `INPUT` safeguards, `SKIP ONLY WHEN`, full `CONFIDENCE` 100-pt rubric, and `RISK MANAGEMENT`) into `DEFAULT_V14_2_PROMPT` (`src/prompt_manager.py`) while omitting only redundant manual-chat formatting replaced by `JSON_CONTRACT_FOOTER`.
- 2026-12-15 (Step 5.26): Fixed `live_poller.py` shared-client parsing indentation bug, added pre-arm candle wick guard (`armed_at_ms`), enforced LIVE minimum-lot rejection in `risk_engine.py` (removing `0.001` risk-oversize floor in `fsm.py`) + configurable `inr_per_usdt`, added `close_futures_position` on `IN_POSITION` kill switch + LIVE order status reconciliation + `post_only` fallback, added VPS `HUB_AUTH_TOKEN` middleware & `127.0.0.1:8765` Docker binding, and synced `progress.md`.
- 2026-12-16 (Step 5.27): Hardened LIVE execution (`ARMED->LIMIT_PLACED` gated on `PAPER`, verified CoinDCX `/data/instrument`, `/positions`, `/positions/exit` endpoints, step-size `floor_to_step`, failed-kill stays `IN_POSITION` + loud Telegram alert, killed trades compute R and run `_close_trade`, pre-seeded `hub_auth_token` + `RejectPolicy` + SSH tunnel UI, live `15m` ATR & CoinDCX basis injection, `1.2s`/`5-25` candle polling, post-arm high/low tracking, and `tools/test_step6.py`).
- 2026-12-16 (Step 5.28): Closed remaining pre-LIVE gaps: wrapped `set_position_tpsl` with retry + emergency market exit (`_attach_tpsl_or_emergency_exit`), ensured `_close_trade` verifies & exits any still-open CoinDCX position on software SL/TP/BE, enforced `valid_until_ist` expiry, cancelled on `place_futures_order` rejection + validated live `fetch_instrument_specs`, expanded session VWAP/RSI fetch to `limit=200` from IST midnight, removed misfiring position-based order-status fallback, and reset `post_arm_high`/`low` at fill.
