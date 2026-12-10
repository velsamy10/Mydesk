#!/usr/bin/env python3
"""
NIFTY Intraday Pro – Phase 1 External Option Chain Service

Fetches NIFTY option-chain OI from NSE, builds ATM ± N band aggregates,
computes Change OI vs the previous local snapshot, and writes a payload
that matches OptionChainDataSchema.json.

Pine Script cannot call this service. Use --watch and paste bridge fields
into the TradingView indicator (Method B in ExternalOptionChainService.md).

  python external_option_chain_service.py
  python external_option_chain_service.py --range 3
  python external_option_chain_service.py --strike 25200 --range 3
  python external_option_chain_service.py --watch 180 --range 3

Default band = current ATM ± 3 strikes (7 rows) with day Change OI and snapshot Change OI.
Requires Python 3.10+ (python.org installer with PATH). Research helper only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# NSE timestamps are IST; Vercel/local may run in UTC — always compare in IST.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

BASE = "https://www.nseindia.com"
INFO = "https://www.nseindia.com/api/option-chain-contract-info?symbol=NIFTY"
CHAIN = "https://www.nseindia.com/api/option-chain-v3?type=Indices&symbol=NIFTY&expiry={expiry}"
CHAIN_V3 = (
    "https://www.nseindia.com/api/option-chain-v3"
    "?type={type}&symbol={symbol}&expiry={expiry}"
)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# Fallback chain API (same cookie session) — some edges still serve this
CHAIN_LEGACY = "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY"
INDEX_SYMBOLS = frozenset(
    {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "NIFTYFPI"}
)

ROOT = Path(__file__).resolve().parent
# Vercel serverless FS is read-only except /tmp
_DATA = Path(os.environ["VERCEL_DATA_DIR"]) if os.environ.get("VERCEL_DATA_DIR") else (
    Path("/tmp/nifty_option_chain") if os.environ.get("VERCEL") else ROOT
)
if os.environ.get("VERCEL") or os.environ.get("VERCEL_DATA_DIR"):
    _DATA.mkdir(parents=True, exist_ok=True)
LIVE_PATH = _DATA / "option_chain_live.json"
PREV_PATH = _DATA / "option_chain_prev.json"
SCHEMA_VERSION = "1.0"
DEFAULT_STEP = 50
DEFAULT_STALE = 300
PCR_SIDEWAYS = 0.02
# Bid–ask liquidity: absolute ₹ and % of mid; ITM often thinner
SPREAD_OK_PCT = 1.5
SPREAD_THIN_PCT = 3.0
SPREAD_POOR_PCT = 5.0
SPREAD_OK_ABS = 2.0
SPREAD_THIN_ABS = 4.0
SPREAD_POOR_ABS = 8.0
DEPTH_THIN_TOP = 200  # L1 bid+ask qty
DEPTH_THIN_TOTAL = 5000
# Far / parked quotes: exclude from bid–ask domination (spoof / distant L1)
FAR_FROM_REF_PCT = 6.0  # bid below or ask above ref by more than this %
FAR_SPREAD_PCT = 5.0  # L1 spread wider than this % → not used for domination
DOM_RATIO = 1.25  # bid/ask qty ratio to call a side dominant


def _fnum(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _inum(v: Any, default: int = 0) -> int:
    try:
        if v is None:
            return default
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _iv_of(opt: dict[str, Any]) -> float | None:
    """NSE impliedVolatility as %; None if missing/zero."""
    try:
        v = opt.get("impliedVolatility")
        if v is None:
            return None
        f = float(v)
        return round(f, 2) if f > 0 else None
    except (TypeError, ValueError):
        return None


def moneyness_of(side: str, strike: float, spot: float, atm: float | None = None) -> str:
    # Use rounded ATM strike so 25800 vs spot 25800.6 is ATM, not micro-ITM
    if atm is not None and abs(strike - float(atm)) < 0.1:
        return "ATM"
    if abs(strike - spot) < 0.01:
        return "ATM"
    if side == "CE":
        return "ITM" if strike < spot else "OTM"
    return "ITM" if strike > spot else "OTM"


def grade_liquidity(
    spread: float | None,
    spread_pct: float | None,
    bid_qty: int,
    ask_qty: int,
    tot_buy: int,
    tot_sell: int,
    moneyness: str,
) -> str:
    """ok / thin / poor / unknown — ITM gets stricter % thresholds."""
    if spread is None or spread_pct is None:
        return "unknown"
    top = bid_qty + ask_qty
    book = tot_buy + tot_sell
    thin_depth = top < DEPTH_THIN_TOP or book < DEPTH_THIN_TOTAL
    # ITM: treat 3%+ or ₹4+ as poor sooner
    poor_pct = SPREAD_THIN_PCT if moneyness == "ITM" else SPREAD_POOR_PCT
    poor_abs = SPREAD_THIN_ABS if moneyness == "ITM" else SPREAD_POOR_ABS
    thin_pct = SPREAD_OK_PCT if moneyness == "ITM" else SPREAD_THIN_PCT
    thin_abs = SPREAD_OK_ABS if moneyness == "ITM" else SPREAD_THIN_ABS
    if spread_pct >= poor_pct or spread >= poor_abs or (moneyness == "ITM" and thin_depth and spread_pct >= SPREAD_OK_PCT):
        return "poor"
    if spread_pct >= thin_pct or spread >= thin_abs or thin_depth:
        return "thin"
    return "ok"


def near_touch_usable(
    bid: float,
    ask: float,
    ltp: float,
    mid: float | None,
    spread_pct: float | None,
) -> tuple[bool, str]:
    """
    True when L1 looks like a real near-market quote (not a parked/far spoof).
    Only L1 is used for domination — totalBuy/Sell often includes distant levels.
    """
    if bid <= 0 or ask <= 0 or ask < bid:
        return False, "no L1"
    if mid is None or mid <= 0:
        return False, "no mid"
    if spread_pct is not None and spread_pct > FAR_SPREAD_PCT:
        return False, f"wide spread {spread_pct}%"
    ref = ltp if ltp > 0 else mid
    bid_gap = (ref - bid) / ref * 100.0
    ask_gap = (ask - ref) / ref * 100.0
    if bid_gap > FAR_FROM_REF_PCT:
        return False, f"bid far below ref ({bid_gap:.1f}%)"
    if ask_gap > FAR_FROM_REF_PCT:
        return False, f"ask far above ref ({ask_gap:.1f}%)"
    return True, "near touch"


def side_domination(bid_qty: int, ask_qty: int, usable: bool) -> dict[str, Any]:
    """Bid vs ask size domination from near-touch L1 only."""
    if not usable or (bid_qty + ask_qty) <= 0:
        return {
            "side": "none",
            "label": "—",
            "bid_qty": bid_qty,
            "ask_qty": ask_qty,
            "ratio": None,
            "score": 0,
        }
    if bid_qty >= ask_qty * DOM_RATIO:
        ratio = round(bid_qty / max(ask_qty, 1), 2)
        return {
            "side": "bid",
            "label": "Bid dominates",
            "bid_qty": bid_qty,
            "ask_qty": ask_qty,
            "ratio": ratio,
            "score": 1,
        }
    if ask_qty >= bid_qty * DOM_RATIO:
        ratio = round(ask_qty / max(bid_qty, 1), 2)
        return {
            "side": "ask",
            "label": "Ask dominates",
            "bid_qty": bid_qty,
            "ask_qty": ask_qty,
            "ratio": ratio,
            "score": -1,
        }
    return {
        "side": "balanced",
        "label": "Balanced",
        "bid_qty": bid_qty,
        "ask_qty": ask_qty,
        "ratio": round(bid_qty / ask_qty, 2) if ask_qty else None,
        "score": 0,
    }


def extract_side_quote(
    opt: dict[str, Any],
    strike: float,
    spot: float,
    side: str,
    atm: float | None = None,
) -> dict[str, Any]:
    """NSE L1: buyPrice1/sellPrice1 + quantities; spread & bid vs offer depth."""
    bid = _fnum(opt.get("buyPrice1"))
    ask = _fnum(opt.get("sellPrice1"))
    bid_qty = _inum(opt.get("buyQuantity1"))
    ask_qty = _inum(opt.get("sellQuantity1"))
    tot_buy = _inum(opt.get("totalBuyQuantity"))
    tot_sell = _inum(opt.get("totalSellQuantity"))
    ltp = _fnum(opt.get("lastPrice"))
    mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else (ltp if ltp > 0 else None)
    spread = round(ask - bid, 2) if bid > 0 and ask > 0 else None
    spread_pct = round(spread / mid * 100.0, 2) if spread is not None and mid and mid > 0 else None
    depth_sum = bid_qty + ask_qty
    # + = more bid qty resting; − = more offer qty
    imbalance = round((bid_qty - ask_qty) / depth_sum, 3) if depth_sum > 0 else None
    mny = moneyness_of(side, strike, spot, atm)
    liq = grade_liquidity(spread, spread_pct, bid_qty, ask_qty, tot_buy, tot_sell, mny)
    order = recommend_order(bid if bid > 0 else None, ask if ask > 0 else None, mid, liq, imbalance)
    near_ok, near_note = near_touch_usable(bid, ask, ltp, mid, spread_pct)
    # Far book share: totals often include distant parked qty — not used for domination
    l1 = bid_qty + ask_qty
    tot = tot_buy + tot_sell
    far_book_pct = round(max(0.0, (tot - l1) / tot * 100.0), 1) if tot > 0 else None
    dom = side_domination(bid_qty, ask_qty, near_ok)
    return {
        "bid": bid if bid > 0 else None,
        "ask": ask if ask > 0 else None,
        "bid_qty": bid_qty,
        "ask_qty": ask_qty,
        "total_buy_qty": tot_buy,
        "total_sell_qty": tot_sell,
        "mid": round(mid, 2) if mid else None,
        "spread": spread,
        "spread_pct": spread_pct,
        "depth_imbalance": imbalance,
        "near_touch": near_ok,
        "near_touch_note": near_note,
        "far_book_pct": far_book_pct,
        "domination": dom,
        "moneyness": mny,
        "liquidity": liq,
        "strike": float(strike),
        "order_block": order["order_block"],
        "order_block_low": order["order_block_low"],
        "order_block_high": order["order_block_high"],
        "bag": order["bag"],  # Buy At Gap — patient limit inside spread
        "fag": order["fag"],  # Fill At Ask — aggressive buy at offer
        "order_prefer": order["prefer"],
        "order_note": order["note"],
    }


def recommend_order(
    bid: float | None,
    ask: float | None,
    mid: float | None,
    liquidity: str,
    imbalance: float | None,
) -> dict[str, Any]:
    """
    Order block = bid–ask zone for limit work.
    BAG = Buy At Gap (limit near mid / inside spread).
    FAG = Fill At Ask (pay the offer for immediate fill).
    """
    if bid is None or ask is None or mid is None or bid <= 0 or ask <= 0:
        return {
            "order_block": None,
            "order_block_low": None,
            "order_block_high": None,
            "bag": None,
            "fag": None,
            "prefer": "SKIP",
            "note": "No bid/ask — do not place order",
        }
    # Round to 0.05 (NIFTY option tick)
    def _tick(x: float) -> float:
        return round(round(x / 0.05) * 0.05, 2)

    bag = _tick(mid)
    # Keep BAG strictly inside the block when possible
    if bag <= bid:
        bag = _tick(bid + 0.05)
    if bag >= ask:
        bag = _tick(ask - 0.05)
    if bag <= bid or bag >= ask:
        bag = _tick(mid)
    fag = _tick(ask)
    block = f"{_tick(bid)} – {_tick(ask)}"

    prefer = "BAG"
    note = f"Limit in order block {block}; start BAG {_tick(bag)}, step up toward ask if unfilled"
    if liquidity == "poor":
        prefer = "SKIP"
        note = f"Wide/thin book — avoid; if must, BAG only {_tick(bag)} inside {block}, never chase FAG"
    elif liquidity == "thin":
        prefer = "BAG"
        note = f"Thin depth — prefer BAG {_tick(bag)}; use FAG {_tick(fag)} only if trade is urgent"
    elif imbalance is not None and imbalance < -0.35:
        # Heavy offer resting — ask may be sticky; mid still fine; FAG ok
        prefer = "BAG"
        note = f"Offer-heavy book — BAG {_tick(bag)} first; FAG {_tick(fag)} if need fill"
    elif imbalance is not None and imbalance > 0.35:
        prefer = "BAG"
        note = f"Bid-heavy book — BAG {_tick(bag)} may fill; FAG {_tick(fag)} if chasing"
    else:
        prefer = "BAG"
        note = f"Liquid — prefer BAG {_tick(bag)}; FAG {_tick(fag)} only for instant fill"

    return {
        "order_block": block,
        "order_block_low": _tick(bid),
        "order_block_high": _tick(ask),
        "bag": _tick(bag),
        "fag": fag,
        "prefer": prefer,
        "note": note,
    }


def _nse_headers(accept: str, referer: str = BASE + "/option-chain") -> dict[str, str]:
    return {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "en-IN,en;q=0.9",
        "Connection": "keep-alive",
        "Referer": referer,
        "Origin": BASE,
        "Sec-Fetch-Dest": "empty" if "json" in accept else "document",
        "Sec-Fetch-Mode": "cors" if "json" in accept else "navigate",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
    }


def _decode_body(resp) -> str:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if enc == "gzip":
        import gzip

        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    elif enc in ("deflate", "zlib"):
        import zlib

        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                pass
    return raw.decode("utf-8", errors="replace")


def _opener() -> urllib.request.OpenerDirector:
    """Warm NSE cookies (homepage → market → option-chain) before API calls."""
    jar = urllib.request.HTTPCookieProcessor()
    opener = urllib.request.build_opener(jar)
    warm_paths = ["/", "/market-data/live-equity-market", "/option-chain"]
    last_err: Exception | None = None
    for path in warm_paths:
        try:
            req = urllib.request.Request(
                BASE + path,
                headers=_nse_headers(
                    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    referer=BASE + "/",
                ),
            )
            with opener.open(req, timeout=20) as resp:
                _decode_body(resp)
            time.sleep(0.35)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            continue
    if last_err and not jar.cookiejar:
        raise RuntimeError(f"NSE cookie warm-up failed: {last_err}")
    return opener


def _get_json(opener: urllib.request.OpenerDirector, url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers=_nse_headers("application/json, text/plain, */*"),
    )
    with opener.open(req, timeout=30) as resp:
        raw = _decode_body(resp)
        if "Access Denied" in raw or "errors.edgesuite.net" in raw:
            raise RuntimeError(
                "NSE Access Denied (Akamai). Cloud IPs (Vercel) are often blocked — use local MyDesk."
            )
        return json.loads(raw)


def expiry_to_yymmdd(expiry: str) -> str:
    dt = datetime.strptime(expiry, "%d-%b-%Y")
    return dt.strftime("%y%m%d")


def pick_expiry(info: dict[str, Any], wanted: str | None) -> str:
    expiries: list[str] = list(info.get("expiryDates") or [])
    if not expiries:
        raise RuntimeError("No expiry dates in NSE contract-info response")
    if wanted:
        if wanted not in expiries:
            raise RuntimeError(f"Expiry {wanted!r} not in {expiries[:8]}…")
        return wanted
    today = datetime.now().date()
    live: list[str] = []
    for e in expiries:
        try:
            if datetime.strptime(e, "%d-%b-%Y").date() >= today:
                live.append(e)
        except ValueError:
            live.append(e)
    return live[0] if live else expiries[0]


def atm_strike(spot: float, step: int) -> int:
    return int(round(spot / step) * step)


def parse_chain_ts(ts: str | None) -> datetime | None:
    """Parse NSE chain timestamp as IST-aware datetime."""
    if not ts:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M"):
        try:
            return datetime.strptime(ts, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def freshness_of(chain_ts: str | None, max_stale: int) -> tuple[str, bool]:
    """Age of NSE timestamp vs now in IST (works on Vercel UTC and local IST)."""
    dt = parse_chain_ts(chain_ts)
    if dt is None:
        return "unknown", False
    now = datetime.now(IST)
    age = (now - dt).total_seconds()
    if age < 0:
        # Small clock skew only — large negative usually means TZ bug (fixed via IST)
        return ("fresh", True) if age > -120 else ("unknown", False)
    if age <= max_stale:
        return "fresh", True
    return "stale", False


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def error_payload(message: str, strike_range: int, step: int, max_stale: int) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "error",
        "message": message,
        "symbol": "NIFTY",
        "expiry": "",
        "expiry_yymmdd": "",
        "spot": None,
        "atm_strike": None,
        "strike_interval": step,
        "strike_range": strike_range,
        "chain_timestamp": None,
        "fetched_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "freshness": "unknown",
        "max_stale_seconds": max_stale,
        "usable_for_signals": False,
        "source": {
            "provider": "nseindia.com",
            "endpoints": [BASE + "/option-chain", INFO, CHAIN],
            "note": "Live fetch failed. Do not invent OI values.",
        },
        "previous_snapshot": {"available": False, "fetched_at": None, "chain_timestamp": None},
        "strikes": [],
        "aggregates": {
            "strike_count_expected": strike_range * 2 + 3,
            "strike_count_actual": 0,
            "missing_strikes": [],
            "total_ce_oi": None,
            "total_pe_oi": None,
            "pcr": None,
            "pcr_prev": None,
            "pcr_chg": None,
            "pcr_direction": "unknown",
            "ce_chg_oi": None,
            "pe_chg_oi": None,
            "ce_chg_oi_pct": None,
            "pe_chg_oi_pct": None,
            "ce_chg_day_total": None,
            "pe_chg_day_total": None,
            "max_ce_oi_strike": None,
            "max_pe_oi_strike": None,
        },
        "bridge": {
            "pcr": None,
            "pcr_direction": "unknown",
            "ce_chg_oi": None,
            "pe_chg_oi": None,
            "ce_chg_oi_pct": None,
            "pe_chg_oi_pct": None,
            "atm_strike": None,
            "spot": None,
            "freshness": "unknown",
            "usable_for_signals": False,
            "chain_timestamp": None,
            "paste_line": "PCR=n/a|DIR=unknown|CE_dOI=n/a|PE_dOI=n/a|ATM=n/a|SPOT=n/a|FRESH=unknown|USABLE=0",
        },
    }


def build_payload(
    data: dict[str, Any],
    expiry: str,
    strike_range: int,
    step: int,
    max_stale: int,
    prev: dict[str, Any] | None,
    centre_strike: int | None = None,
) -> dict[str, Any]:
    records = data.get("records") or {}
    spot_raw = records.get("underlyingValue")
    if spot_raw is None:
        raise RuntimeError("NSE chain missing records.underlyingValue")
    spot = float(spot_raw)
    chain_ts = records.get("timestamp")
    atm = atm_strike(spot, step)
    centre = int(centre_strike) if centre_strike else atm
    centre = atm_strike(float(centre), step)
    # Band = centre ± range, plus one extra ITM wing each side (CE below, PE above)
    expected = [centre + i * step for i in range(-strike_range, strike_range + 1)]
    extra_itm_ce = centre - (strike_range + 1) * step
    extra_itm_pe = centre + (strike_range + 1) * step
    if extra_itm_ce not in expected:
        expected = [extra_itm_ce] + expected
    if extra_itm_pe not in expected:
        expected = expected + [extra_itm_pe]

    by_strike: dict[int, dict[str, Any]] = {}
    for rec in records.get("data") or []:
        k = rec.get("strikePrice")
        if k is None:
            continue
        ki = int(float(k))
        ce = rec.get("CE") or {}
        pe = rec.get("PE") or {}
        kf = float(ki)
        ce_q = extract_side_quote(ce, kf, spot, "CE", atm)
        pe_q = extract_side_quote(pe, kf, spot, "PE", atm)
        by_strike[ki] = {
            "strike": kf,
            "ce_oi": int(ce.get("openInterest") or 0),
            "pe_oi": int(pe.get("openInterest") or 0),
            "ce_chg_day": int(ce.get("changeinOpenInterest") or 0),
            "pe_chg_day": int(pe.get("changeinOpenInterest") or 0),
            "ce_ltp": float(ce.get("lastPrice") or 0),
            "pe_ltp": float(pe.get("lastPrice") or 0),
            "ce_iv": _iv_of(ce),
            "pe_iv": _iv_of(pe),
            "ce_bid": ce_q["bid"],
            "ce_ask": ce_q["ask"],
            "ce_bid_qty": ce_q["bid_qty"],
            "ce_ask_qty": ce_q["ask_qty"],
            "ce_total_buy_qty": ce_q["total_buy_qty"],
            "ce_total_sell_qty": ce_q["total_sell_qty"],
            "ce_spread": ce_q["spread"],
            "ce_spread_pct": ce_q["spread_pct"],
            "ce_depth_imbalance": ce_q["depth_imbalance"],
            "ce_near_touch": ce_q["near_touch"],
            "ce_near_touch_note": ce_q["near_touch_note"],
            "ce_far_book_pct": ce_q["far_book_pct"],
            "ce_domination": ce_q["domination"],
            "ce_moneyness": ce_q["moneyness"],
            "ce_liquidity": ce_q["liquidity"],
            "ce_order_block": ce_q["order_block"],
            "ce_bag": ce_q["bag"],
            "ce_fag": ce_q["fag"],
            "ce_order_prefer": ce_q["order_prefer"],
            "pe_bid": pe_q["bid"],
            "pe_ask": pe_q["ask"],
            "pe_bid_qty": pe_q["bid_qty"],
            "pe_ask_qty": pe_q["ask_qty"],
            "pe_total_buy_qty": pe_q["total_buy_qty"],
            "pe_total_sell_qty": pe_q["total_sell_qty"],
            "pe_spread": pe_q["spread"],
            "pe_spread_pct": pe_q["spread_pct"],
            "pe_depth_imbalance": pe_q["depth_imbalance"],
            "pe_near_touch": pe_q["near_touch"],
            "pe_near_touch_note": pe_q["near_touch_note"],
            "pe_far_book_pct": pe_q["far_book_pct"],
            "pe_domination": pe_q["domination"],
            "pe_moneyness": pe_q["moneyness"],
            "pe_liquidity": pe_q["liquidity"],
            "pe_order_block": pe_q["order_block"],
            "pe_bag": pe_q["bag"],
            "pe_fag": pe_q["fag"],
            "pe_order_prefer": pe_q["order_prefer"],
        }

    prev_map: dict[int, dict[str, Any]] = {}
    if prev and prev.get("status") in ("ok", "partial") and prev.get("strikes"):
        for r in prev["strikes"]:
            prev_map[int(r["strike"])] = r

    strikes: list[dict[str, Any]] = []
    missing: list[float] = []
    for k in expected:
        row = by_strike.get(k)
        if not row:
            missing.append(float(k))
            continue
        p = prev_map.get(k)
        out = dict(row)
        if p:
            out["ce_chg_snap"] = out["ce_oi"] - int(p.get("ce_oi") or 0)
            out["pe_chg_snap"] = out["pe_oi"] - int(p.get("pe_oi") or 0)
            out["ce_ltp_chg_snap"] = round(out["ce_ltp"] - float(p.get("ce_ltp") or 0), 2)
            out["pe_ltp_chg_snap"] = round(out["pe_ltp"] - float(p.get("pe_ltp") or 0), 2)
            out["ce_iv_chg_snap"] = (
                round(float(out["ce_iv"]) - float(p["ce_iv"]), 2)
                if out.get("ce_iv") is not None and p.get("ce_iv") is not None
                else None
            )
            out["pe_iv_chg_snap"] = (
                round(float(out["pe_iv"]) - float(p["pe_iv"]), 2)
                if out.get("pe_iv") is not None and p.get("pe_iv") is not None
                else None
            )
        else:
            out["ce_chg_snap"] = None
            out["pe_chg_snap"] = None
            out["ce_ltp_chg_snap"] = None
            out["pe_ltp_chg_snap"] = None
            out["ce_iv_chg_snap"] = None
            out["pe_iv_chg_snap"] = None
        strikes.append(out)

    total_ce = sum(r["ce_oi"] for r in strikes)
    total_pe = sum(r["pe_oi"] for r in strikes)
    pcr = (total_pe / total_ce) if total_ce > 0 else None
    pcr_prev = None
    if prev and (prev.get("aggregates") or {}).get("pcr") is not None:
        pcr_prev = float(prev["aggregates"]["pcr"])
    pcr_chg = (pcr - pcr_prev) if pcr is not None and pcr_prev is not None else None
    if pcr_chg is None:
        pcr_dir = "unknown"
    elif pcr_chg >= PCR_SIDEWAYS:
        pcr_dir = "rising"
    elif pcr_chg <= -PCR_SIDEWAYS:
        pcr_dir = "falling"
    else:
        pcr_dir = "sideways"

    has_snap = any(r.get("ce_chg_snap") is not None for r in strikes)
    if has_snap:
        ce_chg_oi = sum(int(r["ce_chg_snap"] or 0) for r in strikes)
        pe_chg_oi = sum(int(r["pe_chg_snap"] or 0) for r in strikes)
        prev_ce = sum(int(prev_map[int(r["strike"])].get("ce_oi") or 0) for r in strikes if int(r["strike"]) in prev_map)
        prev_pe = sum(int(prev_map[int(r["strike"])].get("pe_oi") or 0) for r in strikes if int(r["strike"]) in prev_map)
        ce_chg_pct = (ce_chg_oi / prev_ce * 100.0) if prev_ce > 0 else None
        pe_chg_pct = (pe_chg_oi / prev_pe * 100.0) if prev_pe > 0 else None
    else:
        ce_chg_oi = pe_chg_oi = None
        ce_chg_pct = pe_chg_pct = None

    max_ce_k = max(strikes, key=lambda r: r["ce_oi"])["strike"] if strikes else None
    max_pe_k = max(strikes, key=lambda r: r["pe_oi"])["strike"] if strikes else None

    # Liquidity focus: ATM + 2 nearest ITM CE and 2 nearest ITM PE (thin books / wide spreads)
    atm_row = next((r for r in strikes if abs(float(r["strike"]) - float(atm)) < 0.1), None)
    # CE ITM: strikes below ATM, nearest first (highest strike first)
    itm_ce_rows = sorted(
        [r for r in strikes if r.get("ce_moneyness") == "ITM"],
        key=lambda r: float(r["strike"]),
        reverse=True,
    )[:2]
    # PE ITM: strikes above ATM, nearest first (lowest strike first)
    itm_pe_rows = sorted(
        [r for r in strikes if r.get("pe_moneyness") == "ITM"],
        key=lambda r: float(r["strike"]),
    )[:2]
    itm_ce = itm_ce_rows[0] if itm_ce_rows else None
    itm_ce_2 = itm_ce_rows[1] if len(itm_ce_rows) > 1 else None
    itm_pe = itm_pe_rows[0] if itm_pe_rows else None
    itm_pe_2 = itm_pe_rows[1] if len(itm_pe_rows) > 1 else None

    def _liq_snap(row: dict[str, Any] | None, prefix: str) -> dict[str, Any] | None:
        if not row:
            return None
        # Prefer fields already on side quote; fall back to recomputing from bid/ask
        bid = row.get(f"{prefix}_bid")
        ask = row.get(f"{prefix}_ask")
        mid = None
        if bid is not None and ask is not None and float(bid) > 0 and float(ask) > 0:
            mid = round((float(bid) + float(ask)) / 2.0, 2)
        order = recommend_order(
            float(bid) if bid is not None else None,
            float(ask) if ask is not None else None,
            mid,
            str(row.get(f"{prefix}_liquidity") or "unknown"),
            row.get(f"{prefix}_depth_imbalance"),
        )
        return {
            "strike": row["strike"],
            "bid": bid,
            "ask": ask,
            "bid_qty": row.get(f"{prefix}_bid_qty"),
            "ask_qty": row.get(f"{prefix}_ask_qty"),
            "spread": row.get(f"{prefix}_spread"),
            "spread_pct": row.get(f"{prefix}_spread_pct"),
            "depth_imbalance": row.get(f"{prefix}_depth_imbalance"),
            "near_touch": row.get(f"{prefix}_near_touch"),
            "near_touch_note": row.get(f"{prefix}_near_touch_note"),
            "far_book_pct": row.get(f"{prefix}_far_book_pct"),
            "domination": row.get(f"{prefix}_domination"),
            "moneyness": row.get(f"{prefix}_moneyness"),
            "liquidity": row.get(f"{prefix}_liquidity"),
            "ltp": row.get(f"{prefix}_ltp"),
            "order_block": order["order_block"],
            "order_block_low": order["order_block_low"],
            "order_block_high": order["order_block_high"],
            "bag": order["bag"],
            "fag": order["fag"],
            "order_prefer": order["prefer"],
            "order_note": order["note"],
        }

    poor_ce = sum(1 for r in strikes if r.get("ce_liquidity") == "poor")
    poor_pe = sum(1 for r in strikes if r.get("pe_liquidity") == "poor")
    thin_ce = sum(1 for r in strikes if r.get("ce_liquidity") in ("thin", "poor"))
    thin_pe = sum(1 for r in strikes if r.get("pe_liquidity") in ("thin", "poor"))

    # Near-touch L1 domination only (excludes far/parked quotes + total book)
    ce_bid_nt = ce_ask_nt = pe_bid_nt = pe_ask_nt = 0
    ce_used = pe_used = 0
    ce_skipped = pe_skipped = 0
    for r in strikes:
        if r.get("ce_near_touch"):
            ce_bid_nt += int(r.get("ce_bid_qty") or 0)
            ce_ask_nt += int(r.get("ce_ask_qty") or 0)
            ce_used += 1
        else:
            ce_skipped += 1
        if r.get("pe_near_touch"):
            pe_bid_nt += int(r.get("pe_bid_qty") or 0)
            pe_ask_nt += int(r.get("pe_ask_qty") or 0)
            pe_used += 1
        else:
            pe_skipped += 1
    ce_dom = side_domination(ce_bid_nt, ce_ask_nt, ce_used > 0 and (ce_bid_nt + ce_ask_nt) > 0)
    pe_dom = side_domination(pe_bid_nt, pe_ask_nt, pe_used > 0 and (pe_bid_nt + pe_ask_nt) > 0)
    # Bias: CE bid / PE ask → bullish; CE ask / PE bid → bearish
    bias_score = int(ce_dom.get("score") or 0) - int(pe_dom.get("score") or 0)
    if bias_score >= 2:
        bias, bias_label = "bullish", "CE bid + PE ask dominate (near touch)"
    elif bias_score == 1:
        bias, bias_label = "mild_bullish", "Near-touch lean bullish"
    elif bias_score <= -2:
        bias, bias_label = "bearish", "CE ask + PE bid dominate (near touch)"
    elif bias_score == -1:
        bias, bias_label = "mild_bearish", "Near-touch lean bearish"
    else:
        bias, bias_label = "neutral", "Near-touch book balanced / thin"
    atm_ce_dom = (atm_row or {}).get("ce_domination") or side_domination(0, 0, False)
    atm_pe_dom = (atm_row or {}).get("pe_domination") or side_domination(0, 0, False)
    domination = {
        "ce": {
            **ce_dom,
            "strikes_used": ce_used,
            "strikes_skipped_far": ce_skipped,
        },
        "pe": {
            **pe_dom,
            "strikes_used": pe_used,
            "strikes_skipped_far": pe_skipped,
        },
        "atm_ce": atm_ce_dom,
        "atm_pe": atm_pe_dom,
        "bias": bias,
        "bias_score": bias_score,
        "bias_label": bias_label,
        "note": (
            f"L1 bid vs ask only when quote is near mid/LTP "
            f"(gap≤{FAR_FROM_REF_PCT}%, spread≤{FAR_SPREAD_PCT}%). "
            "Far/parked prices and totalBuy/Sell distant book are ignored."
        ),
    }

    # ATM IV (NSE impliedVolatility %) — caution filter for option buyers
    ce_iv = atm_row.get("ce_iv") if atm_row else None
    pe_iv = atm_row.get("pe_iv") if atm_row else None
    atm_iv = None
    if ce_iv is not None and pe_iv is not None:
        atm_iv = round((float(ce_iv) + float(pe_iv)) / 2.0, 2)
    elif ce_iv is not None:
        atm_iv = float(ce_iv)
    elif pe_iv is not None:
        atm_iv = float(pe_iv)
    prev_atm = (prev or {}).get("iv") or {}
    prev_atm_iv = prev_atm.get("atm_iv")
    atm_iv_chg = (
        round(float(atm_iv) - float(prev_atm_iv), 2)
        if atm_iv is not None and prev_atm_iv is not None
        else None
    )
    # Rich if IV jumped vs last poll, or absolute ATM IV elevated for NIFTY weeklies
    iv_rich = False
    if atm_iv_chg is not None and atm_iv_chg >= 1.5:
        iv_rich = True
    if atm_iv is not None and atm_iv >= 18.0:
        iv_rich = True
    iv = {
        "ce_iv": ce_iv,
        "pe_iv": pe_iv,
        "atm_iv": atm_iv,
        "atm_iv_prev": prev_atm_iv,
        "atm_iv_chg": atm_iv_chg,
        "ce_iv_chg": atm_row.get("ce_iv_chg_snap") if atm_row else None,
        "pe_iv_chg": atm_row.get("pe_iv_chg_snap") if atm_row else None,
        "iv_rich": iv_rich,
        "note": "IV = NSE impliedVolatility %. Rising/high IV = expensive premium for buyers (crush risk).",
    }

    liquidity = {
        "atm_ce": _liq_snap(atm_row, "ce"),
        "atm_pe": _liq_snap(atm_row, "pe"),
        "nearest_itm_ce": _liq_snap(itm_ce, "ce"),
        "second_itm_ce": _liq_snap(itm_ce_2, "ce"),
        "nearest_itm_pe": _liq_snap(itm_pe, "pe"),
        "second_itm_pe": _liq_snap(itm_pe_2, "pe"),
        "itm_ce": [_liq_snap(r, "ce") for r in itm_ce_rows],
        "itm_pe": [_liq_snap(r, "pe") for r in itm_pe_rows],
        "band_poor_ce": poor_ce,
        "band_poor_pe": poor_pe,
        "band_thin_ce": thin_ce,
        "band_thin_pe": thin_pe,
        "domination": domination,
        "note": (
            "Strike + order block (bid–ask). BAG=Buy At Gap (limit near mid). "
            "FAG=Fill At Ask (pay offer). Prefer BAG; FAG only if urgent. ITM often thinner. "
            "Domination uses near-touch L1 only — far quotes excluded."
        ),
    }

    fresh, fresh_ok = freshness_of(chain_ts if isinstance(chain_ts, str) else None, max_stale)
    expected_n = strike_range * 2 + 3  # ± range plus one extra ITM CE + one extra ITM PE
    actual_n = len(strikes)
    if actual_n == 0:
        status = "error"
        usable = False
        msg = "No strikes returned in ATM band"
    elif missing:
        status = "partial"
        usable = fresh_ok and actual_n >= max(3, expected_n // 2)
        msg = f"Missing strikes: {missing}"
    else:
        status = "ok"
        usable = fresh_ok
        msg = None

    # First snapshot: PCR level usable if fresh, but Change OI unknown
    if not has_snap and status in ("ok", "partial"):
        msg = (msg + "; " if msg else "") + "No previous snapshot yet – Change OI unknown until next poll"

    paste = (
        f"PCR={pcr if pcr is not None else 'n/a'}|"
        f"DIR={pcr_dir}|"
        f"CE_dOI={ce_chg_oi if ce_chg_oi is not None else 'n/a'}|"
        f"PE_dOI={pe_chg_oi if pe_chg_oi is not None else 'n/a'}|"
        f"ATM={atm}|SPOT={spot}|FRESH={fresh}|USABLE={1 if usable else 0}|"
        f"TS={chain_ts or 'n/a'}"
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "message": msg,
        "symbol": "NIFTY",
        "expiry": expiry,
        "expiry_yymmdd": expiry_to_yymmdd(expiry),
        "spot": spot,
        "atm_strike": float(atm),
        "centre_strike": float(centre),
        "strike_interval": float(step),
        "strike_range": strike_range,
        "chain_timestamp": chain_ts,
        "fetched_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "freshness": fresh,
        "max_stale_seconds": max_stale,
        "usable_for_signals": usable,
        "source": {
            "provider": "nseindia.com",
            "endpoints": [
                BASE + "/option-chain",
                INFO,
                CHAIN.format(expiry=urllib.parse.quote(expiry)),
            ],
            "note": "Live NSE-derived payload written by external_option_chain_service.py",
        },
        "previous_snapshot": {
            "available": bool(prev and prev.get("status") in ("ok", "partial")),
            "fetched_at": (prev or {}).get("fetched_at"),
            "chain_timestamp": (prev or {}).get("chain_timestamp"),
        },
        "strikes": strikes,
        "aggregates": {
            "strike_count_expected": expected_n,
            "strike_count_actual": actual_n,
            "missing_strikes": missing,
            "total_ce_oi": total_ce,
            "total_pe_oi": total_pe,
            "pcr": round(pcr, 4) if pcr is not None else None,
            "pcr_prev": round(pcr_prev, 4) if pcr_prev is not None else None,
            "pcr_chg": round(pcr_chg, 4) if pcr_chg is not None else None,
            "pcr_direction": pcr_dir,
            "ce_chg_oi": ce_chg_oi,
            "pe_chg_oi": pe_chg_oi,
            "ce_chg_oi_pct": round(ce_chg_pct, 3) if ce_chg_pct is not None else None,
            "pe_chg_oi_pct": round(pe_chg_pct, 3) if pe_chg_pct is not None else None,
            "ce_chg_day_total": sum(int(r["ce_chg_day"] or 0) for r in strikes),
            "pe_chg_day_total": sum(int(r["pe_chg_day"] or 0) for r in strikes),
            "max_ce_oi_strike": max_ce_k,
            "max_pe_oi_strike": max_pe_k,
            "liquidity": liquidity,
            "domination": domination,
            "iv": iv,
        },
        "liquidity": liquidity,
        "domination": domination,
        "iv": iv,
        "bridge": {
            "pcr": round(pcr, 4) if pcr is not None else None,
            "pcr_direction": pcr_dir,
            "ce_chg_oi": ce_chg_oi,
            "pe_chg_oi": pe_chg_oi,
            "ce_chg_oi_pct": round(ce_chg_pct, 3) if ce_chg_pct is not None else None,
            "pe_chg_oi_pct": round(pe_chg_pct, 3) if pe_chg_pct is not None else None,
            "atm_strike": float(atm),
            "centre_strike": float(centre),
            "spot": spot,
            "freshness": fresh,
            "usable_for_signals": usable,
            "chain_timestamp": chain_ts,
            "paste_line": paste,
        },
    }


def fetch_once(
    expiry: str | None,
    strike_range: int,
    step: int,
    max_stale: int,
    centre_strike: int | None = None,
    prev_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    prev_override: optional prior payload (browser cache / in-memory STATE).
    Needed on Vercel where /tmp snapshots do not survive cold starts.
    """
    prev: dict[str, Any] | None = None
    if isinstance(prev_override, dict) and prev_override.get("strikes"):
        prev = dict(prev_override)
        if prev.get("status") not in ("ok", "partial"):
            prev["status"] = "ok"
    if prev is None:
        prev = load_json(LIVE_PATH) or load_json(PREV_PATH)
    try:
        last_exc: Exception | None = None
        data: dict[str, Any] | None = None
        use = expiry
        for attempt in range(2):
            try:
                opener = _opener()
                info = _get_json(opener, INFO)
                use = pick_expiry(info, expiry)
                try:
                    data = _get_json(opener, CHAIN.format(expiry=urllib.parse.quote(use)))
                except Exception:
                    # Legacy indices endpoint (full chain; filter expiry in build if present)
                    data = _get_json(opener, CHAIN_LEGACY)
                if (data.get("records") or {}).get("data"):
                    break
                raise RuntimeError("Empty option-chain payload (check expiry / session)")
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                data = None
                time.sleep(0.6 * (attempt + 1))
        if not data:
            raise last_exc or RuntimeError("NSE option chain fetch failed")
        # Legacy payload may include multiple expiries — prefer selected when present
        recs = (data.get("records") or {}).get("data") or []
        if use and recs and any(r.get("expiryDate") for r in recs):
            filtered = [r for r in recs if r.get("expiryDate") == use]
            if filtered:
                data = dict(data)
                data["records"] = dict(data.get("records") or {})
                data["records"]["data"] = filtered
                data["records"]["expiryDates"] = list(
                    (data["records"].get("expiryDates") or []) or [use]
                )
        if not use:
            raise RuntimeError("No NSE expiry resolved")
        payload = build_payload(data, use, strike_range, step, max_stale, prev, centre_strike)
    except Exception as exc:  # noqa: BLE001 – surface any fetch failure in schema
        msg = str(exc)
        if "403" in msg or "Forbidden" in msg or "Access Denied" in msg:
            msg = (
                f"{msg} — NSE blocked this cloud IP. Use local http://127.0.0.1:8765/ "
                "for live OI/bid-ask (Yahoo CPR/VWAP/VIX still work on Vercel)."
            )
        payload = error_payload(msg, strike_range, step, max_stale)

    # Rotate snapshots only on usable or partial success with strikes
    if payload.get("status") in ("ok", "partial") and payload.get("strikes"):
        if LIVE_PATH.exists():
            try:
                PREV_PATH.write_text(LIVE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                pass
        save_json(LIVE_PATH, payload)
    else:
        save_json(LIVE_PATH, payload)
    return payload


def _fmt_chg(v: Any) -> str:
    if v is None:
        return "n/a"
    n = int(v)
    return f"{n:+d}" if n != 0 else "0"


def print_summary(payload: dict[str, Any]) -> None:
    agg = payload.get("aggregates") or {}
    br = payload.get("bridge") or {}
    centre = payload.get("centre_strike", payload.get("atm_strike"))
    atm = payload.get("atm_strike")
    print("=" * 72)
    print(f"NIFTY OI band | {payload.get('fetched_at')}")
    print(f"status={payload.get('status')}  freshness={payload.get('freshness')}  usable={payload.get('usable_for_signals')}")
    if payload.get("message"):
        print(f"message: {payload['message']}")
    print(
        f"expiry={payload.get('expiry')}  spot={payload.get('spot')}  "
        f"ATM={atm}  centre={centre}  range=±{payload.get('strike_range')} "
        f"({payload.get('strike_range', 0) * 2 + 1} strikes)"
    )
    print(f"NSE ts={payload.get('chain_timestamp')}")
    print("-" * 72)
    print(
        f"{'Strike':>8}  {'CE OI':>10}  {'CE Δday':>10}  {'CE Δsnap':>10}  "
        f"{'PE OI':>10}  {'PE Δday':>10}  {'PE Δsnap':>10}  {'PCR':>6}"
    )
    for r in payload.get("strikes") or []:
        k = int(r.get("strike") or 0)
        mark = "*" if centre is not None and abs(float(k) - float(centre)) < 0.1 else " "
        ce = r.get("ce_oi")
        pe = r.get("pe_oi")
        pcr = (pe / ce) if ce and pe is not None and ce > 0 else None
        print(
            f"{mark}{k:7d}  {int(ce or 0):10d}  {_fmt_chg(r.get('ce_chg_day')):>10}  {_fmt_chg(r.get('ce_chg_snap')):>10}  "
            f"{int(pe or 0):10d}  {_fmt_chg(r.get('pe_chg_day')):>10}  {_fmt_chg(r.get('pe_chg_snap')):>10}  "
            f"{(f'{pcr:.2f}' if pcr is not None else 'n/a'):>6}"
        )
    print("-" * 72)
    print(
        f"{'Strike':>8}  {'CE Bid':>8}  {'CE Ask':>8}  {'Sprd':>6}  {'BidQty':>7}  {'AskQty':>7}  {'Liq':>5}  "
        f"{'PE Bid':>8}  {'PE Ask':>8}  {'Sprd':>6}  {'BidQty':>7}  {'AskQty':>7}  {'Liq':>5}"
    )
    for r in payload.get("strikes") or []:
        k = int(r.get("strike") or 0)
        mark = "*" if centre is not None and abs(float(k) - float(centre)) < 0.1 else " "

        def _px(v: Any) -> str:
            return f"{float(v):.2f}" if v is not None else "n/a"

        print(
            f"{mark}{k:7d}  {_px(r.get('ce_bid')):>8}  {_px(r.get('ce_ask')):>8}  "
            f"{_px(r.get('ce_spread')):>6}  {int(r.get('ce_bid_qty') or 0):7d}  {int(r.get('ce_ask_qty') or 0):7d}  "
            f"{str(r.get('ce_liquidity') or '?'):>5}  "
            f"{_px(r.get('pe_bid')):>8}  {_px(r.get('pe_ask')):>8}  "
            f"{_px(r.get('pe_spread')):>6}  {int(r.get('pe_bid_qty') or 0):7d}  {int(r.get('pe_ask_qty') or 0):7d}  "
            f"{str(r.get('pe_liquidity') or '?'):>5}"
        )
    liq = payload.get("liquidity") or agg.get("liquidity") or {}
    atm_ce = liq.get("atm_ce") or {}
    atm_pe = liq.get("atm_pe") or {}
    itm_ce_list = liq.get("itm_ce") or []
    itm_pe_list = liq.get("itm_pe") or []
    if not itm_ce_list:
        itm_ce_list = [x for x in (liq.get("nearest_itm_ce"), liq.get("second_itm_ce")) if x]
    if not itm_pe_list:
        itm_pe_list = [x for x in (liq.get("nearest_itm_pe"), liq.get("second_itm_pe")) if x]
    print("-" * 72)
    print(f"Band PCR={agg.get('pcr')} ({agg.get('pcr_direction')})  CE_OI={agg.get('total_ce_oi')}  PE_OI={agg.get('total_pe_oi')}")
    print(f"Band Change OI snapshot: CE={_fmt_chg(agg.get('ce_chg_oi'))}  PE={_fmt_chg(agg.get('pe_chg_oi'))}")
    print(f"Band Change OI day (NSE): CE={_fmt_chg(agg.get('ce_chg_day_total'))}  PE={_fmt_chg(agg.get('pe_chg_day_total'))}")
    print(f"Max CE OI strike={agg.get('max_ce_oi_strike')}  Max PE OI strike={agg.get('max_pe_oi_strike')}")
    print(
        f"ATM CE spread={atm_ce.get('spread')} ({atm_ce.get('spread_pct')}%) "
        f"bid/ask qty={atm_ce.get('bid_qty')}/{atm_ce.get('ask_qty')} liq={atm_ce.get('liquidity')} | "
        f"ATM PE spread={atm_pe.get('spread')} ({atm_pe.get('spread_pct')}%) "
        f"bid/ask qty={atm_pe.get('bid_qty')}/{atm_pe.get('ask_qty')} liq={atm_pe.get('liquidity')}"
    )
    for i, itm_ce in enumerate(itm_ce_list, 1):
        print(
            f"ITM CE #{i} {itm_ce.get('strike')}: spread={itm_ce.get('spread')} "
            f"({itm_ce.get('spread_pct')}%) depth {itm_ce.get('bid_qty')}/{itm_ce.get('ask_qty')} → {itm_ce.get('liquidity')}"
        )
    for i, itm_pe in enumerate(itm_pe_list, 1):
        print(
            f"ITM PE #{i} {itm_pe.get('strike')}: spread={itm_pe.get('spread')} "
            f"({itm_pe.get('spread_pct')}%) depth {itm_pe.get('bid_qty')}/{itm_pe.get('ask_qty')} → {itm_pe.get('liquidity')}"
        )
    print("-" * 72)
    print("BRIDGE PASTE (TradingView Method B):")
    print(br.get("paste_line"))
    print(f"Wrote: {LIVE_PATH.name}  (* = centre strike)")
    print("=" * 72)


def oi_flow_label(oi_chg: float | None, ltp_chg: float | None) -> dict[str, Any]:
    """Classify OI + premium: writing / long buildup / unwinding / short covering."""
    if oi_chg is None or ltp_chg is None:
        return {"code": "unknown", "label": "—", "detail": "Need OI Δ and LTP Δ"}
    oi_up = oi_chg > 0
    oi_dn = oi_chg < 0
    px_up = ltp_chg > 0
    px_dn = ltp_chg < 0
    if oi_up and px_dn:
        return {
            "code": "writing",
            "label": "Writing (short buildup)",
            "detail": "OI↑ + premium↓",
        }
    if oi_up and px_up:
        return {
            "code": "long_buildup",
            "label": "Long buildup",
            "detail": "OI↑ + premium↑",
        }
    if oi_dn and px_dn:
        return {
            "code": "long_unwinding",
            "label": "Long unwinding",
            "detail": "OI↓ + premium↓",
        }
    if oi_dn and px_up:
        return {
            "code": "short_covering",
            "label": "Short covering",
            "detail": "OI↓ + premium↑",
        }
    return {"code": "flat", "label": "Flat / mixed", "detail": "Little OI or premium change"}


def _leg_from_opt(
    opt: dict[str, Any] | None,
    strike: float,
    spot: float,
    side: str,
    atm: float | None,
) -> dict[str, Any] | None:
    if not isinstance(opt, dict) or not opt:
        return None
    q = extract_side_quote(opt, strike, spot, side, atm)
    oi = _inum(opt.get("openInterest"))
    oi_chg_raw = opt.get("changeinOpenInterest")
    oi_chg = _inum(oi_chg_raw) if oi_chg_raw is not None else None
    ltp = _fnum(opt.get("lastPrice"))
    ltp_chg_raw = opt.get("change")
    ltp_chg = _fnum(ltp_chg_raw) if ltp_chg_raw is not None else None
    vol = _inum(opt.get("totalTradedVolume"))
    flow = oi_flow_label(float(oi_chg) if oi_chg is not None else None, ltp_chg)
    dom = q.get("domination") or {}
    intrinsic = 0.0
    if spot > 0:
        if side == "CE":
            intrinsic = max(0.0, spot - float(strike))
        else:
            intrinsic = max(0.0, float(strike) - spot)
    extrinsic = round(max(0.0, ltp - intrinsic), 2) if ltp else None
    dist = round(float(strike) - spot, 2) if spot > 0 else None
    dist_pct = round(dist / spot * 100.0, 2) if spot > 0 and dist is not None else None
    return {
        "side": side,
        "strike": float(strike),
        "ltp": round(ltp, 2) if ltp else None,
        "ltp_chg": round(ltp_chg, 2) if ltp_chg is not None else None,
        "oi": oi,
        "oi_chg": oi_chg,
        "volume": vol,
        "iv": _iv_of(opt),
        "bid": q.get("bid"),
        "ask": q.get("ask"),
        "bid_qty": q.get("bid_qty"),
        "ask_qty": q.get("ask_qty"),
        "mid": q.get("mid"),
        "spread": q.get("spread"),
        "spread_pct": q.get("spread_pct"),
        "near_touch": q.get("near_touch"),
        "near_touch_note": q.get("near_touch_note"),
        "far_book_pct": q.get("far_book_pct"),
        "depth_imbalance": q.get("depth_imbalance"),
        "domination": dom,
        "domination_label": dom.get("label") or "—",
        "moneyness": q.get("moneyness"),
        "liquidity": q.get("liquidity"),
        "intrinsic": round(intrinsic, 2),
        "extrinsic": extrinsic,
        "distance_spot": dist,
        "distance_spot_pct": dist_pct,
        "flow": flow,
        "flow_label": flow.get("label") or "—",
        "flow_detail": flow.get("detail") or "—",
        "order_block": q.get("order_block"),
        "order_block_low": q.get("order_block_low"),
        "order_block_high": q.get("order_block_high"),
        "bag": q.get("bag"),
        "fag": q.get("fag"),
        "order_prefer": q.get("order_prefer"),
        "order_note": q.get("order_note"),
    }


SYMBOL_ALIASES: dict[str, str] = {
    "nifty": "NIFTY",
    "banknifty": "BANKNIFTY",
    "bnifty": "BANKNIFTY",
    "bn": "BANKNIFTY",
    "finnifty": "FINNIFTY",
    "midcpnifty": "MIDCPNIFTY",
    "hdfc": "HDFCBANK",
    "hdfcbank": "HDFCBANK",
    "hdfcb": "HDFCBANK",
    "indianbank": "INDIANB",
    "indiabank": "INDIANB",
    "indianb": "INDIANB",
    "powergrid": "POWERGRID",
    "pwrgrid": "POWERGRID",
    "pwgrid": "POWERGRID",
    "reliance": "RELIANCE",
    "reli": "RELIANCE",
    "sbi": "SBIN",
    "sbin": "SBIN",
    "infy": "INFY",
    "infosys": "INFY",
    "tcs": "TCS",
    "itc": "ITC",
    "icici": "ICICIBANK",
    "icicibank": "ICICIBANK",
    "axis": "AXISBANK",
    "axisbank": "AXISBANK",
    "kotak": "KOTAKBANK",
    "kotakbank": "KOTAKBANK",
    "lt": "LT",
    "lnt": "LT",
    "ongc": "ONGC",
    "ntpc": "NTPC",
    "tatasteel": "TATASTEEL",
    "tatamotors": "TATAMOTORS",
    "bajfinance": "BAJFINANCE",
    "bajajfinance": "BAJFINANCE",
}

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def parse_option_query(query: str) -> dict[str, Any]:
    """
    Parse free text like:
      hdfc dec 870
      nifty 15th dec 25600
      indianbank 970 ce december
      HDFCBANK 29-Dec-2026 870 CE
    """
    raw = (query or "").strip()
    if not raw:
        return {"ok": False, "error": "Type something like: hdfc dec 870"}

    text = re.sub(r"[,|/]+", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    low = text.lower()

    side = "BOTH"
    m_side = re.search(r"\b(ce|pe|call|calls|put|puts)\b", low)
    if m_side:
        tok = m_side.group(1)
        side = "CE" if tok.startswith("c") else "PE"
        low = (low[: m_side.start()] + " " + low[m_side.end() :]).strip()

    expiry_exact: str | None = None
    month: int | None = None
    day: int | None = None
    year: int | None = None

    m_full = re.search(r"\b(\d{1,2})-([A-Za-z]{3})-(\d{4})\b", text, re.I)
    if m_full:
        try:
            dt = datetime.strptime(
                f"{int(m_full.group(1)):02d}-{m_full.group(2).title()}-{m_full.group(3)}",
                "%d-%b-%Y",
            )
            expiry_exact = dt.strftime("%d-%b-%Y")
            low = re.sub(
                r"\b\d{1,2}-[A-Za-z]{3}-\d{4}\b", " ", low, count=1, flags=re.I
            ).strip()
        except ValueError:
            expiry_exact = None

    if expiry_exact is None:
        m_day_mon = re.search(
            r"\b(\d{1,2})(?:st|nd|rd|th)?\s*"
            r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
            r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
            r"nov(?:ember)?|dec(?:ember)?)\b"
            r"(?:\s+(20\d{2}))?",
            low,
        )
        if m_day_mon:
            day = int(m_day_mon.group(1))
            mon_key = m_day_mon.group(2)
            month = _MONTH_MAP.get(mon_key) or _MONTH_MAP.get(mon_key[:3])
            if m_day_mon.group(3):
                year = int(m_day_mon.group(3))
            low = (low[: m_day_mon.start()] + " " + low[m_day_mon.end() :]).strip()
        else:
            m_mon = re.search(
                r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
                r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
                r"nov(?:ember)?|dec(?:ember)?)\b"
                r"(?:\s+(20\d{2}))?",
                low,
            )
            if m_mon:
                mon_key = m_mon.group(1)
                month = _MONTH_MAP.get(mon_key) or _MONTH_MAP.get(mon_key[:3])
                if m_mon.group(2):
                    year = int(m_mon.group(2))
                low = (low[: m_mon.start()] + " " + low[m_mon.end() :]).strip()

    nums = [float(x) for x in re.findall(r"\b\d+(?:\.\d+)?\b", low)]
    low_no_num = re.sub(r"\b\d+(?:\.\d+)?\b", " ", low)
    low_no_num = re.sub(r"\s+", " ", low_no_num).strip()

    if not nums:
        return {
            "ok": False,
            "error": "Could not find strike — try: hdfc dec 870",
            "query": raw,
        }
    # Prefer largest number as strike (day already stripped when day+month matched)
    strike = max(nums)

    tokens = [t for t in re.split(r"[^a-z0-9]+", low_no_num) if t]
    # drop leftover month words if any
    tokens = [t for t in tokens if t not in _MONTH_MAP and t not in ("st", "nd", "rd", "th")]
    if not tokens:
        return {
            "ok": False,
            "error": "Could not find symbol — try: nifty 15th dec 25600",
            "query": raw,
        }

    # longest alias match on joined / first tokens
    symbol: str | None = None
    joined = "".join(tokens)
    if joined in SYMBOL_ALIASES:
        symbol = SYMBOL_ALIASES[joined]
    elif tokens[0] in SYMBOL_ALIASES:
        symbol = SYMBOL_ALIASES[tokens[0]]
    else:
        # try multi-token aliases like indian bank
        for n in range(len(tokens), 0, -1):
            key = "".join(tokens[:n])
            if key in SYMBOL_ALIASES:
                symbol = SYMBOL_ALIASES[key]
                break
            key2 = " ".join(tokens[:n])
            if key2.replace(" ", "") in SYMBOL_ALIASES:
                symbol = SYMBOL_ALIASES[key2.replace(" ", "")]
                break
        if symbol is None:
            symbol = tokens[0].upper()

    return {
        "ok": True,
        "query": raw,
        "symbol": symbol,
        "strike": strike,
        "side": side,
        "expiry": expiry_exact,
        "expiry_month": month,
        "expiry_day": day,
        "expiry_year": year,
    }


def resolve_expiry_from_hint(
    expiries: list[str],
    exact: str | None = None,
    month: int | None = None,
    day: int | None = None,
    year: int | None = None,
) -> str:
    """Pick NSE expiry string from exact date or month/day hint."""
    if exact:
        return pick_expiry({"expiryDates": expiries}, exact)
    if not expiries:
        raise RuntimeError("No expiry dates from NSE")
    if month is None:
        return pick_expiry({"expiryDates": expiries}, None)

    now = datetime.now(IST)
    y = year or now.year
    parsed: list[tuple[datetime, str]] = []
    for e in expiries:
        try:
            parsed.append((datetime.strptime(e, "%d-%b-%Y"), e))
        except ValueError:
            continue
    if not parsed:
        return pick_expiry({"expiryDates": expiries}, None)

    # Same calendar month (+ optional day), prefer upcoming / current year
    candidates = [p for p in parsed if p[0].month == month and (year is None or p[0].year == y)]
    if not candidates and year is None:
        candidates = [p for p in parsed if p[0].month == month and p[0].year == y + 1]
    if not candidates:
        candidates = [p for p in parsed if p[0].month == month]
    if day is not None and candidates:
        day_hits = [p for p in candidates if p[0].day == day]
        if day_hits:
            candidates = day_hits
        else:
            # closest day in that month set
            candidates = sorted(candidates, key=lambda p: abs(p[0].day - day))
    if not candidates:
        raise RuntimeError(f"No expiry matching month={month} day={day} in {expiries[:8]}")
    # Prefer not expired; else nearest
    today = now.date()
    future = [p for p in candidates if p[0].date() >= today]
    pick = future[0] if future else candidates[-1]
    return pick[1]


def check_option_strike(
    symbol: str | None = None,
    strike: float | int | None = None,
    side: str = "BOTH",
    expiry: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """
    Live NSE L1 check for one equity/index option strike.
    Pass structured fields, or a free-text `query` like "hdfc dec 870".
    """
    parsed_query: dict[str, Any] | None = None
    month_hint: int | None = None
    day_hint: int | None = None
    year_hint: int | None = None

    if query and str(query).strip():
        parsed_query = parse_option_query(str(query))
        if not parsed_query.get("ok"):
            return parsed_query
        symbol = parsed_query["symbol"]
        strike = parsed_query["strike"]
        side = parsed_query.get("side") or side or "BOTH"
        if parsed_query.get("expiry"):
            expiry = parsed_query["expiry"]
        month_hint = parsed_query.get("expiry_month")
        day_hint = parsed_query.get("expiry_day")
        year_hint = parsed_query.get("expiry_year")

    sym = (symbol or "").strip().upper()
    if not sym:
        return {"ok": False, "error": "Symbol required — try: hdfc dec 870"}
    try:
        k = float(strike)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {"ok": False, "error": "Strike must be a number — try: nifty 15th dec 25600"}
    side_u = (side or "BOTH").strip().upper()
    if side_u not in ("CE", "PE", "BOTH"):
        return {"ok": False, "error": "Side must be CE, PE, or BOTH"}

    chain_type = "Indices" if sym in INDEX_SYMBOLS else "Equity"
    try:
        opener = _opener()
        info_url = (
            f"{BASE}/api/option-chain-contract-info?symbol={urllib.parse.quote(sym)}"
        )
        info = _get_json(opener, info_url)
        expiries = list(info.get("expiryDates") or [])
        if expiry and str(expiry).strip():
            use = pick_expiry(info, str(expiry).strip())
        elif month_hint is not None:
            use = resolve_expiry_from_hint(
                expiries, None, month_hint, day_hint, year_hint
            )
        else:
            use = pick_expiry(info, None)
        url = CHAIN_V3.format(
            type=chain_type,
            symbol=urllib.parse.quote(sym),
            expiry=urllib.parse.quote(use),
        )
        data = _get_json(opener, url)
        recs = (data.get("records") or {}).get("data") or []
        if use and recs and any(r.get("expiryDate") for r in recs):
            filtered = [r for r in recs if r.get("expiryDate") == use]
            if filtered:
                recs = filtered
        if not recs:
            return {
                "ok": False,
                "error": f"No chain rows for {sym} {use}",
                "symbol": sym,
                "expiry": use,
            }
        spot = _fnum((data.get("records") or {}).get("underlyingValue"))
        strike_prices = [
            _fnum(r.get("strikePrice"))
            for r in recs
            if r.get("strikePrice") is not None
        ]
        atm = (
            min(strike_prices, key=lambda s: abs(s - spot))
            if strike_prices and spot > 0
            else None
        )
        row = next(
            (
                r
                for r in recs
                if abs(_fnum(r.get("strikePrice")) - k) < 0.01
            ),
            None,
        )
        if row is None:
            nearby = sorted(strike_prices, key=lambda s: abs(s - k))[:8]
            return {
                "ok": False,
                "error": f"Strike {k:g} not in chain",
                "symbol": sym,
                "expiry": use,
                "spot": spot or None,
                "nearby_strikes": nearby,
            }

        legs: dict[str, Any] = {}
        if side_u in ("CE", "BOTH"):
            ce = _leg_from_opt(row.get("CE"), k, spot, "CE", atm)
            if ce:
                legs["CE"] = ce
        if side_u in ("PE", "BOTH"):
            pe = _leg_from_opt(row.get("PE"), k, spot, "PE", atm)
            if pe:
                legs["PE"] = pe
        if not legs:
            return {
                "ok": False,
                "error": f"No {side_u} quote at strike {k:g}",
                "symbol": sym,
                "expiry": use,
                "spot": spot or None,
            }

        primary = legs.get("CE") or legs.get("PE")
        out: dict[str, Any] = {
            "ok": True,
            "symbol": sym,
            "underlying_type": chain_type,
            "expiry": use,
            "strike": k,
            "side": side_u,
            "spot": round(spot, 2) if spot else None,
            "atm_strike": atm,
            "chain_timestamp": (data.get("records") or {}).get("timestamp"),
            "fetched_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "legs": legs,
            "summary": {
                "ltp": (primary or {}).get("ltp"),
                "domination_label": (primary or {}).get("domination_label"),
                "flow_label": (primary or {}).get("flow_label"),
            },
            "expiries": list(info.get("expiryDates") or [])[:12],
        }
        if parsed_query:
            out["query"] = parsed_query.get("query")
            out["parsed"] = {
                "symbol": sym,
                "strike": k,
                "side": side_u,
                "expiry": use,
            }
        return out
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "403" in msg or "Forbidden" in msg or "Access Denied" in msg:
            msg = (
                f"{msg} — NSE blocked this cloud IP. Use local "
                "http://127.0.0.1:8765/ for live strike checks."
            )
        return {"ok": False, "error": msg, "symbol": sym}


def main() -> int:
    ap = argparse.ArgumentParser(description="NSE option-chain OI for current strike ± N (default ±3)")
    ap.add_argument("--expiry", default=None, help="NSE expiry dd-Mon-yyyy")
    ap.add_argument("--range", type=int, choices=[3, 5, 10], default=3, help="Centre ± N strikes (default 3 → 7 rows)")
    ap.add_argument("--strike", type=int, default=None, help="Centre strike (default = ATM from spot)")
    ap.add_argument("--step", type=int, default=DEFAULT_STEP, help="Strike interval (NIFTY=50)")
    ap.add_argument("--max-stale", type=int, default=DEFAULT_STALE, help="Seconds before freshness=stale")
    ap.add_argument("--watch", type=int, default=0, help="Poll every N seconds (min 60). 0 = once")
    ap.add_argument("--check-symbol", default=None, help="Ad-hoc strike check symbol (e.g. HDFCBANK)")
    ap.add_argument("--check-strike", type=float, default=None, help="Ad-hoc strike price")
    ap.add_argument("--check-side", default="BOTH", help="CE, PE, or BOTH")
    args = ap.parse_args()

    if args.check_symbol is not None and args.check_strike is not None:
        out = check_option_strike(
            args.check_symbol, args.check_strike, args.check_side, args.expiry
        )
        print(json.dumps(out, indent=2, default=str))
        return 0 if out.get("ok") else 1

    watch = int(args.watch)
    if watch and watch < 60:
        print("Refusing watch < 60s (NSE rate / Akamai). Use 180 for 3m cadence.", file=sys.stderr)
        return 2

    while True:
        payload = fetch_once(args.expiry, args.range, args.step, args.max_stale, args.strike)
        print_summary(payload)
        if not watch:
            return 0 if payload.get("status") != "error" else 1
        print(f"Sleeping {watch}s…\n")
        time.sleep(watch)


if __name__ == "__main__":
    raise SystemExit(main())
