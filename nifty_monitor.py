#!/usr/bin/env python3
"""
NIFTY Signal Monitor v1 – PCR + CPR + OI + liquidity + VWAP/IV + VIX + premium risk.

  python nifty_monitor.py
  python nifty_monitor.py --port 8765

Manual Refresh only (no background / timed NSE hits).
Opens http://127.0.0.1:8765
Intraday research helper only — not financial advice. No broker auto-trade.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

APP_VERSION = "1.11"
# Fixed IST offset (no tzdata package required on Windows)
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from external_option_chain_service import (  # noqa: E402
    LIVE_PATH,
    atm_strike,
    check_option_strike,
    fetch_once,
)

_DATA_DIR = Path(os.environ["VERCEL_DATA_DIR"]) if os.environ.get("VERCEL_DATA_DIR") else (
    Path("/tmp/nifty_monitor") if os.environ.get("VERCEL") else ROOT
)
if os.environ.get("VERCEL") or os.environ.get("VERCEL_DATA_DIR"):
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
IV_BASELINE_PATH = _DATA_DIR / "iv_session_baseline.json"

STATE_LOCK = threading.Lock()
STATE: dict[str, Any] = {
    "updated_at": None,
    "error": None,
    "payload": None,
    "cpr": None,
    "vwap_ctx": None,
    "vix": None,
    "session": None,
    "gift_nifty": None,
    "premium": None,
    "signal": None,
}
CFG = {
    "range": 3,
    "step": 50,
    "refresh": 60,
    "max_stale": 300,
    "expiry": None,
    "strike": None,
}


def _yahoo_chart(symbol_enc: str, interval: str, range_: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol_enc}?interval={interval}&range={range_}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    result = (data.get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError(f"Yahoo chart empty for {symbol_enc}")
    return result[0]


def ist_session_status() -> dict[str, Any]:
    """NSE cash F&O hours (IST): open 09:15–15:30; new entries to 14:45."""
    now = datetime.now(IST)
    t = now.time()
    weekday = now.weekday()  # Mon=0 … Sun=6
    is_weekday = weekday < 5
    market_open = is_weekday and dtime(9, 15) <= t <= dtime(15, 30)
    entry_ok = is_weekday and dtime(9, 15) <= t <= dtime(14, 45)
    if not is_weekday:
        phase = "Weekend — market closed"
    elif t < dtime(9, 15):
        phase = "Pre-open — wait for 09:15 IST"
    elif t <= dtime(14, 45):
        phase = "Live — entries allowed"
    elif t <= dtime(15, 30):
        phase = "Live — no new entries (square-off window)"
    else:
        phase = "After hours — chain/bid-ask often stale"
    return {
        "now_ist": now.strftime("%Y-%m-%d %H:%M:%S IST"),
        "weekday": now.strftime("%A"),
        "market_open": market_open,
        "entry_ok": entry_ok,
        "phase": phase,
        "note": "Bid/ask + fresh OI need market_open=true. After hours → WAIT/unknown liquidity is normal.",
    }


def _parse_mc_num(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def fetch_gift_nifty(nifty_spot: float | None = None) -> dict[str, Any]:
    """
    GIFT Nifty (ex-SGX Nifty) indicative quote via Moneycontrol live index page.
    Useful overnight / pre-open cue vs NSE Nifty spot.
    """
    url = "https://www.moneycontrol.com/live-index/gift-nifty?symbol=in%3Bgsx"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://www.moneycontrol.com/",
        },
    )
    with urllib.request.urlopen(req, timeout=18) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    def _field(name: str) -> str | None:
        m = re.search(rf'"{name}"\s*:\s*"([^"]+)"', html, re.I)
        return m.group(1) if m else None

    last = _parse_mc_num(_field("lastprice"))
    if last is None:
        raise RuntimeError("GIFT Nifty quote not found")
    chg = _parse_mc_num(_field("change"))
    chg_pct = _parse_mc_num(_field("percentchange"))
    open_ = _parse_mc_num(_field("open"))
    high = _parse_mc_num(_field("high"))
    low = _parse_mc_num(_field("low"))
    prev = _parse_mc_num(_field("prevclose"))
    updated = _field("lastupdated") or _field("lastupd")
    basis = None
    basis_pct = None
    if nifty_spot is not None and float(nifty_spot) > 0:
        basis = round(last - float(nifty_spot), 2)
        basis_pct = round(basis / float(nifty_spot) * 100.0, 3)
    # GIFT / NSE IX roughly ~21h; soft window for traders (IST)
    now = datetime.now(IST)
    t = now.time()
    # Broad active window excluding the usual mid-day break ~15:40–16:35 IST
    in_break = dtime(15, 40) <= t <= dtime(16, 35)
    session_active = not in_break
    return {
        "ltp": round(last, 2),
        "change": round(chg, 2) if chg is not None else None,
        "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
        "open": round(open_, 2) if open_ is not None else None,
        "high": round(high, 2) if high is not None else None,
        "low": round(low, 2) if low is not None else None,
        "prev_close": round(prev, 2) if prev is not None else None,
        "updated": updated,
        "nifty_spot": round(float(nifty_spot), 2) if nifty_spot is not None else None,
        "basis": basis,
        "basis_pct": basis_pct,
        "session_active": session_active,
        "session_note": "NSE IX ~21h (break ~15:40–16:35 IST)" if session_active else "Likely mid-session break (~15:40–16:35 IST)",
        "source": "Moneycontrol GIFT Nifty (indicative/derived)",
        "note": "Indicative CFD/index feed — may differ from NSE IX futures print.",
    }


def fetch_india_vix() -> dict[str, Any]:
    """India VIX via Yahoo ^INDIAVIX — fear gauge for option buyers."""
    r0 = _yahoo_chart("%5EINDIAVIX", "1d", "10d")
    meta = r0.get("meta") or {}
    ts = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    closes = q.get("close") or []
    rows: list[tuple[int, float]] = []
    for i, t in enumerate(ts):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        rows.append((int(t), float(c)))
    if not rows:
        raise RuntimeError("No India VIX closes")
    last = rows[-1][1]
    prev = rows[-2][1] if len(rows) >= 2 else None
    # Prefer meta regularMarketPrice when present
    live = meta.get("regularMarketPrice")
    if live is not None:
        last = float(live)
    chg = round(last - prev, 2) if prev is not None else None
    chg_pct = round((last - prev) / prev * 100.0, 2) if prev and prev > 0 else None
    # Elevated fear: VIX high absolute or sharp daily rise
    elevated = last >= 18.0 or (chg is not None and chg >= 1.5)
    return {
        "vix": round(last, 2),
        "vix_prev": round(prev, 2) if prev is not None else None,
        "vix_chg": chg,
        "vix_chg_pct": chg_pct,
        "elevated": elevated,
        "source": "Yahoo ^INDIAVIX",
        "note": "High/rising VIX = fear — option premiums expensive; buyers face crush risk if VIX falls.",
    }


def update_iv_baseline(atm_iv: float | None) -> dict[str, Any]:
    """Session IV baseline vs today's samples (simple IV rank for the day)."""
    today = datetime.now(IST).strftime("%Y-%m-%d")
    data: dict[str, Any] = {"date": today, "open_atm_iv": None, "samples": []}
    if IV_BASELINE_PATH.exists():
        try:
            loaded = json.loads(IV_BASELINE_PATH.read_text(encoding="utf-8"))
            if loaded.get("date") == today:
                data = loaded
        except (OSError, json.JSONDecodeError):
            pass
    samples: list[float] = [float(x) for x in (data.get("samples") or []) if x is not None]
    if atm_iv is not None:
        if data.get("open_atm_iv") is None:
            data["open_atm_iv"] = float(atm_iv)
        samples.append(float(atm_iv))
        # Cap history
        samples = samples[-120:]
        data["samples"] = samples
        data["date"] = today
        try:
            IV_BASELINE_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass
    open_iv = data.get("open_atm_iv")
    vs_open = round(float(atm_iv) - float(open_iv), 2) if atm_iv is not None and open_iv is not None else None
    day_min = min(samples) if samples else None
    day_max = max(samples) if samples else None
    # Percentile of current vs today's samples
    pctile = None
    if atm_iv is not None and len(samples) >= 3:
        below = sum(1 for x in samples if x <= float(atm_iv))
        pctile = round(below / len(samples) * 100.0, 1)
    rich_vs_open = vs_open is not None and vs_open >= 1.5
    rich_pctile = pctile is not None and pctile >= 85.0
    return {
        "date": today,
        "open_atm_iv": open_iv,
        "atm_iv": atm_iv,
        "vs_open": vs_open,
        "day_min": round(day_min, 2) if day_min is not None else None,
        "day_max": round(day_max, 2) if day_max is not None else None,
        "sample_count": len(samples),
        "day_percentile": pctile,
        "rich_vs_session": rich_vs_open or rich_pctile,
        "note": "IV rank here = vs today's own prints (not 1-year). High percentile = expensive vs this session.",
    }


def build_premium_risk(payload: dict[str, Any]) -> dict[str, Any]:
    """
    ATM premium snapshot + rough risk (ATM delta ≈ 0.5).
    Not a pricing model — spot±50pt premium estimate for option buyers.
    """
    atm = payload.get("atm_strike") or payload.get("centre_strike")
    rows = payload.get("strikes") or []
    row = next((r for r in rows if atm is not None and abs(float(r.get("strike") or 0) - float(atm)) < 0.1), None)
    if not row:
        return {"error": "ATM strike row missing"}
    ce_ltp = row.get("ce_ltp")
    pe_ltp = row.get("pe_ltp")
    ce_chg = row.get("ce_ltp_chg_snap")
    pe_chg = row.get("pe_ltp_chg_snap")
    # Rough ATM deltas
    ce_delta = 0.50
    pe_delta = -0.50
    spot_move = 50.0
    return {
        "strike": float(atm) if atm is not None else None,
        "ce_ltp": ce_ltp,
        "pe_ltp": pe_ltp,
        "ce_ltp_chg_snap": ce_chg,
        "pe_ltp_chg_snap": pe_chg,
        "approx_ce_delta": ce_delta,
        "approx_pe_delta": pe_delta,
        "est_ce_pnl_spot_up_50": round(ce_delta * spot_move, 1),
        "est_ce_pnl_spot_down_50": round(ce_delta * -spot_move, 1),
        "est_pe_pnl_spot_up_50": round(pe_delta * spot_move, 1),
        "est_pe_pnl_spot_down_50": round(pe_delta * -spot_move, 1),
        "note": "Rough ATM Δ≈0.5. Real option P&L also moves with IV (vega) and time (theta). Prefer BAG fills.",
    }


