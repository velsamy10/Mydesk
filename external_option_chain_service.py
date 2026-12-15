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
    {
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "NIFTYNXT50",
        "NIFTYFPI",
        "SENSEX",
        "BANKEX",
    }
)
# Default half-band for index strike-check → centre ± N listed strikes
INDEX_BAND_RANGE = 5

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
    "nifty50": "NIFTY",
    "banknifty": "BANKNIFTY",
    "bnifty": "BANKNIFTY",
    "bn": "BANKNIFTY",
    "finnifty": "FINNIFTY",
    "midcpnifty": "MIDCPNIFTY",
    "midcapnifty": "MIDCPNIFTY",
    "midcap": "MIDCPNIFTY",
    "sensex": "SENSEX",
    "bankex": "BANKEX",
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
    "swiggy": "SWIGGY",
    "zomato": "ETERNAL",
    "eternal": "ETERNAL",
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

    band_range: int | None = None
    m_band = re.search(r"\b(?:±\s*)?(\d{1,2})\s*strikes?\b", low)
    if m_band:
        band_range = max(1, min(10, int(m_band.group(1))))
        low = (low[: m_band.start()] + " " + low[m_band.end() :]).strip()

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
        "band_range": band_range,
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


# Index names for NSE allIndices / equity-stockIndices lookup
_INDEX_QUOTE_NAME: dict[str, str] = {
    "NIFTY": "NIFTY 50",
    "BANKNIFTY": "NIFTY BANK",
    "FINNIFTY": "NIFTY FINANCIAL SERVICES",
    "MIDCPNIFTY": "NIFTY MIDSELECT",
    "NIFTYNXT50": "NIFTY NEXT 50",
}


def fetch_underlying_session(
    opener: urllib.request.OpenerDirector,
    symbol: str,
    chain_type: str,
) -> dict[str, Any]:
    """
    Best-effort day session (open/high/low/prev) for price-action scoring.
    Soft-fails to {} so strike check still works if quote API blocks.
    """
    sym = (symbol or "").strip().upper()
    try:
        if chain_type == "Indices":
            name = _INDEX_QUOTE_NAME.get(sym, sym)
            # Warm indices page then quote
            try:
                warm = urllib.request.Request(
                    f"{BASE}/market-data/live-market-indices",
                    headers=_nse_headers("text/html", BASE + "/"),
                    method="GET",
                )
                opener.open(warm, timeout=12).read(256)
            except Exception:  # noqa: BLE001
                pass
            url = f"{BASE}/api/equity-stockIndices?index={urllib.parse.quote(name)}"
            data = _get_json(opener, url)
            rows = data.get("data") or []
            hit = next(
                (
                    r
                    for r in rows
                    if str(r.get("index") or r.get("indexSymbol") or "").upper()
                    in (name.upper(), sym, sym.replace("NIFTY", "NIFTY "))
                ),
                rows[0] if rows else None,
            )
            if not isinstance(hit, dict):
                return {}
            last = _fnum(hit.get("last") or hit.get("lastPrice"))
            prev = _fnum(hit.get("previousClose") or hit.get("previousclose"))
            high = _fnum(hit.get("high") or hit.get("dayHigh"))
            low = _fnum(hit.get("low") or hit.get("dayLow"))
            open_px = _fnum(hit.get("open") or hit.get("openPrice"))
            chg = _fnum(hit.get("variation") or hit.get("change"))
            chg_pct = _fnum(hit.get("percentChange") or hit.get("pChange"))
            if prev > 0 and last > 0 and abs(chg) < 1e-9:
                chg = round(last - prev, 2)
            if prev > 0 and last > 0 and abs(chg_pct) < 1e-9:
                chg_pct = round((last - prev) / prev * 100.0, 2)
            return {
                "source": "index",
                "last": round(last, 2) if last else None,
                "open": round(open_px, 2) if open_px else None,
                "day_high": round(high, 2) if high else None,
                "day_low": round(low, 2) if low else None,
                "prev_close": round(prev, 2) if prev else None,
                "change": round(chg, 2) if chg else None,
                "change_pct": round(chg_pct, 2) if chg_pct else None,
            }

        # Equity: warm quote page (Akamai often needs this before /api/quote-equity)
        try:
            warm = urllib.request.Request(
                f"{BASE}/get-quotes/equity?symbol={urllib.parse.quote(sym)}",
                headers=_nse_headers(
                    "text/html",
                    f"{BASE}/get-quotes/equity?symbol={urllib.parse.quote(sym)}",
                ),
                method="GET",
            )
            opener.open(warm, timeout=12).read(256)
        except Exception:  # noqa: BLE001
            pass
        url = f"{BASE}/api/quote-equity?symbol={urllib.parse.quote(sym)}"
        data = _get_json(opener, url)
        price = data.get("priceInfo") or {}
        ih = price.get("intraDayHighLow") or {}
        last = _fnum(price.get("lastPrice"))
        prev = _fnum(price.get("previousClose") or price.get("close"))
        high = _fnum(ih.get("max") or price.get("intraDayHigh") or price.get("high"))
        low = _fnum(ih.get("min") or price.get("intraDayLow") or price.get("low"))
        open_px = _fnum(price.get("open") or price.get("openPrice"))
        chg = _fnum(price.get("change"))
        chg_pct = _fnum(price.get("pChange"))
        if not last and not high and not prev:
            return {}
        return {
            "source": "equity",
            "last": round(last, 2) if last else None,
            "open": round(open_px, 2) if open_px else None,
            "day_high": round(high, 2) if high else None,
            "day_low": round(low, 2) if low else None,
            "prev_close": round(prev, 2) if prev else None,
            "change": round(chg, 2) if chg else None,
            "change_pct": round(chg_pct, 2) if chg_pct else None,
        }
    except Exception:  # noqa: BLE001
        return {}


