from __future__ import annotations

import asyncio
import math
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.live_poller import fetch_live_candles
from src.market_data import get_uploads_dir

IST = timezone(timedelta(hours=5, minutes=30))


def _ensure_matplotlib():
    try:
        import matplotlib  # noqa: F401
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "matplotlib"])
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    return plt, Rectangle


def _compute_vwap_bands(
    candles: list[dict[str, Any]],
    reset_daily_ist: bool = True,
) -> tuple[list[float], list[float], list[float]]:
    vwap_arr: list[float] = []
    upper_arr: list[float] = []
    lower_arr: list[float] = []

    cum_pv = 0.0
    cum_v = 0.0
    cum_pv2 = 0.0
    last_day = ""

    for c in candles:
        day_str = datetime.fromtimestamp(c["time"] / 1000.0, tz=IST).strftime("%Y-%m-%d")
        if reset_daily_ist and day_str != last_day:
            cum_pv = 0.0
            cum_v = 0.0
            cum_pv2 = 0.0
            last_day = day_str
        tp = (c["high"] + c["low"] + c["close"]) / 3.0
        vol = max(c["volume"], 1e-9)
        cum_pv += tp * vol
        cum_pv2 += (tp * tp) * vol
        cum_v += vol
        mean = cum_pv / cum_v
        var = max((cum_pv2 / cum_v) - (mean * mean), 0.0)
        std = math.sqrt(var)
        vwap_arr.append(mean)
        upper_arr.append(mean + std)
        lower_arr.append(mean - std)

    return vwap_arr, upper_arr, lower_arr


def _compute_rsi_series(closes: list[float], period: int = 14) -> tuple[list[float | None], list[float | None]]:
    n = len(closes)
    rsi: list[float | None] = [None] * n
    rsi_sma: list[float | None] = [None] * n
    if n <= period:
        return rsi, rsi_sma

    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    rsi[period] = 100.0 if avg_l == 0 else (100.0 - (100.0 / (1.0 + avg_g / avg_l)))

    for i in range(period + 1, n):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        rsi[i] = 100.0 if avg_l == 0 else (100.0 - (100.0 / (1.0 + avg_g / avg_l)))

    for i in range(n):
        window = [rsi[j] for j in range(max(0, i - period + 1), i + 1) if rsi[j] is not None]
        if len(window) >= 3:
            rsi_sma[i] = sum(window) / len(window)
    return rsi, rsi_sma