def fetch_nifty_cpr_ohlc() -> dict[str, Any]:
    """
    Daily NIFTY bars for CPR via Yahoo (^NSEI).
    Today's tradeable CPR uses previous completed H/L/C.
    Today's incomplete bar → developing CPR (preview for tomorrow).
    """
    r0 = _yahoo_chart("%5ENSEI", "1d", "10d")
    ts = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    rows: list[dict[str, Any]] = []
    for i, t in enumerate(ts):
        h, l, c = highs[i] if i < len(highs) else None, lows[i] if i < len(lows) else None, closes[i] if i < len(closes) else None
        if h is None or l is None or c is None:
            continue
        rows.append({"ts": int(t), "high": float(h), "low": float(l), "close": float(c)})
    if len(rows) < 2:
        raise RuntimeError("Need at least 2 daily NIFTY bars for CPR")
    prev = rows[-2]
    today = rows[-1]
    return {
        "prev": {
            "date": datetime.fromtimestamp(prev["ts"]).strftime("%Y-%m-%d"),
            "high": prev["high"],
            "low": prev["low"],
            "close": prev["close"],
        },
        "today": {
            "date": datetime.fromtimestamp(today["ts"]).strftime("%Y-%m-%d"),
            "high": today["high"],
            "low": today["low"],
            "close": today["close"],
            "incomplete": True,
        },
        "source": "Yahoo ^NSEI daily bars",
    }


def fetch_nifty_prev_ohlc() -> dict[str, Any]:
    """Back-compat: previous completed daily bar only."""
    pack = fetch_nifty_cpr_ohlc()
    prev = pack["prev"]
    return {
        "date": prev["date"],
        "high": prev["high"],
        "low": prev["low"],
        "close": prev["close"],
        "source": pack["source"] + " (previous)",
    }


def fetch_nifty_vwap_context(spot: float | None) -> dict[str, Any]:
    """
    Session VWAP + 5m/15m resistance-support from Yahoo ^NSEI 5-minute bars.
    Break = spot holds above prior 5m (or 15m-window) high / below prior low.
    """
    r0 = _yahoo_chart("%5ENSEI", "5m", "1d")
    ts = r0.get("timestamp") or []
    q = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []
    vols = q.get("volume") or []
    bars: list[dict[str, float]] = []
    for i, t in enumerate(ts):
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i] if i < len(closes) else None
        v = vols[i] if i < len(vols) else 0
        if h is None or l is None or c is None:
            continue
        bars.append(
            {
                "ts": float(t),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v or 0),
                "hlc3": (float(h) + float(l) + float(c)) / 3.0,
            }
        )
    if len(bars) < 4:
        raise RuntimeError("Need at least 4 five-minute bars for VWAP / S-R")

    # Session VWAP (volume-weighted); fall back to mean HLC3 if volume missing
    num = sum(b["hlc3"] * b["volume"] for b in bars)
    den = sum(b["volume"] for b in bars)
    if den > 0:
        vwap = num / den
        vwap_method = "volume_weighted"
    else:
        vwap = sum(b["hlc3"] for b in bars) / len(bars)
        vwap_method = "hlc3_mean"

    spot_f = float(spot) if spot is not None else float(bars[-1]["close"])
    # Prior windows exclude the latest (forming) bar
    prior = bars[:-1]
    win5 = prior[-12:] if len(prior) >= 12 else prior  # ~1h of 5m
    win15 = prior[-36:] if len(prior) >= 36 else prior  # ~3h ≈ 15m structure proxy
    res_5m = max(b["high"] for b in win5)
    sup_5m = min(b["low"] for b in win5)
    res_15m = max(b["high"] for b in win15)
    sup_15m = min(b["low"] for b in win15)
    prev_close = float(prior[-1]["close"]) if prior else spot_f

    # Clear break: spot beyond level and previous bar was not already through
    broke_res_5m = spot_f > res_5m and prev_close <= res_5m
    broke_sup_5m = spot_f < sup_5m and prev_close >= sup_5m
    broke_res_15m = spot_f > res_15m and prev_close <= res_15m
    broke_sup_15m = spot_f < sup_15m and prev_close >= sup_15m
    # Hold above/below after a break (still useful for CE/PE bias)
    holds_above_res_5m = spot_f > res_5m
    holds_below_sup_5m = spot_f < sup_5m

    above_vwap = spot_f > vwap
    below_vwap = spot_f < vwap
    spot_vs_vwap = round(spot_f - vwap, 2)

    return {
        "vwap": round(vwap, 2),
        "spot": round(spot_f, 2),
        "spot_vs_vwap": spot_vs_vwap,
        "above_vwap": above_vwap,
        "below_vwap": below_vwap,
        "vwap_method": vwap_method,
        "res_5m": round(res_5m, 2),
        "sup_5m": round(sup_5m, 2),
        "res_15m": round(res_15m, 2),
        "sup_15m": round(sup_15m, 2),
        "broke_res_5m": broke_res_5m,
        "broke_sup_5m": broke_sup_5m,
        "broke_res_15m": broke_res_15m,
        "broke_sup_15m": broke_sup_15m,
        "holds_above_res_5m": holds_above_res_5m,
        "holds_below_sup_5m": holds_below_sup_5m,
        "bar_count": len(bars),
        "source": "Yahoo ^NSEI 5m (1d)",
    }


def calc_cpr(high: float, low: float, close: float, spot: float | None) -> dict[str, Any]:
    pivot = (high + low + close) / 3.0
    bc_raw = (high + low) / 2.0
    tc_raw = (pivot - bc_raw) + pivot
    cpr_top = max(tc_raw, bc_raw)
    cpr_bot = min(tc_raw, bc_raw)
    rng = high - low
    r1 = 2.0 * pivot - low
    s1 = 2.0 * pivot - high
    r2 = pivot + rng
    s2 = pivot - rng
    # Width % = ((TC − BC) / Pivot) × 100
    width_pct = (abs(tc_raw - bc_raw) / pivot * 100.0) if pivot else None
    cpr_type = "Medium"
    cpr_hint = "Wait for breakout"
    if width_pct is not None:
        if width_pct <= 0.05:
            cpr_type = "Ultra Narrow"
            cpr_hint = "Trending"
        elif width_pct <= 0.10:
            cpr_type = "Narrow"
            cpr_hint = "Trending + volatile"
        elif width_pct <= 0.50:
            cpr_type = "Medium"
            cpr_hint = "Wait for breakout"
        else:
            cpr_type = "Wide"
            cpr_hint = "No trade"
    bias = "unknown"
    if spot is not None:
        if spot > cpr_top:
            bias = "Bullish (above CPR)"
        elif spot < cpr_bot:
            bias = "Bearish (below CPR)"
        else:
            bias = "Sideways (inside CPR)"
    return {
        "pivot": round(pivot, 2),
        "tc": round(tc_raw, 2),
        "bc": round(bc_raw, 2),
        "cpr_top": round(cpr_top, 2),
        "cpr_bot": round(cpr_bot, 2),
        "r1": round(r1, 2),
        "s1": round(s1, 2),
        "r2": round(r2, 2),
        "s2": round(s2, 2),
        "pdh": round(high, 2),
        "pdl": round(low, 2),
        "pdc": round(close, 2),
        "width_pct": round(width_pct, 3) if width_pct is not None else None,
        "width_formula": "((TC-BC)/Pivot)*100",
        "type": cpr_type,
        "hint": cpr_hint,
        "bias": bias,
    }