def _buyer_flow_points(code: str) -> int:
    """Points for an option BUYER of that same side."""
    return {
        "long_buildup": 3,
        "short_covering": 2,
        "flat": 0,
        "unknown": 0,
        "long_unwinding": -2,
        "writing": -3,
    }.get(code or "", 0)


def _reach_band(dist_pct: float, is_index: bool) -> str:
    """How reachable the strike is for this expiry from spot (% absolute)."""
    ad = abs(dist_pct)
    if is_index:
        if ad <= 0.45:
            return "atm_zone"
        if ad <= 0.90:
            return "reachable"
        if ad <= 1.60:
            return "stretch"
        return "lottery"
    if ad <= 2.0:
        return "atm_zone"
    if ad <= 4.0:
        return "reachable"
    if ad <= 7.0:
        return "stretch"
    return "lottery"


def assess_strike_setup(
    *,
    symbol: str,
    spot: float,
    strike: float,
    atm: float | None,
    legs: dict[str, Any],
    side: str,
    chain_type: str,
    session: dict[str, Any] | None = None,
    band_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Combine price action, breakout distance (points), OI flow, and L1 domination
    into a buyer-facing setup verdict for the queried strike.
    """
    is_index = chain_type == "Indices"
    sess = session or {}
    day_high = _fnum(sess.get("day_high")) or None
    day_low = _fnum(sess.get("day_low")) or None
    prev_close = _fnum(sess.get("prev_close")) or None
    day_chg_pct = sess.get("change_pct")
    if day_chg_pct is None and prev_close and prev_close > 0 and spot > 0:
        day_chg_pct = round((spot - prev_close) / prev_close * 100.0, 2)

    pts_to_strike = round(float(strike) - float(spot), 2) if spot > 0 else None
    pct_to_strike = (
        round(pts_to_strike / spot * 100.0, 2)
        if spot > 0 and pts_to_strike is not None
        else None
    )
    # Overall label (CE-oriented distance spot→strike); per-side reach computed below
    reach_overall = (
        _reach_band(pct_to_strike or 99.0, is_index) if pct_to_strike is not None else "unknown"
    )

    # Near day extremes → breakout / breakdown readiness
    near_high = False
    near_low = False
    pts_from_high = None
    pts_from_low = None
    if spot > 0 and day_high and day_high > 0:
        pts_from_high = round(day_high - spot, 2)
        near_high = spot >= day_high * 0.997 or pts_from_high <= max(spot * 0.0025, 2.0)
    if spot > 0 and day_low and day_low > 0:
        pts_from_low = round(spot - day_low, 2)
        near_low = spot <= day_low * 1.003 or pts_from_low <= max(spot * 0.0025, 2.0)

    ce = legs.get("CE")
    pe = legs.get("PE")

    def _side_reach(which: str, mny: str) -> str:
        """Reach for buyers of this side — ITM/ATM are not lotteries."""
        if mny in ("ITM", "ATM"):
            return "atm_zone"
        # OTM distance as % of spot
        if which == "CE":
            otm_pct = max(0.0, float(strike) - float(spot)) / spot * 100.0 if spot else 99.0
        else:
            otm_pct = max(0.0, float(spot) - float(strike)) / spot * 100.0 if spot else 99.0
        return _reach_band(otm_pct, is_index)

    def _side_pack(leg: dict[str, Any] | None, which: str) -> dict[str, Any]:
        if not leg:
            return {
                "present": False,
                "score": 0,
                "grade": "n/a",
                "points_needed": None,
                "breakout_ready": False,
                "checks": [],
                "notes": [],
            }
        flow_code = ((leg.get("flow") or {}).get("code")) or "unknown"
        flow_pts = _buyer_flow_points(flow_code)
        dom = leg.get("domination") or {}
        dom_side = dom.get("side") or "none"
        # Bid-heavy = resting buyers / easier fill for buyer; ask-heavy = chasing
        if dom_side == "bid":
            dom_pts = 1
        elif dom_side == "ask":
            dom_pts = -1
        else:
            dom_pts = 0
        mny = leg.get("moneyness") or "—"
        reach = _side_reach(which, mny)
        if mny == "ATM":
            mny_pts = 2
        elif mny == "ITM":
            mny_pts = 1
        else:
            # OTM depth from reach band
            mny_pts = {"atm_zone": 2, "reachable": 1, "stretch": -1, "lottery": -3}.get(
                reach, -1
            )
        liq = leg.get("liquidity") or "unknown"
        liq_pts = {"ok": 1, "thin": 0, "poor": -2, "unknown": 0}.get(liq, 0)

        if which == "CE":
            # Points spot must rise to tag / reclaim strike
            points_needed = max(0.0, float(strike) - float(spot)) if spot else None
            pct_needed = (
                round(points_needed / spot * 100.0, 2)
                if spot and points_needed is not None
                else None
            )
            pa_pts = 0
            if day_chg_pct is not None:
                if day_chg_pct > 0.4:
                    pa_pts += 1
                elif day_chg_pct < -0.4:
                    pa_pts -= 1
            if near_high:
                pa_pts += 2
            elif day_high and pts_from_high is not None and pts_from_high > max(spot * 0.01, 5):
                pa_pts -= 1  # failed to hold highs
            # Breakout ready: bullish day + near high + strike not lottery
            breakout_ready = bool(
                (day_chg_pct or 0) > 0
                and near_high
                and reach in ("atm_zone", "reachable")
                and flow_pts >= 0
            )
            if mny == "ITM" and (day_chg_pct or 0) > 0 and flow_pts > 0:
                breakout_ready = True
            trigger = float(day_high) if day_high else float(strike)
            trigger_note = (
                f"CE breakout: hold above day high {day_high:g}"
                if day_high
                else f"CE: reclaim / hold above {strike:g}"
            )
        else:
            points_needed = max(0.0, float(spot) - float(strike)) if spot else None
            pct_needed = (
                round(points_needed / spot * 100.0, 2)
                if spot and points_needed is not None
                else None
            )
            pa_pts = 0
            if day_chg_pct is not None:
                if day_chg_pct < -0.4:
                    pa_pts += 1
                elif day_chg_pct > 0.4:
                    pa_pts -= 1
            if near_low:
                pa_pts += 2
            elif day_low and pts_from_low is not None and pts_from_low > max(spot * 0.01, 5):
                pa_pts -= 1
            breakout_ready = bool(
                (day_chg_pct or 0) < 0
                and near_low
                and reach in ("atm_zone", "reachable")
                and flow_pts >= 0
            )
            if mny == "ITM" and (day_chg_pct or 0) < 0 and flow_pts > 0:
                breakout_ready = True
            trigger = float(day_low) if day_low else float(strike)
            trigger_note = (
                f"PE breakdown: lose day low {day_low:g}"
                if day_low
                else f"PE: break / hold below {strike:g}"
            )

        reach_pts = {"atm_zone": 2, "reachable": 1, "stretch": -1, "lottery": -3, "unknown": 0}.get(
            reach, 0
        )
        score = flow_pts + dom_pts + mny_pts + liq_pts + pa_pts + reach_pts
        if breakout_ready:
            score += 2

        # Neighbor OI wall (selected strike CE OI large → resistance for CE buyers)
        wall_note = None
        if band_rows:
            try:
                centre_row = next(
                    (
                        r
                        for r in band_rows
                        if abs(float(r.get("strike") or 0) - float(strike)) < 0.01
                    ),
                    None,
                )
                if centre_row:
                    if which == "CE":
                        ce_ois = [int(r.get("ce_oi") or 0) for r in band_rows]
                        if ce_ois and int(centre_row.get("ce_oi") or 0) >= max(ce_ois) and max(ce_ois) > 0:
                            score -= 1
                            wall_note = f"{strike:g} CE is local OI wall (resistance)"
                    else:
                        pe_ois = [int(r.get("pe_oi") or 0) for r in band_rows]
                        if pe_ois and int(centre_row.get("pe_oi") or 0) >= max(pe_ois) and max(pe_ois) > 0:
                            score -= 1
                            wall_note = f"{strike:g} PE is local OI wall (support)"
            except Exception:  # noqa: BLE001
                pass

        if score >= 7:
            grade = "strong"
        elif score >= 3:
            grade = "ok"
        elif score >= 0:
            grade = "weak"
        else:
            grade = "avoid"

        checks = [
            {
                "ok": flow_pts > 0,
                "text": f"OI flow: {leg.get('flow_label') or flow_code} ({(leg.get('flow') or {}).get('detail') or '—'})",
            },
            {
                "ok": dom_pts >= 0 and dom_side != "ask",
                "text": f"L1 book: {dom.get('label') or '—'}"
                + (f" ({dom.get('ratio')}×)" if dom.get("ratio") is not None else "")
                + (" — bid helps buyer entry" if dom_side == "bid" else "")
                + (" — ask = chasing" if dom_side == "ask" else ""),
            },
            {
                "ok": reach in ("atm_zone", "reachable"),
                "text": (
                    f"Distance: {points_needed:g} pts"
                    + (f" ({pct_needed}%)" if pct_needed is not None else "")
                    + f" · {reach} · {mny}"
                    if points_needed is not None
                    else f"Distance: {reach} · {mny}"
                ),
            },
            {
                "ok": liq in ("ok", "thin"),
                "text": f"Liquidity: {liq}"
                + (
                    f" · spread {leg.get('spread')} ({leg.get('spread_pct')}%)"
                    if leg.get("spread") is not None
                    else ""
                ),
            },
            {
                "ok": breakout_ready,
                "text": trigger_note
                + (
                    f" · now {pts_from_high:g} pts under high"
                    if which == "CE" and pts_from_high is not None
                    else ""
                )
                + (
                    f" · now {pts_from_low:g} pts above low"
                    if which == "PE" and pts_from_low is not None
                    else ""
                ),
            },
        ]
        notes = [
            f"Moneyness {mny}",
            f"Score {score}/12 ({grade})",
        ]
        if wall_note:
            notes.append(wall_note)
        if leg.get("order_prefer"):
            notes.append(
                f"Order: {leg.get('order_prefer')} · BAG {leg.get('bag')} / FAG {leg.get('fag')}"
            )

        return {
            "present": True,
            "score": score,
            "grade": grade,
            "moneyness": mny,
            "reach": reach,
            "points_needed": round(points_needed, 2) if points_needed is not None else None,
            "pct_needed": pct_needed,
            "breakout_ready": breakout_ready,
            "trigger": round(trigger, 2) if trigger else None,
            "trigger_note": trigger_note,
            "flow_code": flow_code,
            "flow_label": leg.get("flow_label"),
            "domination_side": dom_side,
            "domination_label": dom.get("label"),
            "liquidity": liq,
            "checks": checks,
            "notes": notes,
        }

    ce_pack = _side_pack(ce, "CE")
    pe_pack = _side_pack(pe, "PE")

    # Pick lean for buyer
    side_u = (side or "BOTH").upper()
    lean = "WAIT"
    lean_side = None
    headline = "No clear buyer setup — wait."
    if side_u == "CE":
        lean_side = "CE"
        if ce_pack["grade"] in ("strong", "ok") and ce_pack["score"] >= 3:
            lean = "BUY_CE"
        elif ce_pack["grade"] == "avoid" or ce_pack["score"] < 0:
            lean = "AVOID_CE"
        else:
            lean = "WAIT"
    elif side_u == "PE":
        lean_side = "PE"
        if pe_pack["grade"] in ("strong", "ok") and pe_pack["score"] >= 3:
            lean = "BUY_PE"
        elif pe_pack["grade"] == "avoid" or pe_pack["score"] < 0:
            lean = "AVOID_PE"
        else:
            lean = "WAIT"
    else:
        # BOTH — compare scores
        cs, ps = ce_pack["score"], pe_pack["score"]
        if cs >= 3 and cs >= ps + 2 and ce_pack["grade"] != "avoid":
            lean, lean_side = "BUY_CE", "CE"
        elif ps >= 3 and ps >= cs + 2 and pe_pack["grade"] != "avoid":
            lean, lean_side = "BUY_PE", "PE"
        elif cs >= 3 and ps >= 3 and abs(cs - ps) <= 1:
            lean, lean_side = "WAIT", None
        elif max(cs, ps) < 1:
            lean, lean_side = "WAIT", None
        elif cs > ps:
            lean, lean_side = ("BUY_CE" if cs >= 3 else "WAIT"), "CE"
        else:
            lean, lean_side = ("BUY_PE" if ps >= 3 else "WAIT"), "PE"

    pack = ce_pack if lean_side == "CE" else pe_pack if lean_side == "PE" else None
    if lean.startswith("BUY") and pack:
        ready = " · breakout ready" if pack.get("breakout_ready") else ""
        pts = pack.get("points_needed")
        pts_bit = f" · {pts:g} pts to strike" if pts is not None else ""
        headline = (
            f"{lean.replace('_', ' ')} ({pack.get('grade')}){ready}{pts_bit} · "
            f"{pack.get('flow_label') or '—'} · {pack.get('domination_label') or '—'}"
        )
    elif lean.startswith("AVOID") and pack:
        headline = (
            f"{lean.replace('_', ' ')} — {pack.get('grade')} setup "
            f"({pack.get('reach')}, {pack.get('flow_label') or '—'})"
        )
    elif pack:
        headline = (
            f"WAIT on {lean_side} — score {pack.get('score')} ({pack.get('grade')}) · "
            f"{pack.get('reach')} · {pack.get('flow_label') or '—'}"
        )
    else:
        headline = (
            f"WAIT — CE score {ce_pack['score']} / PE score {pe_pack['score']} · "
            f"spot {spot:g} vs strike {strike:g}"
        )

    tips: list[str] = []
    if lean_side == "CE" and ce_pack.get("points_needed") is not None:
        tips.append(
            f"Underlying needs +{ce_pack['points_needed']:g} pts "
            f"({ce_pack.get('pct_needed')}%) to tag {strike:g}"
        )
    if lean_side == "PE" and pe_pack.get("points_needed") is not None:
        tips.append(
            f"Underlying needs −{pe_pack['points_needed']:g} pts "
            f"({pe_pack.get('pct_needed')}%) to tag {strike:g}"
        )
    if day_high:
        tips.append(f"Day high {day_high:g}" + (f" (−{pts_from_high:g} pts)" if pts_from_high is not None else ""))
    if day_low:
        tips.append(f"Day low {day_low:g}" + (f" (+{pts_from_low:g} pts)" if pts_from_low is not None else ""))
    if not day_high and not day_low:
        tips.append("Day H/L unavailable from NSE quote — breakout check uses strike level only")
    if (ce_pack.get("reach") == "lottery") or (pe_pack.get("reach") == "lottery" and pe_pack.get("moneyness") == "OTM"):
        tips.append("OTM strike is lottery distance — prefer ATM / nearer strike for buyers")

    price_action = {
        "spot": round(spot, 2) if spot else None,
        "strike": float(strike),
        "atm_strike": atm,
        "points_to_strike": pts_to_strike,
        "pct_to_strike": pct_to_strike,
        "reach": reach_overall,
        "day_high": day_high,
        "day_low": day_low,
        "prev_close": prev_close,
        "day_change_pct": day_chg_pct,
        "near_day_high": near_high,
        "near_day_low": near_low,
        "points_from_high": pts_from_high,
        "points_from_low": pts_from_low,
        "session": {k: sess.get(k) for k in ("open", "last", "source") if sess.get(k) is not None},
    }

    # Trend from session + CE/PE buyer scores
    trend = "Sideways"
    trend_detail = "No clear directional edge"
    chg = float(day_chg_pct) if day_chg_pct is not None else None
    cs, ps = int(ce_pack.get("score") or 0), int(pe_pack.get("score") or 0)
    if chg is not None and chg >= 0.6:
        trend = "Bullish"
        trend_detail = f"Day +{chg:.2f}%"
        if near_high:
            trend_detail += " · near day high (breakout bias)"
    elif chg is not None and chg <= -0.6:
        trend = "Bearish"
        trend_detail = f"Day {chg:.2f}%"
        if near_low:
            trend_detail += " · near day low (breakdown bias)"
    elif near_high and (chg or 0) > 0:
        trend = "Bullish"
        trend_detail = "Holding near day high"
    elif near_low and (chg or 0) < 0:
        trend = "Bearish"
        trend_detail = "Pressing near day low"
    elif cs >= ps + 3 and cs >= 2:
        trend = "Bullish"
        trend_detail = f"CE tape stronger (CE {cs} vs PE {ps})"
    elif ps >= cs + 3 and ps >= 2:
        trend = "Bearish"
        trend_detail = f"PE tape stronger (PE {ps} vs CE {cs})"
    elif chg is not None:
        trend = "Sideways"
        trend_detail = f"Day {chg:+.2f}% · range-bound"
    else:
        trend = "Sideways"
        trend_detail = f"CE {cs} / PE {ps} · wait for clearer move"

    # Align call with trend when BOTH and wait-ish: soft nudge only in reasons
    if lean == "BUY_CE":
        call_txt = "BUY CE"
    elif lean == "BUY_PE":
        call_txt = "BUY PE"
    elif lean.startswith("AVOID"):
        call_txt = "WAIT"
    else:
        call_txt = "WAIT"

    # Strength
    if pack and lean.startswith("BUY"):
        if pack.get("grade") == "strong" or (pack.get("score") or 0) >= 7:
            strength = "Strong"
        elif pack.get("grade") == "ok" or (pack.get("score") or 0) >= 3:
            strength = "Mild"
        else:
            strength = "Weak"
    elif call_txt == "WAIT":
        strength = "Idle" if max(cs, ps) < 1 else "Cautious"
    else:
        strength = "Cautious"

    # Soft override: strong trend + opposing weak lottery wait → still WAIT but note conflict
    reasons: list[str] = []
    reasons.append(f"Trend: {trend} — {trend_detail}")
    pa_bits = []
    if spot:
        pa_bits.append(f"Spot {spot:g}")
    if pts_to_strike is not None:
        pa_bits.append(
            f"strike {strike:g} ({pts_to_strike:+g} pts / {pct_to_strike}%)"
        )
    if day_high is not None or day_low is not None:
        pa_bits.append(
            f"H {day_high if day_high is not None else '—'} / L {day_low if day_low is not None else '—'}"
        )
    if chg is not None:
        pa_bits.append(f"day {chg:+.2f}%")
    if pa_bits:
        reasons.append("Price action: " + " · ".join(pa_bits))
    if pack and pack.get("present"):
        reasons.append(
            f"{lean_side} setup score {pack.get('score')} ({pack.get('grade')})"
            + (" · breakout ready" if pack.get("breakout_ready") else "")
        )
        if pack.get("flow_label"):
            reasons.append(f"OI: {pack.get('flow_label')}")
        if pack.get("domination_label"):
            reasons.append(f"Book: {pack.get('domination_label')}")
        if pack.get("points_needed") is not None:
            reasons.append(f"Points to strike: {pack.get('points_needed'):g}")
    else:
        reasons.append(f"CE score {cs} · PE score {ps} — no clear buy side")
    if trend == "Bullish" and call_txt == "BUY PE":
        reasons.append("Caution: bearish call vs bullish trend — size down / wait confirm")
    if trend == "Bearish" and call_txt == "BUY CE":
        reasons.append("Caution: bullish call vs bearish trend — size down / wait confirm")
    if trend == "Bullish" and call_txt == "WAIT" and cs >= 2:
        reasons.append("Bullish trend but CE setup not strong enough yet")
    if trend == "Bearish" and call_txt == "WAIT" and ps >= 2:
        reasons.append("Bearish trend but PE setup not strong enough yet")

    call = {
        "call": call_txt,
        "lean": lean,
        "lean_side": lean_side,
        "strength": strength,
        "score": (pack.get("score") if pack else max(cs, ps)),
        "ce_score": cs,
        "pe_score": ps,
        "trend": trend,
        "trend_detail": trend_detail,
        "headline": headline,
        "price_action_summary": " · ".join(pa_bits) if pa_bits else "—",
        "reasons": reasons,
    }

    return {
        "lean": lean,
        "lean_side": lean_side,
        "headline": headline,
        "call": call,
        "trend": trend,
        "trend_detail": trend_detail,
        "price_action": price_action,
        "CE": ce_pack,
        "PE": pe_pack,
        "tips": tips,
        "buyer_note": (
            "Scores favour option BUYERS. Bid domination helps entry; "
            "ask domination = chasing. Writing / long unwinding hurt buyers."
        ),
    }


def _approx_delta(side: str, moneyness: str) -> float:
    """Rough delta for premium-risk display (not a pricing model)."""
    m = (moneyness or "").upper()
    if m == "ATM":
        mag = 0.50
    elif m == "ITM":
        mag = 0.65
    else:
        mag = 0.35
    return mag if side == "CE" else -mag


def build_strike_domination(legs: dict[str, Any]) -> dict[str, Any]:
    """Summarise near-touch L1 bid/ask domination for CE/PE legs."""
    def _pack(leg: dict[str, Any] | None) -> dict[str, Any] | None:
        if not leg:
            return None
        dom = leg.get("domination") or {}
        return {
            "side": dom.get("side") or "none",
            "label": dom.get("label") or leg.get("domination_label") or "—",
            "ratio": dom.get("ratio"),
            "bid": leg.get("bid"),
            "ask": leg.get("ask"),
            "bid_qty": leg.get("bid_qty"),
            "ask_qty": leg.get("ask_qty"),
            "near_touch": leg.get("near_touch"),
            "spread": leg.get("spread"),
            "spread_pct": leg.get("spread_pct"),
            "liquidity": leg.get("liquidity"),
            "order_prefer": leg.get("order_prefer"),
            "bag": leg.get("bag"),
            "fag": leg.get("fag"),
            "order_block": leg.get("order_block"),
        }

    ce = _pack(legs.get("CE"))
    pe = _pack(legs.get("PE"))
    # Buyer book bias: bid-heavy CE / ask-heavy PE lean CE; inverse lean PE
    score = 0
    bits: list[str] = []
    if ce:
        if ce["side"] == "bid":
            score += 1
            bits.append("CE bid-heavy (easier CE buy)")
        elif ce["side"] == "ask":
            score -= 1
            bits.append("CE ask-heavy (chasing CE)")
        else:
            bits.append(f"CE {ce['label']}")
    if pe:
        if pe["side"] == "bid":
            score -= 1
            bits.append("PE bid-heavy (easier PE buy)")
        elif pe["side"] == "ask":
            score += 1
            bits.append("PE ask-heavy (chasing PE / helps CE lean)")
        else:
            bits.append(f"PE {pe['label']}")

    if score >= 1:
        bias, bias_side = "Lean CE book", "CE"
    elif score <= -1:
        bias, bias_side = "Lean PE book", "PE"
    else:
        bias, bias_side = "Balanced / mixed book", None

    return {
        "bias": bias,
        "bias_side": bias_side,
        "score": score,
        "CE": ce,
        "PE": pe,
        "bits": bits,
        "note": (
            "Near-touch L1 only (far/parked quotes skipped). "
            "Bid dominates = resting size on bid — easier buyer fill. "
            "Ask dominates = chasing the offer."
        ),
    }


def build_strike_premium_risk(
    legs: dict[str, Any],
    spot: float,
    strike: float,
    chain_type: str,
) -> dict[str, Any]:
    """
    Premium snapshot + rough spot-move P&L for the checked strike.
    Index move = 50 pts; stock move ≈ 1% of spot (min 1).
    """
    is_index = chain_type == "Indices"
    if is_index:
        spot_move = 50.0
        move_label = "spot ±50"
    else:
        spot_move = max(1.0, round(float(spot) * 0.01, 1)) if spot else 1.0
        move_label = f"spot ±{spot_move:g} (~1%)"

    out_legs: dict[str, Any] = {}
    for side in ("CE", "PE"):
        leg = legs.get(side)
        if not leg:
            continue
        mny = leg.get("moneyness") or "—"
        delta = _approx_delta(side, str(mny))
        ltp = leg.get("ltp")
        ltp_chg = leg.get("ltp_chg")
        out_legs[side] = {
            "ltp": ltp,
            "ltp_chg": ltp_chg,
            "iv": leg.get("iv"),
            "moneyness": mny,
            "approx_delta": delta,
            "est_pnl_spot_up": round(delta * spot_move, 2),
            "est_pnl_spot_down": round(delta * -spot_move, 2),
            "intrinsic": leg.get("intrinsic"),
            "extrinsic": leg.get("extrinsic"),
        }

    return {
        "strike": float(strike),
        "spot": round(spot, 2) if spot else None,
        "spot_move": spot_move,
        "move_label": move_label,
        "legs": out_legs,
        "note": (
            f"Rough Δ from moneyness (ATM≈0.5). {move_label} estimate only — "
            "real P&L also moves with IV (vega) and time (theta). Prefer BAG fills."
        ),
    }


def build_listed_strike_band(
    recs: list[dict[str, Any]],
    centre: float,
    half_width: int = INDEX_BAND_RANGE,
    spot: float = 0.0,
    atm: float | None = None,
) -> list[dict[str, Any]]:
    """
    Build OI rows for centre ± half_width using *listed* strikes (not step math).
    Includes near-touch L1 bid/ask domination per CE/PE leg.
    """
    by_k: dict[float, dict[str, Any]] = {}
    spot_f = float(spot or 0)
    for r in recs:
        ks = r.get("strikePrice")
        if ks is None:
            continue
        kf = float(ks)
        ce = r.get("CE") or {}
        pe = r.get("PE") or {}
        ce_q = extract_side_quote(ce, kf, spot_f, "CE", atm) if isinstance(ce, dict) and ce else {}
        pe_q = extract_side_quote(pe, kf, spot_f, "PE", atm) if isinstance(pe, dict) and pe else {}
        ce_dom = ce_q.get("domination") or {}
        pe_dom = pe_q.get("domination") or {}
        by_k[kf] = {
            "strike": kf,
            "ce_oi": _inum(ce.get("openInterest")),
            "pe_oi": _inum(pe.get("openInterest")),
            "ce_chg_day": _inum(ce.get("changeinOpenInterest")),
            "pe_chg_day": _inum(pe.get("changeinOpenInterest")),
            "ce_ltp": _fnum(ce.get("lastPrice")),
            "pe_ltp": _fnum(pe.get("lastPrice")),
            "ce_chg_snap": None,
            "pe_chg_snap": None,
            "ce_dom_side": ce_dom.get("side") or "none",
            "ce_dom_label": ce_dom.get("label") or "—",
            "ce_dom_ratio": ce_dom.get("ratio"),
            "ce_bid_qty": ce_q.get("bid_qty"),
            "ce_ask_qty": ce_q.get("ask_qty"),
            "pe_dom_side": pe_dom.get("side") or "none",
            "pe_dom_label": pe_dom.get("label") or "—",
            "pe_dom_ratio": pe_dom.get("ratio"),
            "pe_bid_qty": pe_q.get("bid_qty"),
            "pe_ask_qty": pe_q.get("ask_qty"),
        }
    if not by_k:
        return []
    ordered = sorted(by_k.keys())
    # nearest listed strike to requested centre
    centre_k = min(ordered, key=lambda s: abs(s - float(centre)))
    idx = ordered.index(centre_k)
    lo = max(0, idx - int(half_width))
    hi = min(len(ordered), idx + int(half_width) + 1)
    return [by_k[s] for s in ordered[lo:hi]]


def check_option_strike(
    symbol: str | None = None,
    strike: float | int | None = None,
    side: str = "BOTH",
    expiry: str | None = None,
    query: str | None = None,
    band_range: int | None = None,
) -> dict[str, Any]:
    """
    Live NSE L1 check for one equity/index option strike.
    Pass structured fields, or a free-text `query` like "hdfc dec 870".
    For index symbols, also returns a ±band_range listed-strike OI band.
    """
    parsed_query: dict[str, Any] | None = None
    month_hint: int | None = None
    day_hint: int | None = None
    year_hint: int | None = None
    band_n = INDEX_BAND_RANGE if band_range is None else int(band_range)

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
        if parsed_query.get("band_range") is not None:
            band_n = int(parsed_query["band_range"])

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
        # Session quote for price-action / breakout points (soft-fail)
        session = fetch_underlying_session(opener, sym, chain_type)

        # Same OI band for index and stock (default ±INDEX_BAND_RANGE)
        centre = float(k) if k else float(atm or 0)
        use_band_n = band_n if band_n else INDEX_BAND_RANGE
        band_rows = build_listed_strike_band(
            recs, centre, use_band_n, spot=float(spot or 0), atm=atm
        )

        setup = assess_strike_setup(
            symbol=sym,
            spot=float(spot or 0),
            strike=float(k),
            atm=atm,
            legs=legs,
            side=side_u,
            chain_type=chain_type,
            session=session,
            band_rows=band_rows,
        )
        domination = build_strike_domination(legs)
        premium = build_strike_premium_risk(legs, float(spot or 0), float(k), chain_type)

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
            "session": session or None,
            "setup": setup,
            "call": setup.get("call"),
            "domination": domination,
            "premium": premium,
            "summary": {
                "ltp": (primary or {}).get("ltp"),
                "domination_label": (primary or {}).get("domination_label"),
                "flow_label": (primary or {}).get("flow_label"),
                "lean": setup.get("lean"),
                "headline": setup.get("headline"),
                "book_bias": domination.get("bias"),
                "call": (setup.get("call") or {}).get("call"),
                "trend": (setup.get("call") or {}).get("trend"),
            },
            "expiries": list(info.get("expiryDates") or [])[:12],
        }
        if band_rows:
            out["band"] = {
                "symbol": sym,
                "expiry": use,
                "spot": round(spot, 2) if spot else None,
                "atm_strike": atm,
                "centre_strike": centre,
                "strike_range": use_band_n,
                "strikes": band_rows,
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
