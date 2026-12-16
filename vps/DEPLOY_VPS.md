# VPS Mode (24/7 Headless Deployment)

When you are ready to run **AI Trade Hub** 24/7 on an Ubuntu/Debian VPS:

1. Copy the `AITradeHub/` folder to your VPS (e.g., `/opt/AITradeHub`).
2. Create a new CoinDCX API key bound to your **VPS static IP** and save your `.env` (or configure in the UI).
3. Run with Docker:
   ```bash
   cd /opt/AITradeHub/vps
   docker compose up -d --build
   ```
4. Access the Hub at `http://<YOUR_VPS_IP>:8765` (or via SSH tunnel `ssh -L 8765:127.0.0.1:8765 user@<VPS_IP>` for extra security) and control it anytime from Telegram (`/status`, `/kill`).