def decide_signal(
    payload: dict[str, Any],
    cpr: dict[str, Any] | None,
    vwap_ctx: dict[str, Any] | None = None,
    vix: dict[str, Any] | None = None,
    session: dict[str, Any] | None = None,
    premium: dict[str, Any] | None = None,
    iv_baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine PCR, OI, CPR, VWAP/S-R, IV/VIX, liquidity, session → call."""
    agg = payload.get("aggregates") or {}
    br = payload.get("bridge") or {}
    spot = payload.get("spot")
    pcr = agg.get("pcr")
    pcr_dir = agg.get("pcr_direction") or "unknown"
    pcr_chg = agg.get("pcr_chg")
    ce_d = agg.get("ce_chg_oi")
    pe_d = agg.get("pe_chg_oi")
    ce_day = agg.get("ce_chg_day_total")
    pe_day = agg.get("pe_chg_day_total")
    # Prefer snapshot deltas; fall back to day change
    ce_chg = ce_d if ce_d is not None else ce_day
    pe_chg = pe_d if pe_d is not None else pe_day
    iv = payload.get("iv") or agg.get("iv") or {}
    if iv_baseline:
        iv = dict(iv)
        iv["baseline"] = iv_baseline
        if iv_baseline.get("rich_vs_session"):
            iv["iv_rich"] = True

    score = 0
    reasons: list[str] = []

    if session:
        reasons.append(f"Session: {session.get('phase')} ({session.get('now_ist')})")

    if not payload.get("usable_for_signals"):
        why = []
        if payload.get("message"):
            why.append(str(payload.get("message")))
        why.append("OI data stale or unusable — refresh later")
        if session and not session.get("market_open"):
            why.append(session.get("note") or "Market closed — wait for live session")
        return {
            "call": "WAIT",
            "score": 0,
            "strength": "Blocked",
            "reasons": why,
            "buyers_sellers": "Unknown",
            "domination": payload.get("domination")
            or (payload.get("aggregates") or {}).get("domination")
            or {},
            "vwap_ctx": vwap_ctx,
            "iv": iv,
            "vix": vix,
            "session": session,
            "premium": premium,
        }

    # Buyers / sellers proxy from Change OI
    buyers_sellers = "Mixed"
    if ce_chg is not None and pe_chg is not None:
        if pe_chg > ce_chg and pe_chg > 0:
            score += 2
            buyers_sellers = "Put writers / PE buildup (supports CE)"
            reasons.append(f"PE Change OI {pe_chg:+d} > CE {ce_chg:+d}")
        elif ce_chg > pe_chg and ce_chg > 0:
            score -= 2
            buyers_sellers = "Call writers / CE buildup (supports PE)"
            reasons.append(f"CE Change OI {ce_chg:+d} > PE {pe_chg:+d}")
        elif pe_chg < 0 and ce_chg >= 0:
            score -= 1
            buyers_sellers = "PE unwinding"
            reasons.append("PE OI falling")
        elif ce_chg < 0 and pe_chg >= 0:
            score += 1
            buyers_sellers = "CE unwinding"
            reasons.append("CE OI falling")
        else:
            reasons.append("Change OI mixed / flat")

    # PCR
    if pcr is not None:
        if pcr >= 1.1:
            score += 2
            reasons.append(f"PCR {pcr:.2f} high (PE heavy)")
        elif pcr <= 0.85:
            score -= 2
            reasons.append(f"PCR {pcr:.2f} low (CE heavy)")
        else:
            reasons.append(f"PCR {pcr:.2f} neutral")
    if pcr_dir == "rising":
        score += 1
        reasons.append("PCR rising")
    elif pcr_dir == "falling":
        score -= 1
        reasons.append("PCR falling")

    # CPR structure + price
    if cpr and spot is not None:
        top, bot, piv = cpr["cpr_top"], cpr["cpr_bot"], cpr["pivot"]
        if spot > top:
            score += 2
            reasons.append(f"Spot above CPR Top {top}")
        elif spot < bot:
            score -= 2
            reasons.append(f"Spot below CPR Bot {bot}")
        else:
            reasons.append(f"Spot inside CPR ({bot}–{top}) — balance")
            # Inside CPR: dampen strong calls
            if abs(score) >= 3:
                score = 1 if score > 0 else -1
                reasons.append("Inside CPR — conviction reduced")
        ctype = cpr.get("type") or ""
        w = cpr.get("width_pct")
        wbit = f" ({w}%)" if w is not None else ""
        if ctype == "Ultra Narrow":
            reasons.append(f"Ultra Narrow CPR{wbit} — trending")
        elif ctype == "Narrow":
            reasons.append(f"Narrow CPR{wbit} — trending + volatile")
        elif ctype == "Medium":
            reasons.append(f"Medium CPR{wbit} — wait for breakout")
            if abs(score) >= 3:
                score = 2 if score > 0 else -2
                reasons.append("Medium CPR — wait for clear breakout; conviction capped")
        elif ctype == "Wide":
            reasons.append(f"Wide CPR{wbit} — no trade")
            score = 0

    # Spot vs previous live file
    prev = None
    try:
        if LIVE_PATH.exists():
            # previous already rotated into prev file by fetch_once; use bridge spot vs option_chain_prev
            from external_option_chain_service import PREV_PATH, load_json

            prev = load_json(PREV_PATH)
    except Exception:
        prev = None
    if prev and prev.get("spot") and spot:
        spot_chg = float(spot) - float(prev["spot"])
        if spot_chg > 25:
            score += 1
            reasons.append(f"Spot up {spot_chg:.1f} vs last poll")
        elif spot_chg < -25:
            score -= 1
            reasons.append(f"Spot down {spot_chg:.1f} vs last poll")

    # Spot vs VWAP + 5m/15m resistance-support breaks
    if vwap_ctx and "vwap" in vwap_ctx:
        vwap = vwap_ctx["vwap"]
        vs = vwap_ctx.get("spot_vs_vwap")
        if vwap_ctx.get("above_vwap"):
            score += 1
            reasons.append(f"Spot above VWAP {vwap} (Δ {vs})")
        elif vwap_ctx.get("below_vwap"):
            score -= 1
            reasons.append(f"Spot below VWAP {vwap} (Δ {vs})")
        if vwap_ctx.get("broke_res_5m") or vwap_ctx.get("broke_res_15m"):
            score += 2
            which = "5m" if vwap_ctx.get("broke_res_5m") else "15m"
            lvl = vwap_ctx.get("res_5m") if which == "5m" else vwap_ctx.get("res_15m")
            reasons.append(f"Broke {which} resistance {lvl}")
        elif vwap_ctx.get("holds_above_res_5m"):
            score += 1
            reasons.append(f"Holds above 5m resistance {vwap_ctx.get('res_5m')}")
        if vwap_ctx.get("broke_sup_5m") or vwap_ctx.get("broke_sup_15m"):
            score -= 2
            which = "5m" if vwap_ctx.get("broke_sup_5m") else "15m"
            lvl = vwap_ctx.get("sup_5m") if which == "5m" else vwap_ctx.get("sup_15m")
            reasons.append(f"Broke {which} support {lvl}")
        elif vwap_ctx.get("holds_below_sup_5m"):
            score -= 1
            reasons.append(f"Holds below 5m support {vwap_ctx.get('sup_5m')}")
        # Dampen CE if below VWAP / PE if above VWAP
        if score >= 2 and vwap_ctx.get("below_vwap"):
            score = 1
            reasons.append("Below VWAP — CE conviction reduced")
        if score <= -2 and vwap_ctx.get("above_vwap"):
            score = -1
            reasons.append("Above VWAP — PE conviction reduced")

    # IV / session IV rank + India VIX — caution for option buyers (not direction)
    iv_warning = None
    if iv.get("atm_iv") is not None:
        base_bit = ""
        bl = iv.get("baseline") or iv_baseline or {}
        if bl.get("vs_open") is not None:
            base_bit = f" vs open {bl.get('vs_open'):+} (pctl {bl.get('day_percentile')})"
        reasons.append(
            f"ATM IV {iv.get('atm_iv')}% (CE {iv.get('ce_iv')} / PE {iv.get('pe_iv')})"
            + (f" Δsnap {iv.get('atm_iv_chg'):+}" if iv.get("atm_iv_chg") is not None else "")
            + base_bit
        )
    if iv.get("iv_rich") or (iv_baseline or {}).get("rich_vs_session"):
        iv_warning = "IV rich vs session — costly premium / crush risk for buyers"
        reasons.append(iv_warning)
        iv["iv_rich"] = True

    if vix and vix.get("vix") is not None:
        reasons.append(
            f"India VIX {vix.get('vix')}"
            + (f" (Δ {vix.get('vix_chg'):+})" if vix.get("vix_chg") is not None else "")
        )
        if vix.get("elevated"):
            reasons.append("VIX elevated — premiums expensive; prefer WAIT / smaller size")
            if not iv_warning:
                iv_warning = "VIX elevated — option buyer caution"
            iv["iv_rich"] = True

    if premium and premium.get("ce_ltp") is not None:
        reasons.append(
            f"ATM premium CE {premium.get('ce_ltp')} / PE {premium.get('pe_ltp')} "
            f"(≈Δ0.5 → CE ~{premium.get('est_ce_pnl_spot_up_50')} if spot +50)"
        )

    # Near-touch bid/ask domination (far/parked L1 excluded upstream) — before call cut
    dom = (
        payload.get("domination")
        or (payload.get("aggregates") or {}).get("domination")
        or (payload.get("liquidity") or {}).get("domination")
        or {}
    )
    bias = dom.get("bias") or "neutral"
    bias_score = int(dom.get("bias_score") or 0)
    if bias_score >= 2:
        score += 1
        reasons.append(f"Book domination: {dom.get('bias_label')}")
    elif bias_score <= -2:
        score -= 1
        reasons.append(f"Book domination: {dom.get('bias_label')}")
    elif dom.get("bias_label"):
        reasons.append(f"Book domination: {dom.get('bias_label')}")
    ce_dom_band = dom.get("ce") or {}
    pe_dom_band = dom.get("pe") or {}
    if ce_dom_band.get("label") and ce_dom_band.get("side") not in (None, "none"):
        reasons.append(
            f"CE near-touch L1: {ce_dom_band.get('label')} "
            f"({ce_dom_band.get('bid_qty')}/{ce_dom_band.get('ask_qty')}, "
            f"used {ce_dom_band.get('strikes_used')} skip far {ce_dom_band.get('strikes_skipped_far')})"
        )
    if pe_dom_band.get("label") and pe_dom_band.get("side") not in (None, "none"):
        reasons.append(
            f"PE near-touch L1: {pe_dom_band.get('label')} "
            f"({pe_dom_band.get('bid_qty')}/{pe_dom_band.get('ask_qty')}, "
            f"used {pe_dom_band.get('strikes_used')} skip far {pe_dom_band.get('strikes_skipped_far')})"
        )
    if buyers_sellers.startswith("Put writers") and bias in ("bearish", "mild_bearish"):
        reasons.append("OI flow bullish but near-touch book leans bearish — caution")
    elif buyers_sellers.startswith("Call writers") and bias in ("bullish", "mild_bullish"):
        reasons.append("OI flow bearish but near-touch book leans bullish — caution")

    if score >= 3:
        call, strength = "BUY CE", "Strong"
    elif score >= 2:
        call, strength = "BUY CE", "Moderate"
    elif score <= -3:
        call, strength = "BUY PE", "Strong"
    elif score <= -2:
        call, strength = "BUY PE", "Moderate"
    else:
        call, strength = "WAIT", "Weak / mixed"

    # IV rich: cut Moderate buys to WAIT; Strong → Moderate
    if iv.get("iv_rich") and call in ("BUY CE", "BUY PE"):
        if strength.startswith("Moderate") or strength.startswith("Weak"):
            reasons.append(f"{call} blocked by rich IV — wait for cooler premium")
            call, strength = "WAIT", "IV rich"
            score = 0
        elif strength == "Strong":
            strength = "Moderate (IV rich)"
            reasons.append("Strong setup but IV elevated — size down / prefer BAG")

    # Wide CPR (>0.5% of pivot) — hard no trade
    if cpr and cpr.get("type") == "Wide" and call in ("BUY CE", "BUY PE"):
        reasons.append("Wide CPR — no trade (width > 0.5% of pivot)")
        call, strength = "WAIT", "CPR wide"
        score = 0

    # Bid vs offer + spread: wide/thin books (esp. ITM) → costly entry/exit
    liq = payload.get("liquidity") or (payload.get("aggregates") or {}).get("liquidity") or {}
    atm_ce = liq.get("atm_ce") or {}
    atm_pe = liq.get("atm_pe") or {}
    itm_ce_list = [q for q in (liq.get("itm_ce") or []) if q]
    itm_pe_list = [q for q in (liq.get("itm_pe") or []) if q]
    if not itm_ce_list:
        itm_ce_list = [q for q in (liq.get("nearest_itm_ce"), liq.get("second_itm_ce")) if q]
    if not itm_pe_list:
        itm_pe_list = [q for q in (liq.get("nearest_itm_pe"), liq.get("second_itm_pe")) if q]
    itm_ce = itm_ce_list[0] if itm_ce_list else {}
    itm_pe = itm_pe_list[0] if itm_pe_list else {}
    liquidity_warning = None

    def _liq_note(label: str, q: dict[str, Any]) -> str | None:
        if not q:
            return None
        spr = q.get("spread")
        pct = q.get("spread_pct")
        bq, aq = q.get("bid_qty"), q.get("ask_qty")
        grade = q.get("liquidity") or "unknown"
        imb = q.get("depth_imbalance")
        side_hint = ""
        if imb is not None:
            if imb > 0.25:
                side_hint = "; bid qty > offer (more resting buys)"
            elif imb < -0.25:
                side_hint = "; offer qty > bid (more resting sells)"
        base = (
            f"{label} K{q.get('strike')}: bid {q.get('bid')}×{bq} vs ask {q.get('ask')}×{aq} "
            f"spread {spr} ({pct}% ) [{grade}]{side_hint}"
        )
        return base

    for label, q in (("ATM CE", atm_ce), ("ATM PE", atm_pe)):
        note = _liq_note(label, q)
        if note:
            reasons.append(note)
    for i, q in enumerate(itm_ce_list, 1):
        note = _liq_note(f"ITM CE #{i}", q)
        if note and q.get("liquidity") in ("thin", "poor", "unknown"):
            reasons.append(note)
    for i, q in enumerate(itm_pe_list, 1):
        note = _liq_note(f"ITM PE #{i}", q)
        if note and q.get("liquidity") in ("thin", "poor", "unknown"):
            reasons.append(note)

    target = atm_ce if call == "BUY CE" else atm_pe if call == "BUY PE" else None
    itm_targets = itm_ce_list if call == "BUY CE" else itm_pe_list if call == "BUY PE" else []
    if call in ("BUY CE", "BUY PE") and target:
        grade = target.get("liquidity")
        if grade == "poor":
            liquidity_warning = (
                f"{call} blocked: ATM spread {target.get('spread')} "
                f"({target.get('spread_pct')}%) / thin depth — costly entry-exit"
            )
            reasons.append(liquidity_warning)
            call, strength = "WAIT", "Liquidity poor"
            score = 0
        elif grade == "thin":
            liquidity_warning = (
                f"{call} caution: ATM bid–ask thin — spread {target.get('spread')} "
                f"({target.get('spread_pct')}%), L1 {target.get('bid_qty')}/{target.get('ask_qty')}"
            )
            reasons.append(liquidity_warning)
            if strength == "Strong":
                strength = "Moderate (thin book)"
            else:
                strength = "Weak (thin book)"
        poor_itms = [q for q in itm_targets if q.get("liquidity") == "poor"]
        if poor_itms and call != "WAIT":
            strikes = ", ".join(str(int(q["strike"])) for q in poor_itms if q.get("strike") is not None)
            reasons.append(f"ITM strike(s) {strikes} poor liquidity — avoid chasing ITM")

    return {
        "call": call,
        "score": score,
        "strength": strength,
        "reasons": reasons,
        "buyers_sellers": buyers_sellers,
        "pcr": pcr,
        "pcr_chg": pcr_chg,
        "pcr_direction": pcr_dir,
        "ce_chg": ce_chg,
        "pe_chg": pe_chg,
        "liquidity": liq,
        "liquidity_warning": liquidity_warning,
        "domination": dom,
        "vwap_ctx": vwap_ctx,
        "iv": iv,
        "iv_warning": iv_warning,
        "vix": vix,
        "session": session,
        "premium": premium,
    }


def build_snapshot(
    cfg: dict[str, Any] | None = None,
    prev_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    One-shot snapshot for local server or Vercel serverless.
    Always fetches fresh data (no background poll on Vercel).
    prev_payload: optional prior chain (browser cache) so CE/PE Δsnap can populate.
    """
    c = dict(CFG)
    if cfg:
        c.update(cfg)
    err = None
    payload = None
    cpr = None
    vwap_ctx = None
    vix = None
    session = None
    gift_nifty = None
    premium = None
    iv_baseline = None
    signal = None
    # Prefer explicit prev, then last in-memory STATE (local process)
    prev = prev_payload
    if not (isinstance(prev, dict) and prev.get("strikes")):
        with STATE_LOCK:
            mem = STATE.get("payload")
        if isinstance(mem, dict) and mem.get("strikes"):
            prev = mem
    try:
        session = ist_session_status()
        payload = fetch_once(
            c.get("expiry"),
            int(c.get("range") or 3),
            int(c.get("step") or 50),
            int(c.get("max_stale") or 300),
            c.get("strike"),
            prev_override=prev if isinstance(prev, dict) else None,
        )
        if payload and payload.get("status") == "error":
            err = payload.get("message") or "NSE option chain fetch failed"
        spot = payload.get("spot") if payload else None
        # Yahoo first when NSE spot missing (common on Vercel 403)
        try:
            vwap_ctx = fetch_nifty_vwap_context(float(spot) if spot else None)
        except Exception as vwap_exc:  # noqa: BLE001
            vwap_ctx = {"error": str(vwap_exc)}
        if spot is None and isinstance(vwap_ctx, dict) and vwap_ctx.get("spot") is not None:
            spot = vwap_ctx.get("spot")
        try:
            ohlc_pack = fetch_nifty_cpr_ohlc()
            prev_bar = ohlc_pack["prev"]
            today_bar = ohlc_pack["today"]
            spot_f = float(spot) if spot else None
            # Classic: CPR levels for *today's* session come from previous day H/L/C
            cpr = calc_cpr(prev_bar["high"], prev_bar["low"], prev_bar["close"], spot_f)
            cpr["prev_date"] = prev_bar["date"]
            cpr["for_session"] = "today"
            cpr["built_from"] = f"Prev day {prev_bar['date']} H/L/C"
            cpr["source"] = ohlc_pack["source"]
            # Developing CPR from today's bar so far → tomorrow's levels after close
            developing = calc_cpr(
                today_bar["high"], today_bar["low"], today_bar["close"], spot_f
            )
            developing["date"] = today_bar["date"]
            developing["incomplete"] = True
            developing["note"] = (
                "From today's H/L/last so far — preview of tomorrow's CPR (changes until close)"
            )
            cpr["developing"] = developing
        except Exception as cpr_exc:  # noqa: BLE001
            cpr = {"error": str(cpr_exc)}
        try:
            gift_nifty = fetch_gift_nifty(float(spot) if spot else None)
        except Exception as gift_exc:  # noqa: BLE001
            gift_nifty = {"error": str(gift_exc)}
        try:
            vix = fetch_india_vix()
        except Exception as vix_exc:  # noqa: BLE001
            vix = {"error": str(vix_exc)}
        try:
            premium = build_premium_risk(payload) if payload else None
        except Exception as prem_exc:  # noqa: BLE001
            premium = {"error": str(prem_exc)}
        atm_iv = (payload.get("iv") or {}).get("atm_iv") if payload else None
        try:
            iv_baseline = update_iv_baseline(float(atm_iv) if atm_iv is not None else None)
        except Exception:
            iv_baseline = None
        signal = decide_signal(
            payload or {"usable_for_signals": False, "message": err or "No payload"},
            cpr if cpr and "cpr_top" in cpr else None,
            vwap_ctx if vwap_ctx and "vwap" in vwap_ctx else None,
            vix if vix and vix.get("vix") is not None else None,
            session,
            premium if premium and "ce_ltp" in premium else None,
            iv_baseline,
        )
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
        if session is None:
            try:
                session = ist_session_status()
            except Exception:
                session = None
    return {
        "updated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "error": err,
        "payload": payload,
        "cpr": cpr,
        "vwap_ctx": vwap_ctx,
        "vix": vix,
        "session": session,
        "gift_nifty": gift_nifty,
        "premium": premium,
        "signal": signal,
        "app_version": APP_VERSION,
        "runtime": "vercel" if os.environ.get("VERCEL") else "local",
    }


def refresh_once() -> None:
    snap = build_snapshot()
    with STATE_LOCK:
        STATE.update(snap)


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>MyDesk</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml"/>
<link rel="apple-touch-icon" href="/favicon.svg"/>
<style>
  :root {
    --bg: #0f1419;
    --panel: #1a222c;
    --line: #2c3845;
    --text: #e8eef4;
    --muted: #8b9aab;
    --green: #1faa6e;
    --red: #e04a4a;
    --amber: #d4a017;
    --ce: #1faa6e;
    --pe: #e04a4a;
    --wait: #c9a227;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: "Segoe UI", system-ui, sans-serif;
    background: radial-gradient(1200px 600px at 10% -10%, #1a2836 0%, var(--bg) 55%);
    color: var(--text); min-height: 100vh;
  }
  header {
    display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
    padding: 18px 24px; border-bottom: 1px solid var(--line);
  }
  header h1 { margin: 0; font-size: 1.25rem; font-weight: 650; letter-spacing: 0.02em; }
  header .meta { color: var(--muted); font-size: 0.85rem; }
  .btn {
    background: #243040; color: var(--text); border: 1px solid var(--line);
    padding: 8px 14px; border-radius: 6px; cursor: pointer; font-weight: 600;
  }
  .btn:hover { background: #2d3d50; }
  .btn:disabled { opacity: 0.55; cursor: wait; }
  html, body { width: 100%; }
  main { padding: 12px 16px 28px; width: 100%; max-width: none; box-sizing: border-box; }
  .card {
    background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 16px 18px;
    width: 100%; max-width: none; box-sizing: border-box;
  }
  .card h2 { margin: 0 0 12px; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); font-weight: 600; }
  .pos { color: var(--green); font-weight: 650; }
  .neg { color: var(--red); font-weight: 650; }
  .neu { color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-size: 0.9rem; }
  th, td { padding: 8px 10px; border-bottom: 1px solid var(--line); text-align: right; }
  th { color: var(--muted); font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.04em; }
  td:first-child, th:first-child { text-align: left; }
  tr.centre { background: rgba(212, 160, 23, 0.12); }
  .err { background: #3a1c1c; border-color: #7a3030; color: #ffb4b4; padding: 12px 14px; border-radius: 8px; }
  .strike-form {
    display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin-bottom: 12px; width: 100%;
  }
  .strike-form label {
    display: flex; flex-direction: column; gap: 4px; flex: 1 1 auto; min-width: 240px;
    font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); font-weight: 650;
  }
  .strike-form input {
    background: #243040; color: var(--text); border: 1px solid var(--line);
    border-radius: 6px; padding: 8px 10px; font-size: 0.95rem;
    width: 100%; min-width: 0;
  }
  .dom-bid { color: var(--green); font-weight: 650; }
  .dom-ask { color: var(--red); font-weight: 650; }
  .dom-bal { color: var(--amber); font-weight: 650; }
  .sc-favour {
    margin: 0 0 12px; padding: 10px 12px; border-radius: 8px;
    border: 1px solid var(--line); background: #141c26;
    font-size: 0.95rem; font-weight: 600; line-height: 1.45;
  }
  .sc-favour .lean { font-size: 1.1rem; font-weight: 750; margin-bottom: 4px; }
  .sc-favour .plain { color: var(--text); font-weight: 550; margin-bottom: 6px; }
  .sc-favour.ce .lean { color: var(--ce); }
  .sc-favour.pe .lean { color: var(--pe); }
  .sc-favour.mixed .lean { color: var(--wait); }
  .sc-favour.avoid .lean { color: var(--red); }
  .sc-setup-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 8px 14px; margin: 8px 0 4px; font-size: 0.82rem; font-weight: 500;
  }
  .sc-setup-grid .k { color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; font-size: 0.7rem; }
  .sc-setup-grid .v { color: var(--text); font-weight: 650; }
  .sc-checks { margin: 8px 0 0; padding: 0; list-style: none; font-size: 0.82rem; font-weight: 500; }
  .sc-checks li { margin: 3px 0; color: var(--muted); }
  .sc-checks li.ok { color: var(--green); }
  .sc-checks li.bad { color: var(--red); }
  .sc-tips { margin: 8px 0 0; color: var(--muted); font-size: 0.8rem; font-weight: 500; }
  .sc-section-title {
    margin: 16px 0 8px; font-size: 0.72rem; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted); font-weight: 650;
  }
  .kv {
    display: grid; grid-template-columns: 1fr auto; gap: 8px 12px;
    font-size: 0.9rem;
  }
  .kv span:first-child { color: var(--muted); }
  .sc-panels {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 14px; margin: 12px 0 4px;
  }
  .sc-panel {
    border: 1px solid var(--line); border-radius: 8px; padding: 12px 14px; background: #141c26;
  }
  .sc-panel h3 {
    margin: 0 0 10px; font-size: 0.72rem; text-transform: uppercase;
    letter-spacing: 0.06em; color: var(--muted); font-weight: 650;
  }
  .sc-panel .note { margin: 10px 0 0; color: var(--muted); font-size: 0.78rem; font-weight: 500; }
  .bias-ce { color: var(--ce); font-weight: 700; }
  .bias-pe { color: var(--pe); font-weight: 700; }
  .bias-mix { color: var(--wait); font-weight: 700; }
  .call-box {
    display: none; margin: 0 0 14px; padding: 14px 16px; border-radius: 10px;
    border: 1px solid var(--line); background: #141c26;
  }
  .call-box.show { display: block; }
  .call-box .call {
    font-size: 2rem; font-weight: 750; line-height: 1.1; margin: 0 0 6px;
  }
  .call-box .call.ce { color: var(--ce); }
  .call-box .call.pe { color: var(--pe); }
  .call-box .call.wait { color: var(--wait); }
  .call-box .sub { color: var(--text); font-weight: 550; margin: 0 0 10px; font-size: 0.92rem; }
  .call-box .kv { margin-top: 4px; }
  .call-reasons {
    margin: 10px 0 0; padding-left: 18px; color: #c5d0db; font-size: 0.84rem; font-weight: 500;
  }
  .call-reasons li { margin: 3px 0; }
  .trend-bull { color: var(--ce); font-weight: 700; }
  .trend-bear { color: var(--pe); font-weight: 700; }
  .trend-side { color: var(--wait); font-weight: 700; }