def render_tradingview_chart(
    symbol: str,
    timeframe: str,
    candles: list[dict[str, Any]],
    out_path: Path,
) -> Path:
    """Render a TradingView-style 150-bar chart with Session VWAP bands, Volume, and RSI(14)+SMA."""
    plt, Rectangle = _ensure_matplotlib()

    n = len(candles)
    xs = list(range(n))
    opens = [c["open"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    closes = [c["close"] for c in candles]
    vols = [c["volume"] for c in candles]

    vwap, vwap_up, vwap_dn = _compute_vwap_bands(candles, reset_daily_ist=(timeframe != "1d"))
    rsi, rsi_sma = _compute_rsi_series(closes, 14)

    bg = "#0b0f17"
    grid_col = "#1a2232"
    bull_col = "#089981"
    bear_col = "#f23645"
    txt_col = "#d1d4dc"
    muted_col = "#787b86"

    fig = plt.figure(figsize=(13.33, 7.5), dpi=120, facecolor=bg)
    gs = fig.add_gridspec(2, 1, height_ratios=[3.6, 1.0], hspace=0.04, left=0.02, right=0.92, top=0.95, bottom=0.06)
    ax = fig.add_subplot(gs[0], facecolor=bg)
    ax_rsi = fig.add_subplot(gs[1], facecolor=bg, sharex=ax)

    # Price range + room at bottom for volume bars
    p_min = min(min(lows), min(vwap_dn))
    p_max = max(max(highs), max(vwap_up))
    p_span = max(p_max - p_min, 1e-6)
    ax.set_ylim(p_min - p_span * 0.22, p_max + p_span * 0.08)
    ax.set_xlim(-1.5, n + 2.5)

    # Grid & right axis
    ax.yaxis.tick_right()
    ax.tick_params(axis="y", colors=muted_col, labelsize=9, length=0)
    ax.tick_params(axis="x", which="both", bottom=False, labelbottom=False)
    ax.grid(True, color=grid_col, linewidth=0.6, alpha=0.8)
    for spine in ax.spines.values():
        spine.set_color(grid_col)

    # Volume bars overlaid at bottom 18% of main pane
    max_v = max(vols) if vols else 1.0
    vol_base = p_min - p_span * 0.21
    vol_height = p_span * 0.18
    for i in xs:
        col = bull_col if closes[i] >= opens[i] else bear_col
        vh = (vols[i] / max(max_v, 1e-9)) * vol_height
        ax.add_patch(Rectangle((i - 0.34, vol_base), 0.68, vh, facecolor=col, edgecolor="none", alpha=0.35, zorder=1))

    # Session VWAP + bands
    ax.fill_between(xs, vwap_dn, vwap_up, color="#089981", alpha=0.05, zorder=1)
    ax.plot(xs, vwap_up, color="#16a34a", linewidth=1.0, alpha=0.85, zorder=2)
    ax.plot(xs, vwap, color="#2962ff", linewidth=1.2, alpha=0.95, zorder=2)
    ax.plot(xs, vwap_dn, color="#e91e63", linewidth=1.0, alpha=0.85, zorder=2)

    # Candlesticks
    for i in xs:
        o, h, l, c = opens[i], highs[i], lows[i], closes[i]
        col = bull_col if c >= o else bear_col
        ax.plot([i, i], [l, h], color=col, linewidth=1.0, zorder=3)
        body_lo = min(o, c)
        body_hi = max(o, c)
        body_h = max(body_hi - body_lo, p_span * 0.002)
        ax.add_patch(Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, linewidth=0.5, zorder=4))

    # Live price dashed line + right-axis price tags
    last_c = closes[-1]
    last_o = opens[-1]
    last_col = bull_col if last_c >= last_o else bear_col
    ax.axhline(last_c, color=last_col, linestyle=":", linewidth=0.9, alpha=0.9, zorder=5)

    def _tag_y(axis, val: float, color: str, text_str: str) -> None:
        axis.annotate(
            text_str,
            xy=(1.0, val),
            xycoords=("axes fraction", "data"),
            xytext=(4, 0),
            textcoords="offset points",
            va="center",
            ha="left",
            fontsize=8.5,
            fontweight="bold",
            color="#ffffff",
            bbox=dict(boxstyle="square,pad=0.22", facecolor=color, edgecolor="none"),
            clip_on=False,
        )

    _tag_y(ax, vwap_up[-1], "#16a34a", f"{vwap_up[-1]:,.1f}")
    _tag_y(ax, vwap[-1], "#2962ff", f"{vwap[-1]:,.1f}")
    _tag_y(ax, vwap_dn[-1], "#e91e63", f"{vwap_dn[-1]:,.1f}")
    _tag_y(ax, last_c, last_col, f"{last_c:,.1f}")

    # Top-left TradingView-style header & indicator legend
    last = candles[-1]
    chg = last_c - last_o
    chg_pct = (chg / last_o * 100.0) if last_o else 0.0
    tf_label = timeframe.upper()
    ax.text(
        0.01, 0.97,
        f"{symbol.upper()}.P · {tf_label} · CoinDCX Futures   "
        f"O {last['open']:,.1f}  H {last['high']:,.1f}  L {last['low']:,.1f}  C {last['close']:,.1f} ({chg:+.1f} / {chg_pct:+.2f}%)",
        transform=ax.transAxes, va="top", ha="left", fontsize=9.5, fontweight="bold", color=txt_col,
    )
    ax.text(
        0.01, 0.925,
        f"Vol · {last['volume']:,.1f}   |   VWAP Session  {vwap[-1]:,.1f}  (Upper {vwap_up[-1]:,.1f} / Lower {vwap_dn[-1]:,.1f})",
        transform=ax.transAxes, va="top", ha="left", fontsize=8.5, color="#8b9bb4",
    )

    # Bottom RSI(14) + SMA(14) pane
    ax_rsi.set_ylim(15, 85)
    ax_rsi.yaxis.tick_right()
    ax_rsi.set_yticks([20, 40, 60, 80])
    ax_rsi.tick_params(axis="y", colors=muted_col, labelsize=8.5, length=0)
    ax_rsi.tick_params(axis="x", colors=muted_col, labelsize=8.5)
    ax_rsi.grid(True, color=grid_col, linewidth=0.6, alpha=0.8)
    for spine in ax_rsi.spines.values():
        spine.set_color(grid_col)

    ax_rsi.axhspan(30, 70, color="#7e57c2", alpha=0.10)
    ax_rsi.axhline(70, color="#5d606b", linestyle="--", linewidth=0.7, alpha=0.7)
    ax_rsi.axhline(30, color="#5d606b", linestyle="--", linewidth=0.7, alpha=0.7)

    rsi_x = [i for i in xs if rsi[i] is not None]
    rsi_y = [rsi[i] for i in rsi_x]
    sma_x = [i for i in xs if rsi_sma[i] is not None]
    sma_y = [rsi_sma[i] for i in sma_x]
    if rsi_x:
        ax_rsi.plot(rsi_x, rsi_y, color="#9c6ade", linewidth=1.1, label="RSI 14")
        _tag_y(ax_rsi, rsi_y[-1], "#7e57c2", f"{rsi_y[-1]:.2f}")
    if sma_x:
        ax_rsi.plot(sma_x, sma_y, color="#f5c542", linewidth=1.0, label="RSI SMA 14")
        _tag_y(ax_rsi, sma_y[-1], "#b58900", f"{sma_y[-1]:.2f}")

    r_val = f"{rsi_y[-1]:.2f}" if rsi_y else "-"
    s_val = f"{sma_y[-1]:.2f}" if sma_y else "-"
    ax_rsi.text(
        0.01, 0.92,
        f"RSI 14 close   {r_val}   SMA {s_val}",
        transform=ax_rsi.transAxes, va="top", ha="left", fontsize=8.5, color="#9c6ade", fontweight="bold",
    )

    # IST time axis ticks
    step = max(1, n // 10)
    tick_idx = list(range(0, n, step))
    fmt = "%d %b" if timeframe == "1d" else "%d %b %H:%M" if timeframe == "1h" else "%H:%M"
    tick_lbl = [datetime.fromtimestamp(candles[i]["time"] / 1000.0, tz=IST).strftime(fmt) for i in tick_idx]
    ax_rsi.set_xticks(tick_idx)
    ax_rsi.set_xticklabels(tick_lbl)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=bg, dpi=120)
    plt.close(fig)
    return out_path


async def generate_4tf_charts(symbol: str, limit: int = 150) -> list[Path]:
    """Fetch 150 live CoinDCX Futures candles for 1D, 1H, 15m, 5m and render 4 TradingView-style PNGs."""
    uploads_dir = get_uploads_dir()
    for old in uploads_dir.glob("*"):
        if old.is_file():
            old.unlink()

    tfs = ["1d", "1h", "15m", "5m"]
    candle_lists = await asyncio.gather(*(fetch_live_candles(symbol, tf, limit=limit) for tf in tfs))
    out_paths: list[Path] = []
    for tf, candles in zip(tfs, candle_lists):
        dest = uploads_dir / f"auto_{tf}.png"
        render_tradingview_chart(symbol, tf, candles, dest)
        out_paths.append(dest)
    return out_paths
