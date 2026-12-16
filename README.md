# AI Trade Hub (`AITradeHub`)

Automated intraday CoinDCX Futures pipeline combining Gemini AI chart analysis (`v14.2` Risk-First), a deterministic Trigger DSL & State Machine, Telegram alerts, and direct sync with your **AI Trade Journal** (`AI_trade_journal`).

## Quick Start (Windows)
1. Install **Python 3.11+** from [python.org](https://www.python.org/downloads/) (check **"Add Python to PATH"** during setup).
2. Unzip `progress.zip` anywhere (for example `C:\Trading\AITradeHub`).
3. Double-click **`start_hub.bat`**.
   - On first run, it asks you to choose a **Shared Dependencies Folder** (default `C:\Trading\AITradeHub_Env`) and remembers it in `%USERPROFILE%\.aitradehub_env_path.txt`.
   - On every future `.zip` update, it detects those dependencies automatically and **skips `pip install`**, launching in ~1 second.
   - Before starting, it stops any old Hub process on port `8765` so an old zip never clashes with a new zip.
4. Before deleting an old version folder, click **Shutdown** in the top bar (or run **`stop_hub.bat`**).

## Run Automated Tests
From inside the `AITradeHub` folder in `cmd`:
```cmd
python tools\test_step1.py
python tools\test_step2.py
python tools\test_step3.py
python tools\test_step4.py
python tools\test_step5.py
```