</style>
</head>
<body>
<header>
  <div>
    <h1>MyDesk <span style="color:var(--muted);font-weight:600">strike check</span></h1>
    <div class="meta" id="meta">Index or stock — one query for OI, book, breakout &amp; buyer setup</div>
  </div>
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <span class="meta" id="userLabel"></span>
    <button class="btn" id="logoutBtn" type="button">Log out</button>
  </div>
</header>
<main>
  <div id="error" class="err" style="display:none"></div>
  <section class="card">
    <h2>Option strike check</h2>
    <p style="margin:0 0 10px;color:var(--muted);font-size:0.82rem">
      Same flow for Nifty, Bank Nifty, Sensex, and any stock —
      e.g. <em>nifty 25900</em>, <em>banknifty dec 52000</em>, <em>hdfc dec 870</em>, <em>swiggy dec 240 ce</em>.
      Scores price action, breakout points, OI flow, and bid/ask domination. OI band ±5 around the strike.
    </p>
    <div class="strike-form">
      <label>Query
        <input id="scQuery" type="text" placeholder="nifty 25900  or  swiggy dec 240" list="scQueryList" autocomplete="off" spellcheck="false"/>
      </label>
      <datalist id="scQueryList"></datalist>
      <button class="btn" id="scCheckBtn" type="button">Check</button>
    </div>
    <p id="scMeta" style="margin:0 0 8px;color:var(--muted);font-size:0.82rem"></p>
    <div id="scCallBox" class="call-box">
      <div class="call wait" id="scCall">WAIT</div>
      <p class="sub" id="scCallHeadline">Run Check for a call on this strike</p>
      <div class="kv">
        <span>Trend</span><span id="scCallTrend">—</span>
        <span>Strength</span><span id="scCallStrength">—</span>
        <span>Score</span><span id="scCallScore">—</span>
        <span>Price action</span><span id="scCallPA">—</span>
        <span>Spot → strike</span><span id="scCallSpotStrike">—</span>
        <span>Day change</span><span id="scCallDayChg">—</span>
        <span>Day H / L</span><span id="scCallHL">—</span>
        <span>Near extreme</span><span id="scCallNear">—</span>
      </div>
      <ul class="call-reasons" id="scCallReasons"></ul>
    </div>
    <p id="scFavour" class="sc-favour mixed" style="display:none"></p>
    <div id="scError" class="err" style="display:none;margin-bottom:10px"></div>

    <div class="sc-section-title">OI band (±5) — with bid/ask domination</div>
    <p id="scOiNote" style="margin:0 0 8px;color:var(--muted);font-size:0.82rem"></p>
    <div style="overflow-x:auto;margin-bottom:12px;width:100%">
      <table>
        <thead>
          <tr>
            <th>Strike</th>
            <th>CE OI</th>
            <th>CE Δday</th>
            <th>CE Δsnap</th>
            <th>CE Dom</th>
            <th>PE OI</th>
            <th>PE Δday</th>
            <th>PE Δsnap</th>
            <th>PE Dom</th>
            <th>PCR</th>
          </tr>
        </thead>
        <tbody id="scOiRows">
          <tr><td colspan="10" style="text-align:left;color:var(--muted)">OI band appears after Check</td></tr>
        </tbody>
      </table>
    </div>

    <div class="sc-section-title">Leg quotes — L1 &amp; flow</div>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Side</th>
            <th>LTP</th>
            <th>Δ</th>
            <th>Bid×qty</th>
            <th>Ask×qty</th>
            <th>Dom</th>
            <th>Vol</th>
            <th>IV</th>
            <th>Mny</th>
            <th>Flow</th>
          </tr>
        </thead>
        <tbody id="scRows">
          <tr><td colspan="10" style="text-align:left;color:var(--muted)">Type a query, then Check</td></tr>
        </tbody>
      </table>
    </div>

    <div class="sc-panels" id="scExtraPanels" style="display:none">
      <div class="sc-panel">
        <h3>Bid / ask domination</h3>
        <div class="kv" id="scDomKv">
          <span>Bias</span><span id="scDomBias">—</span>
          <span>CE L1</span><span id="scDomCe">—</span>
          <span>PE L1</span><span id="scDomPe">—</span>
          <span>Order tip</span><span id="scDomOrder">—</span>
        </div>
        <p class="note" id="scDomNote"></p>
      </div>
      <div class="sc-panel">
        <h3>Premium risk</h3>
        <div class="kv" id="scPremKv">
          <span>Move</span><span id="scPremMove">—</span>
          <span>CE LTP / Δ</span><span id="scPremCe">—</span>
          <span>PE LTP / Δ</span><span id="scPremPe">—</span>
          <span>If spot up</span><span id="scPremUp">—</span>
          <span>If spot down</span><span id="scPremDn">—</span>
        </div>
        <p class="note" id="scPremNote"></p>
      </div>
    </div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
function chgClass(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return 'neu';
  const n = Number(v);
  if (n > 0) return 'pos';
  if (n < 0) return 'neg';
  return 'neu';
}
function fmtChg(v) {
  if (v === null || v === undefined) return 'n/a';
  const n = Number(v);
  if (Number.isNaN(n)) return 'n/a';
  return (n > 0 ? '+' : '') + n.toLocaleString('en-IN');
}
function fmtNum(v) {
  if (v === null || v === undefined) return '—';
  return Number(v).toLocaleString('en-IN');
}
function scIstDayKey() {
  try {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
    }).format(new Date());
  } catch (e) {
    return new Date().toISOString().slice(0, 10);
  }
}
async function ensureAuth() {
  const r = await fetch('/api/me', { credentials: 'same-origin' });
  if (r.status === 401) { location.href = '/login.html'; return null; }
  const d = await r.json();
  if (!d.ok) { location.href = '/login.html'; return null; }
  $('userLabel').textContent = d.auth_enabled === false ? '' : (d.username || '');
  if (d.auth_enabled === false) $('logoutBtn').style.display = 'none';
  if (d.app_version) {
    $('meta').textContent =
      `v${d.app_version} · Index or stock — one query for OI, book, breakout & buyer setup`;
  }
  return d;
}
$('logoutBtn').onclick = async () => {
  await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' });
  location.href = '/login.html';
};

const SC_HISTORY_KEY = 'mydesk_strike_query_day_v1';
function loadStrikeQueryHistory() {
  try {
    const raw = localStorage.getItem(SC_HISTORY_KEY);
    if (!raw) return [];
    const obj = JSON.parse(raw);
    if (!obj || obj.day !== scIstDayKey() || !Array.isArray(obj.items)) return [];
    return obj.items;
  } catch (e) { return []; }
}
function saveStrikeQueryHistory(items) {
  try {
    localStorage.setItem(SC_HISTORY_KEY, JSON.stringify({
      day: scIstDayKey(),
      items: (items || []).slice(0, 40),
    }));
  } catch (e) { /* ignore */ }
}
function rememberStrikeQuery(q) {
  q = (q || '').trim();
  if (!q) return;
  const key = q.toLowerCase();
  const prev = loadStrikeQueryHistory().filter((x) => x.toLowerCase() !== key);
  prev.unshift(q);
  saveStrikeQueryHistory(prev);
  renderStrikeQueryDatalist();
}
function renderStrikeQueryDatalist() {
  const list = $('scQueryList');
  if (!list) return;
  list.innerHTML = loadStrikeQueryHistory()
    .map((q) => `<option value="${String(q).replace(/"/g, '&quot;')}"></option>`).join('');
}

function scDomClass(side) {
  if (side === 'bid') return 'dom-bid';
  if (side === 'ask') return 'dom-ask';
  if (side === 'balanced') return 'dom-bal';
  return 'neu';
}
function scFmtChg(v) {
  if (v == null || v === '') return '—';
  const n = Number(v);
  if (Number.isNaN(n)) return '—';
  const s = (n > 0 ? '+' : '') + n;
  return `<span class="${n > 0 ? 'pos' : n < 0 ? 'neg' : 'neu'}">${s}</span>`;
}
function scLegRow(leg) {
  if (!leg) return '';
  const d = leg.domination || {};
  const flow = leg.flow_label || (leg.flow && leg.flow.label) || '—';
  return `<tr>
    <td><strong>${leg.side}</strong></td>
    <td>${leg.ltp != null ? Number(leg.ltp).toFixed(2) : '—'}</td>
    <td>${scFmtChg(leg.ltp_chg)}</td>
    <td>${leg.bid != null ? Number(leg.bid).toFixed(2) : '—'}×${fmtNum(leg.bid_qty)}</td>
    <td>${leg.ask != null ? Number(leg.ask).toFixed(2) : '—'}×${fmtNum(leg.ask_qty)}</td>
    <td class="${scDomClass(d.side)}">${d.label || leg.domination_label || '—'}${d.ratio != null ? ` (${d.ratio}×)` : ''}</td>
    <td>${fmtNum(leg.volume)}</td>
    <td>${leg.iv != null ? leg.iv : '—'}</td>
    <td>${leg.moneyness || '—'}</td>
    <td>${flow}</td>
  </tr>`;
}

const SC_OI_SNAP_KEY = 'mydesk_strike_oi_snap_v1';
const SC_BAND_SNAP_KEY = 'mydesk_band_snap_v1';
function scOiSnapKey(d) {
  return `${d.symbol || ''}|${d.expiry || ''}|${d.strike}`;
}
function loadScOiSnap(key) {
  try {
    const raw = localStorage.getItem(SC_OI_SNAP_KEY);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    if (!obj || obj.day !== scIstDayKey() || !obj.map) return null;
    return obj.map[key] || null;
  } catch (e) { return null; }
}
function saveScOiSnap(key, ceOi, peOi, meta) {
  try {
    const day = scIstDayKey();
    let obj = { day, map: {} };
    try {
      const raw = localStorage.getItem(SC_OI_SNAP_KEY);
      if (raw) {
        const prev = JSON.parse(raw);
        if (prev && prev.day === day && prev.map) obj = prev;
      }
    } catch (e) { /* ignore */ }
    obj.map[key] = { ce_oi: ceOi, pe_oi: peOi, at: meta || new Date().toISOString() };
    localStorage.setItem(SC_OI_SNAP_KEY, JSON.stringify(obj));
  } catch (e) { /* ignore */ }
}
function loadBandSnap(symbol, expiry) {
  try {
    const raw = localStorage.getItem(SC_BAND_SNAP_KEY);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    if (!obj || obj.day !== scIstDayKey() || !obj.map) return null;
    return obj.map[`${symbol}|${expiry}`] || null;
  } catch (e) { return null; }
}
function saveBandSnap(symbol, expiry, rows, at) {
  try {
    const day = scIstDayKey();
    let obj = { day, map: {} };
    try {
      const raw = localStorage.getItem(SC_BAND_SNAP_KEY);
      if (raw) {
        const prev = JSON.parse(raw);
        if (prev && prev.day === day && prev.map) obj = prev;
      }
    } catch (e) { /* ignore */ }
    const m = {};
    (rows || []).forEach((r) => {
      m[String(r.strike)] = { ce_oi: r.ce_oi, pe_oi: r.pe_oi };
    });
    obj.map[`${symbol}|${expiry}`] = { at: at || '', strikes: m };
    localStorage.setItem(SC_BAND_SNAP_KEY, JSON.stringify(obj));
  } catch (e) { /* ignore */ }
}
function scOiDomCell(side, label, ratio, bidQty, askQty) {
  const cls = scDomClass(side);
  const ratioBit = ratio != null ? ` ${ratio}×` : '';
  const qtyBit = (bidQty != null || askQty != null)
    ? `<div style="font-size:0.72rem;color:var(--muted);font-weight:500">${fmtNum(bidQty)}/${fmtNum(askQty)}</div>`
    : '';
  const text = label && label !== '—' ? label : '—';
  return `<td class="${cls}" style="text-align:left">${text}${ratioBit}${qtyBit}</td>`;
}
function bandRowsHtml(rows, centre, prevMap) {
  return (rows || []).map((r) => {
    const k = r.strike;
    const isC = centre != null && Math.abs(Number(k) - Number(centre)) < 0.01;
    const ceOi = r.ce_oi;
    const peOi = r.pe_oi;
    let ceSnap = r.ce_chg_snap;
    let peSnap = r.pe_chg_snap;
    if (prevMap && prevMap[String(k)]) {
      const p = prevMap[String(k)];
      if (ceSnap == null && ceOi != null && p.ce_oi != null) ceSnap = Number(ceOi) - Number(p.ce_oi);
      if (peSnap == null && peOi != null && p.pe_oi != null) peSnap = Number(peOi) - Number(p.pe_oi);
    }
    const pcrS = (ceOi > 0 && peOi != null) ? (Number(peOi) / Number(ceOi)).toFixed(2) : 'n/a';
    return `<tr class="${isC ? 'centre' : ''}">
      <td>${isC ? '★ ' : ''}${k}</td>
      <td>${fmtNum(ceOi)}</td>
      <td class="${chgClass(r.ce_chg_day)}">${fmtChg(r.ce_chg_day)}</td>
      <td class="${chgClass(ceSnap)}">${fmtChg(ceSnap)}</td>
      ${scOiDomCell(r.ce_dom_side, r.ce_dom_label, r.ce_dom_ratio, r.ce_bid_qty, r.ce_ask_qty)}
      <td>${fmtNum(peOi)}</td>
      <td class="${chgClass(r.pe_chg_day)}">${fmtChg(r.pe_chg_day)}</td>
      <td class="${chgClass(peSnap)}">${fmtChg(peSnap)}</td>
      ${scOiDomCell(r.pe_dom_side, r.pe_dom_label, r.pe_dom_ratio, r.pe_bid_qty, r.pe_ask_qty)}
      <td>${pcrS}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="10">No strike data</td></tr>';
}
function renderScOiRow(d) {
  const band = d.band;
  if (band && Array.isArray(band.strikes) && band.strikes.length) {
    const centre = band.centre_strike ?? d.strike;
    const sym = band.symbol || d.symbol || '';
    const exp = band.expiry || d.expiry || '';
    const prev = loadBandSnap(sym, exp);
    const prevMap = prev && prev.strikes ? prev.strikes : null;
    $('scOiRows').innerHTML = bandRowsHtml(band.strikes, centre, prevMap);
    const kind = (d.underlying_type === 'Indices') ? 'Index' : 'Stock';
    $('scOiNote').textContent = prev
      ? `${kind} · ${sym} ${exp} · spot ${d.spot ?? '—'} · ATM ${d.atm_strike ?? '—'} · ±${band.strike_range ?? 5} · Δsnap vs ${prev.at || 'earlier'}`
      : `${kind} · ${sym} ${exp} · spot ${d.spot ?? '—'} · ATM ${d.atm_strike ?? '—'} · ±${band.strike_range ?? 5} · Δday = NSE; Δsnap after 2nd Check`;
    saveBandSnap(sym, exp, band.strikes, d.fetched_at || d.chain_timestamp || '');
    return;
  }
  const ce = (d.legs || {}).CE;
  const pe = (d.legs || {}).PE;
  const ceOi = ce && ce.oi != null ? Number(ce.oi) : null;
  const peOi = pe && pe.oi != null ? Number(pe.oi) : null;
  const ceDay = ce && ce.oi_chg != null ? Number(ce.oi_chg) : null;
  const peDay = pe && pe.oi_chg != null ? Number(pe.oi_chg) : null;
  const key = scOiSnapKey(d);
  const prev = loadScOiSnap(key);
  const ceSnap = (prev && ceOi != null && prev.ce_oi != null) ? (ceOi - Number(prev.ce_oi)) : null;
  const peSnap = (prev && peOi != null && prev.pe_oi != null) ? (peOi - Number(prev.pe_oi)) : null;
  const pcr = (ceOi > 0 && peOi != null) ? (peOi / ceOi).toFixed(2) : 'n/a';
  const ceDom = (ce && ce.domination) || {};
  const peDom = (pe && pe.domination) || {};
  $('scOiRows').innerHTML = `<tr class="centre">
    <td>★ ${d.strike}</td>
    <td>${fmtNum(ceOi)}</td>
    <td class="${chgClass(ceDay)}">${fmtChg(ceDay)}</td>
    <td class="${chgClass(ceSnap)}">${fmtChg(ceSnap)}</td>
    ${scOiDomCell(ceDom.side, ceDom.label || (ce && ce.domination_label), ceDom.ratio, ce && ce.bid_qty, ce && ce.ask_qty)}
    <td>${fmtNum(peOi)}</td>
    <td class="${chgClass(peDay)}">${fmtChg(peDay)}</td>
    <td class="${chgClass(peSnap)}">${fmtChg(peSnap)}</td>
    ${scOiDomCell(peDom.side, peDom.label || (pe && pe.domination_label), peDom.ratio, pe && pe.bid_qty, pe && pe.ask_qty)}
    <td>${pcr}</td>
  </tr>`;
  $('scOiNote').textContent = prev
    ? `Δsnap vs prior check (${prev.at || 'earlier today'}).`
    : 'Δday = NSE session change. Δsnap needs a second Check on this strike today.';
  saveScOiSnap(key, ceOi, peOi, d.fetched_at || d.chain_timestamp || '');
}

function scSetupLeanLabel(lean) {
  const map = {
    BUY_CE: 'Buy CE', BUY_PE: 'Buy PE',
    AVOID_CE: 'Avoid CE', AVOID_PE: 'Avoid PE', WAIT: 'Wait',
  };
  return map[lean] || lean || 'Wait';
}
function scSetupClass(lean) {
  if (lean === 'BUY_CE') return 'ce';
  if (lean === 'BUY_PE') return 'pe';
  if (String(lean || '').startsWith('AVOID')) return 'avoid';
  return 'mixed';
}
function scRenderSetup(d) {
  const setup = d.setup;
  const el = $('scFavour');
  if (!setup) return false;
  el.classList.remove('ce', 'pe', 'mixed', 'avoid');
  const lean = setup.lean || 'WAIT';
  const side = setup.lean_side;
  const pack = (side && setup[side]) ? setup[side] : null;
  const pa = setup.price_action || {};
  el.classList.add(scSetupClass(lean));

  const grid = [];
  grid.push(`<div><div class="k">Spot → strike</div><div class="v">${pa.spot ?? '—'} → ${pa.strike ?? d.strike}` +
    (pa.points_to_strike != null ? ` (${pa.points_to_strike > 0 ? '+' : ''}${pa.points_to_strike} pts / ${pa.pct_to_strike}%)` : '') +
    ` · ${pa.reach || '—'}</div></div>`);
  if (pa.day_high != null || pa.day_low != null || pa.day_change_pct != null) {
    grid.push(`<div><div class="k">Price action</div><div class="v">` +
      (pa.day_change_pct != null ? `Day ${pa.day_change_pct > 0 ? '+' : ''}${pa.day_change_pct}%` : 'Day —') +
      (pa.day_high != null ? ` · H ${pa.day_high}` : '') +
      (pa.day_low != null ? ` · L ${pa.day_low}` : '') +
      (pa.near_day_high ? ' · near high' : '') +
      (pa.near_day_low ? ' · near low' : '') +
      `</div></div>`);
  }
  if (pack && pack.present) {
    grid.push(`<div><div class="k">${side} setup</div><div class="v">Score ${pack.score} (${pack.grade})` +
      (pack.breakout_ready ? ' · breakout ready' : '') +
      (pack.points_needed != null ? ` · ${pack.points_needed} pts needed` : '') +
      `</div></div>`);
    grid.push(`<div><div class="k">OI / book</div><div class="v">${pack.flow_label || '—'} · ${pack.domination_label || '—'} · liq ${pack.liquidity || '—'}</div></div>`);
  } else {
    const ce = setup.CE || {};
    const pe = setup.PE || {};
    grid.push(`<div><div class="k">CE / PE scores</div><div class="v">CE ${ce.score ?? '—'} (${ce.grade || '—'}) · PE ${pe.score ?? '—'} (${pe.grade || '—'})</div></div>`);
  }

  let checksHtml = '';
  if (pack && Array.isArray(pack.checks) && pack.checks.length) {
    checksHtml = `<ul class="sc-checks">${pack.checks.map((c) =>
      `<li class="${c.ok ? 'ok' : 'bad'}">${c.ok ? '✓' : '✗'} ${c.text}</li>`
    ).join('')}</ul>`;
  }
  const tips = Array.isArray(setup.tips) ? setup.tips : [];
  const tipsHtml = tips.length
    ? `<div class="sc-tips">${tips.map((t) => `· ${t}`).join('<br/>')}</div>`
    : '';

  el.style.display = 'block';
  el.innerHTML =
    `<div class="lean">${scSetupLeanLabel(lean)}</div>` +
    `<div class="plain">${setup.headline || ''}</div>` +
    `<div class="sc-setup-grid">${grid.join('')}</div>` +
    checksHtml + tipsHtml;
  return true;
}
function scFavourCaption(d) {
  if (scRenderSetup(d)) return;
  const el = $('scFavour');
  el.style.display = 'none';
  el.textContent = '';
}

function scClearCallPA() {
  $('scCallPA').textContent = '—';
  $('scCallSpotStrike').textContent = '—';
  $('scCallDayChg').textContent = '—';
  $('scCallHL').textContent = '—';
  $('scCallNear').textContent = '—';
}
function renderScCallPriceAction(d, c) {
  const pa = (d.setup && d.setup.price_action) || {};
  const summary = (c && c.price_action_summary) || '';
  $('scCallPA').textContent = summary || '—';

  const pts = pa.points_to_strike;
  const pct = pa.pct_to_strike;
  const reach = pa.reach || '';
  if (pa.spot != null && pa.strike != null) {
    const ptsBit = pts != null ? ` (${pts > 0 ? '+' : ''}${pts} pts` + (pct != null ? ` / ${pct}%` : '') + ')' : '';
    $('scCallSpotStrike').textContent =
      `${pa.spot} → ${pa.strike}${ptsBit}${reach ? ' · ' + reach : ''}`;
  } else {
    $('scCallSpotStrike').textContent = '—';
  }

  if (pa.day_change_pct != null) {
    const n = Number(pa.day_change_pct);
    const el = $('scCallDayChg');
    el.textContent = `${n > 0 ? '+' : ''}${n}%` + (pa.prev_close != null ? ` vs prev ${pa.prev_close}` : '');
    el.className = n > 0 ? 'pos' : n < 0 ? 'neg' : 'neu';
  } else {
    $('scCallDayChg').textContent = '—';
    $('scCallDayChg').className = '';
  }

  if (pa.day_high != null || pa.day_low != null) {
    const fromH = pa.points_from_high != null ? ` (−${pa.points_from_high} from H)` : '';
    const fromL = pa.points_from_low != null ? ` (+${pa.points_from_low} from L)` : '';
    $('scCallHL').textContent =
      `H ${pa.day_high ?? '—'} / L ${pa.day_low ?? '—'}${fromH || fromL}`;
  } else {
    $('scCallHL').textContent = 'Day H/L n/a (strike distance still used)';
  }

  const nearBits = [];
  if (pa.near_day_high) nearBits.push('Near day high — CE breakout bias');
  if (pa.near_day_low) nearBits.push('Near day low — PE breakdown bias');
  if (!nearBits.length && pa.spot != null) nearBits.push('Mid-range — wait for extreme or strike reclaim');
  $('scCallNear').textContent = nearBits.join(' · ') || '—';
}
function renderScCall(d) {
  const box = $('scCallBox');
  const callEl = $('scCall');
  if (!d || !d.ok) {
    box.classList.remove('show');
    return;
  }
  const c = d.call || (d.setup && d.setup.call) || null;
  box.classList.add('show');
  if (!c) {
    callEl.textContent = 'WAIT';
    callEl.className = 'call wait';
    $('scCallHeadline').textContent = (d.setup && d.setup.headline) || 'No call payload';
    $('scCallTrend').textContent = '—';
    $('scCallTrend').className = '';
    $('scCallStrength').textContent = '—';
    $('scCallScore').textContent = '—';
    scClearCallPA();
    $('scCallReasons').innerHTML = '';
    return;
  }
  const callTxt = c.call || 'WAIT';
  callEl.textContent = callTxt;
  callEl.className = 'call ' + (callTxt === 'BUY CE' ? 'ce' : callTxt === 'BUY PE' ? 'pe' : 'wait');
  $('scCallHeadline').textContent = c.headline || '';
  const trend = c.trend || 'Sideways';
  const trendEl = $('scCallTrend');
  trendEl.textContent = `${trend}${c.trend_detail ? ' — ' + c.trend_detail : ''}`;
  trendEl.className = trend === 'Bullish' ? 'trend-bull' : trend === 'Bearish' ? 'trend-bear' : 'trend-side';
  $('scCallStrength').textContent = c.strength || '—';
  const sc = c.score != null ? c.score : '—';
  $('scCallScore').textContent = `${sc} (CE ${c.ce_score ?? '—'} / PE ${c.pe_score ?? '—'})`;
  renderScCallPriceAction(d, c);
  const reasons = Array.isArray(c.reasons) ? c.reasons : [];
  $('scCallReasons').innerHTML = reasons.map((r) => `<li>${r}</li>`).join('');
}

function scFmtPx(v) {
  if (v == null || v === '') return '—';
  const n = Number(v);
  if (Number.isNaN(n)) return '—';
  return n.toFixed(2);
}
function scDomLegLine(pack) {
  if (!pack) return '—';
  const ratio = pack.ratio != null ? ` (${pack.ratio}×)` : '';
  const book = `${scFmtPx(pack.bid)}×${fmtNum(pack.bid_qty)} / ${scFmtPx(pack.ask)}×${fmtNum(pack.ask_qty)}`;
  return `<span class="${scDomClass(pack.side)}">${pack.label || '—'}${ratio}</span> · ${book}`;
}
function renderScDomination(d) {
  const dom = d.domination;
  if (!dom) {
    $('scDomBias').textContent = '—';
    $('scDomCe').textContent = '—';
    $('scDomPe').textContent = '—';
    $('scDomOrder').textContent = '—';
    $('scDomNote').textContent = '';
    return;
  }
  const biasEl = $('scDomBias');
  biasEl.textContent = dom.bias || '—';
  biasEl.className = dom.bias_side === 'CE' ? 'bias-ce' : dom.bias_side === 'PE' ? 'bias-pe' : 'bias-mix';
  $('scDomCe').innerHTML = scDomLegLine(dom.CE);
  $('scDomPe').innerHTML = scDomLegLine(dom.PE);
  const tipLeg = (dom.bias_side && dom[dom.bias_side]) ? dom[dom.bias_side]
    : (dom.CE || dom.PE);
  $('scDomOrder').textContent = tipLeg
    ? `${tipLeg.order_prefer || '—'} · block ${tipLeg.order_block || '—'} · BAG ${tipLeg.bag ?? '—'} / FAG ${tipLeg.fag ?? '—'}`
    : '—';
  const bits = Array.isArray(dom.bits) ? dom.bits.join(' · ') : '';
  $('scDomNote').textContent = [bits, dom.note].filter(Boolean).join(' — ');
}
function renderScPremium(d) {
  const prem = d.premium;
  if (!prem) {
    $('scPremMove').textContent = '—';
    $('scPremCe').textContent = '—';
    $('scPremPe').textContent = '—';
    $('scPremUp').textContent = '—';
    $('scPremDn').textContent = '—';
    $('scPremNote').textContent = '';
    return;
  }
  const ce = (prem.legs || {}).CE;
  const pe = (prem.legs || {}).PE;
  $('scPremMove').textContent = prem.move_label || '—';
  $('scPremCe').innerHTML = ce
    ? `${scFmtPx(ce.ltp)} ${scFmtChg(ce.ltp_chg)} · Δ≈${ce.approx_delta} · ${ce.moneyness || ''}`
    : '—';
  $('scPremPe').innerHTML = pe
    ? `${scFmtPx(pe.ltp)} ${scFmtChg(pe.ltp_chg)} · Δ≈${pe.approx_delta} · ${pe.moneyness || ''}`
    : '—';
  const upBits = [];
  if (ce) upBits.push(`CE ~${ce.est_pnl_spot_up > 0 ? '+' : ''}${ce.est_pnl_spot_up}`);
  if (pe) upBits.push(`PE ~${pe.est_pnl_spot_up > 0 ? '+' : ''}${pe.est_pnl_spot_up}`);
  const dnBits = [];
  if (ce) dnBits.push(`CE ~${ce.est_pnl_spot_down > 0 ? '+' : ''}${ce.est_pnl_spot_down}`);
  if (pe) dnBits.push(`PE ~${pe.est_pnl_spot_down > 0 ? '+' : ''}${pe.est_pnl_spot_down}`);
  $('scPremUp').textContent = upBits.join(' · ') || '—';
  $('scPremDn').textContent = dnBits.join(' · ') || '—';
  $('scPremNote').textContent = prem.note || '';
}
function renderScExtras(d) {
  const panel = $('scExtraPanels');
  if (!d || !d.ok) {
    panel.style.display = 'none';
    return;
  }
  panel.style.display = 'grid';
  renderScDomination(d);
  renderScPremium(d);
}

async function strikeCheck() {
  const query = ($('scQuery').value || '').trim();
  $('scError').style.display = 'none';
  $('scError').textContent = '';
  if (!query) {
    $('scError').style.display = 'block';
    $('scError').textContent = 'Try: nifty 25900   or   hdfc dec 870   or   swiggy dec 240';
    return;
  }
  $('scCheckBtn').disabled = true;
  $('scMeta').textContent = `Fetching “${query}”…`;
  $('scFavour').style.display = 'none';
  $('scCallBox').classList.remove('show');
  try {
    const r = await fetch('/api/strike-check', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query }),
    });
    if (r.status === 401) { location.href = '/login.html'; return; }
    const d = await r.json();
    if (!d || !d.ok) {
      $('scError').style.display = 'block';
      let msg = (d && d.error) ? d.error : 'Strike check failed';
      if (d && d.nearby_strikes && d.nearby_strikes.length) {
        msg += ` · nearby: ${d.nearby_strikes.join(', ')}`;
      }
      $('scError').textContent = msg;
      $('scMeta').textContent = '';
      $('scFavour').style.display = 'none';
      $('scOiNote').textContent = '';
      $('scOiRows').innerHTML = '<tr><td colspan="10" style="text-align:left;color:var(--muted)">No data</td></tr>';
      $('scRows').innerHTML = '<tr><td colspan="10" style="text-align:left;color:var(--muted)">No data</td></tr>';
      renderScExtras(null);
      renderScCall(null);
      return;
    }
    const kind = d.underlying_type === 'Indices' ? 'Index' : 'Stock';
    const setupLean = (d.setup && d.setup.lean) ? scSetupLeanLabel(d.setup.lean) : '';
    const callTxt = (d.call && d.call.call) || '';
    const trendTxt = (d.call && d.call.trend) || '';
    $('scMeta').textContent =
      `${kind} · ${d.symbol} ${d.strike} ${d.side}` +
      (d.expiry ? ` · ${d.expiry}` : '') +
      ` · spot ${d.spot ?? '—'} · ATM ${d.atm_strike ?? '—'}` +
      (callTxt ? ` · ${callTxt}` : (setupLean ? ` · ${setupLean}` : '')) +
      (trendTxt ? ` · ${trendTxt}` : '') +
      (d.domination && d.domination.bias ? ` · ${d.domination.bias}` : '') +
      ` · ${d.fetched_at || ''}`;
    rememberStrikeQuery(query);
    renderScCall(d);
    renderScOiRow(d);
    const legs = d.legs || {};
    const rows = ['CE', 'PE'].map((s) => scLegRow(legs[s])).filter(Boolean).join('');
    $('scRows').innerHTML = rows || '<tr><td colspan="10" style="text-align:left;color:var(--muted)">No legs</td></tr>';
    scFavourCaption(d);
    renderScExtras(d);
  } catch (e) {
    $('scError').style.display = 'block';
    $('scError').textContent = String(e);
    $('scMeta').textContent = '';
    $('scFavour').style.display = 'none';
    $('scOiNote').textContent = '';
    renderScExtras(null);
    renderScCall(null);
  } finally {
    $('scCheckBtn').disabled = false;
  }
}
$('scCheckBtn').onclick = () => { strikeCheck(); };
$('scQuery').addEventListener('keydown', (e) => { if (e.key === 'Enter') strikeCheck(); });
$('scQuery').addEventListener('focus', () => { renderStrikeQueryDatalist(); });
renderStrikeQueryDatalist();
(async () => { await ensureAuth(); })();
</script>
</body>
</html>
"""


class LocalMonitorHandler(BaseHTTPRequestHandler):
    """Local desktop server only. Named so Vercel does not treat this file as an entrypoint."""

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, code: int, obj: Any, set_cookie: str | None = None) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                obj = json.loads(raw.decode("utf-8"))
                return obj if isinstance(obj, dict) else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
        qs = urllib.parse.parse_qs(raw.decode("utf-8", errors="replace"))
        return {k: (v[0] if v else "") for k, v in qs.items()}

    def _auth_context(self) -> tuple[bool, str | None, str | None]:
        """Returns (auth_enabled, raw_session_user, resolved_user)."""
        from auth_store import COOKIE_NAME, auth_enabled, parse_cookies, resolve_user, user_from_cookie

        cookies = parse_cookies(self.headers.get("Cookie"))
        raw = user_from_cookie(cookies.get(COOKIE_NAME))
        return auth_enabled(), raw, resolve_user(raw)

    def _current_user(self) -> str | None:
        return self._auth_context()[2]

    def _client_ip(self) -> str:
        fwd = self.headers.get("X-Forwarded-For") or ""
        if fwd:
            return fwd.split(",")[0].strip()
        return self.client_address[0] if self.client_address else ""

    def _serve_public(self, name: str, content_type: str) -> bool:
        path = ROOT / "public" / name
        if not path.exists():
            return False
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)
        return True

    def do_GET(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        need_login, raw_user, user = self._auth_context()

        if path == "/favicon.svg":
            if self._serve_public("favicon.svg", "image/svg+xml; charset=utf-8"):
                return
            self.send_error(404)
            return

        if path in ("/login.html", "/login"):
            if not need_login or raw_user:
                self._redirect("/")
                return
            if self._serve_public("login.html", "text/html; charset=utf-8"):
                return
            self.send_error(404)
            return

        if path in ("/register.html", "/register"):
            if not need_login or raw_user:
                self._redirect("/")
                return
            if self._serve_public("register.html", "text/html; charset=utf-8"):
                return
            self.send_error(404)
            return

        if path in ("/admin-logs.html", "/admin-logs"):
            from auth_store import is_admin_username

            if need_login and not raw_user:
                self._redirect("/login.html")
                return
            if need_login and not is_admin_username(raw_user):
                self._redirect("/")
                return
            if self._serve_public("admin-logs.html", "text/html; charset=utf-8"):
                return
            self.send_error(404)
            return

        if path == "/api/me":
            from auth_store import is_admin_username

            if need_login and not raw_user:
                self._json(401, {"ok": False, "authenticated": False, "auth_enabled": True})
                return
            admin = bool(raw_user and is_admin_username(raw_user))
            self._json(
                200,
                {
                    "ok": True,
                    "authenticated": True,
                    "auth_enabled": need_login,
                    "username": user,
                    "is_admin": admin,
                    "role": "admin" if admin else ("guest" if not need_login and not raw_user else "user"),
                    "app_version": APP_VERSION,
                },
            )
            return

        if path == "/api/admin/logs":
            from auth_store import is_admin_username, list_user_logs

            if need_login and not raw_user:
                self._json(401, {"ok": False, "error": "Login required"})
                return
            if need_login and not is_admin_username(raw_user):
                self._json(403, {"ok": False, "error": "Admin only"})
                return
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            limit = 200
            if "limit" in qs:
                try:
                    limit = int(qs["limit"][0])
                except ValueError:
                    pass
            self._json(200, {"ok": True, "logs": list_user_logs(limit)})
            return

        if path == "/api/admin/users":
            from auth_store import is_admin_username, list_users_safe

            if need_login and not raw_user:
                self._json(401, {"ok": False, "error": "Login required"})
                return
            if need_login and not is_admin_username(raw_user):
                self._json(403, {"ok": False, "error": "Admin only"})
                return
            self._json(200, {"ok": True, "users": list_users_safe()})
            return

        if path == "/api/logout":
            from auth_store import COOKIE_NAME, destroy_session, parse_cookies, session_cookie_header

            cookies = parse_cookies(self.headers.get("Cookie"))
            destroy_session(cookies.get(COOKIE_NAME), ip=self._client_ip())
            self._json(200, {"ok": True}, set_cookie=session_cookie_header("", clear=True))
            return

        if path in ("/", "/index.html"):
            if need_login and not raw_user:
                self._redirect("/login.html")
                return
            public = ROOT / "public" / "index.html"
            html = public.read_text(encoding="utf-8") if public.exists() else HTML
            self._html(html)
            return

        if path.startswith("/api/state"):
            if need_login and not raw_user:
                self._json(401, {"ok": False, "error": "Login required", "signal": {"call": "WAIT"}})
                return
            with STATE_LOCK:
                out = dict(STATE)
                out["username"] = user
                out["auth_enabled"] = need_login
                self._json(200, out)
            return

        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/register":
            from auth_store import register_user

            body = self._read_json_body()
            ok, msg = register_user(
                str(body.get("username") or ""),
                str(body.get("password") or ""),
                ip=self._client_ip(),
            )
            self._json(201 if ok else 400, {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg})
            return

        if path == "/api/login":
            from auth_store import authenticate, create_session, is_admin_username, session_cookie_header

            body = self._read_json_body()
            ok, name_or_err = authenticate(
                str(body.get("username") or ""),
                str(body.get("password") or ""),
                ip=self._client_ip(),
            )
            if not ok:
                self._json(401, {"ok": False, "error": name_or_err})
                return
            cookie = create_session(name_or_err)
            self._json(
                200,
                {"ok": True, "username": name_or_err, "is_admin": is_admin_username(name_or_err)},
                set_cookie=session_cookie_header(cookie),
            )
            return

        if path == "/api/logout":
            from auth_store import COOKIE_NAME, destroy_session, parse_cookies, session_cookie_header

            cookies = parse_cookies(self.headers.get("Cookie"))
            destroy_session(cookies.get(COOKIE_NAME), ip=self._client_ip())
            self._json(200, {"ok": True}, set_cookie=session_cookie_header("", clear=True))
            return

        if path.startswith("/api/refresh"):
            need_login, raw_user, user = self._auth_context()
            if need_login and not raw_user:
                self._json(401, {"ok": False, "error": "Login required", "signal": {"call": "WAIT"}})
                return
            body = self._read_json_body()
            prev = body.get("prev_snapshot") if isinstance(body, dict) else None
            snap = build_snapshot(None, prev_payload=prev if isinstance(prev, dict) else None)
            with STATE_LOCK:
                STATE.update(snap)
                out = dict(STATE)
                out["ok"] = True
                out["username"] = user
                out["auth_enabled"] = need_login
                self._json(200, out)
            return

        if path == "/api/strike-check":
            need_login, raw_user, user = self._auth_context()
            if need_login and not raw_user:
                self._json(401, {"ok": False, "error": "Login required"})
                return
            body = self._read_json_body()
            q = str(body.get("query") or "").strip()
            if q:
                result = check_option_strike(query=q)
            else:
                result = check_option_strike(
                    str(body.get("symbol") or ""),
                    body.get("strike"),
                    str(body.get("side") or "BOTH"),
                    (str(body.get("expiry")).strip() or None) if body.get("expiry") else None,
                )
            result["username"] = user
            self._json(200 if result.get("ok") else 400, result)
            return

        self.send_error(404)


def main() -> int:
    ap = argparse.ArgumentParser(description="NIFTY Monitor v1 — manual refresh only")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--range", type=int, choices=[3, 5, 10], default=3)
    ap.add_argument("--strike", type=int, default=None)
    ap.add_argument("--expiry", default=None)
    args = ap.parse_args()
    CFG["range"] = args.range
    CFG["strike"] = args.strike
    CFG["expiry"] = args.expiry

    host = "127.0.0.1"
    httpd = ThreadingHTTPServer((host, args.port), LocalMonitorHandler)
    url = f"http://{host}:{args.port}/"

    # No background NSE poll — user clicks Refresh now
    with STATE_LOCK:
        STATE["updated_at"] = None
        STATE["session"] = ist_session_status()
        STATE["signal"] = {
            "call": "WAIT",
            "strength": "Idle",
            "reasons": ["Click Refresh now for live NSE / CPR / VWAP data"],
            "buyers_sellers": "—",
        }
    from auth_store import ensure_superadmin

    ensure_superadmin()
    from auth_store import auth_enabled as _auth_on

    print(f"MyDesk v{APP_VERSION} running at {url}", flush=True)
    if _auth_on():
        print("Login required — Register / Log in (admin: superadmin). Ctrl+C to stop.", flush=True)
    else:
        print("Login DISABLED — open monitor directly. Set MYDESK_AUTH_ENABLED=1 to require login.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
