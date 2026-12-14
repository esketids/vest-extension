#!/usr/bin/env python3
"""Multi-leg thematic basket backtester & Monte Carlo eval-pass simulator for Vest Markets."""

import argparse
import csv
import datetime as dt
import math
from pathlib import Path
import random
import statistics
import sys
from typing import Any

import backtester as bt

RESEARCH_DIR = Path(__file__).resolve().parent
ALL_CSV = RESEARCH_DIR / "vest_markets_all.csv"
FAV_CSV = RESEARCH_DIR / "vest_markets_favorites.csv"
DEFAULT_OUT_DIR = RESEARCH_DIR / "backtests"

# Presets tailored to the user's AI/Neocloud unwind + Google + Tech drop + HYPE vs Crypto Beta thesis.
# Explicit weights represent unnormalized signed conviction weights (normalized to sum(|w|) = 1.0).
PRESETS: dict[str, dict[str, Any]] = {
    "ai_crypto_tilt": {
        "description": "40% Long (GOOGL, HYPE) / 60% Short (NVDA, CRWV > NBIS, NDX, BTC, ETH)",
        "default_net_tilt": -0.20,  # 40% Long / 60% Short
        "legs": [
            ("GOOGL-USD-PERP", 0.25, "AI"),
            ("HYPE-PERP", 0.15, "CRYPTO"),
            ("NVDA-USD-PERP", -0.14, "AI"),
            ("CRWV-USD-PERP", -0.14, "AI"),
            ("NBIS-USD-PERP", -0.06, "AI"),
            ("NDX-USD-PERP", -0.11, "AI"),
            ("BTC-PERP", -0.09, "CRYPTO"),
            ("ETH-PERP", -0.06, "CRYPTO"),
        ],
    },
    "ai_crypto_neutral": {
        "description": "50% Long (GOOGL, HYPE) / 50% Short (NVDA, CRWV > NBIS, NDX, BTC, ETH)",
        "default_net_tilt": 0.0,
        "legs": [
            ("GOOGL-USD-PERP", 0.30, "AI"),
            ("HYPE-PERP", 0.20, "CRYPTO"),
            ("NVDA-USD-PERP", -0.12, "AI"),
            ("CRWV-USD-PERP", -0.12, "AI"),
            ("NBIS-USD-PERP", -0.05, "AI"),
            ("NDX-USD-PERP", -0.07, "AI"),
            ("BTC-PERP", -0.08, "CRYPTO"),
            ("ETH-PERP", -0.06, "CRYPTO"),
        ],
    },
    "ai_crypto_funding_opt": {
        "description": "Funding-optimized thesis: swaps NDX->QQQ (+funding to shorts) and BTC/ETH->MSTR+ETH",
        "default_net_tilt": -0.20,
        "legs": [
            ("GOOGL-USD-PERP", 0.25, "AI"),
            ("HYPE-PERP", 0.15, "CRYPTO"),
            ("NVDA-USD-PERP", -0.14, "AI"),
            ("CRWV-USD-PERP", -0.14, "AI"),
            ("NBIS-USD-PERP", -0.06, "AI"),
            ("QQQ-USD-PERP", -0.11, "AI"),
            ("MSTR-USD-PERP", -0.09, "CRYPTO"),
            ("ETH-PERP", -0.06, "CRYPTO"),
        ],
    },
    "sleeve_ai": {
        "description": "AI/Neocloud Unwind + Tech Drop sleeve: Long GOOGL vs Short NVDA, CRWV > NBIS, NDX",
        "default_net_tilt": -0.20,
        "legs": [
            ("GOOGL-USD-PERP", 0.40, "AI"),
            ("NVDA-USD-PERP", -0.20, "AI"),
            ("CRWV-USD-PERP", -0.20, "AI"),
            ("NBIS-USD-PERP", -0.08, "AI"),
            ("NDX-USD-PERP", -0.12, "AI"),
        ],
    },
    "sleeve_crypto": {
        "description": "Crypto Exchange Alpha sleeve: Long HYPE vs Short BTC, ETH",
        "default_net_tilt": -0.20,
        "legs": [
            ("HYPE-PERP", 0.40, "CRYPTO"),
            ("BTC-PERP", -0.35, "CRYPTO"),
            ("ETH-PERP", -0.25, "CRYPTO"),
        ],
    },
}


def load_extended_vest_specs() -> dict[str, dict[str, Any]]:
    """Load full Vest metadata (fees, funding, 24h vol, leverage, decimals, mark_price)."""
    specs: dict[str, dict[str, Any]] = {}
    base_specs = bt.load_all_vest_specs()
    for path in (FAV_CSV, ALL_CSV):
        if not path.exists():
            continue
        with path.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                sym = (r.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                entry = dict(base_specs.get(sym, bt.get_vest_specs(sym, base_specs)))
                entry.update({
                    "mark_price": float(r.get("mark_price") or 0.0),
                    "volume_24h_usd": float(r.get("volume_24h_usd") or 0.0),
                    "max_leverage_capital": float(r.get("max_leverage_capital") or 5.0),
                    "size_decimals": int(float(r.get("size_decimals") or 4)),
                    "long_oi": float(r.get("long_oi") or 0.0),
                    "short_oi": float(r.get("short_oi") or 0.0),
                })
                specs[sym] = entry
    return specs


def parse_legs_arg(raw: str) -> list[tuple[str, float, str]]:
    """Parse 'SYM:WEIGHT,...' into (symbol, weight, sleeve)."""
    legs: list[tuple[str, float, str]] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError(f"Invalid leg spec {item!r}; expected SYMBOL:WEIGHT.")
        sym, w_str = item.split(":", 1)
        w = float(w_str)
        if abs(w) < 1e-12:
            continue
        s_up = sym.strip().upper()
        sleeve = "CRYPTO" if s_up in ("BTC-PERP", "ETH-PERP", "SOL-PERP", "HYPE-PERP", "MSTR-USD-PERP", "COIN-USD-PERP") else "AI"
        legs.append((s_up, w, sleeve))
    if not legs:
        raise ValueError("No non-zero legs provided.")
    return legs


def _parse_interval_hours(interval: str) -> float | None:
    """Return hours per bar for intraday '<N>h' intervals (e.g. 1h, 4h, 12h), or None for daily+."""
    iv = interval.strip().lower()
    if iv in ("1d", "5d", "1wk", "1mo", "3mo"):
        return None
    if iv.endswith("h") and iv[:-1].isdigit():
        hrs = float(iv[:-1])
        if hrs >= 1.0:
            return hrs
    raise ValueError(f"Unsupported interval {interval!r}; use 1h, 4h, 12h, or 1d.")


def align_basket_bars(
    leg_bars: dict[str, list[dict[str, Any]]], interval: str, window_days: int
) -> list[dict[str, Any]]:
    """
    Align all legs onto a common timeline.
    - Daily ('1d'): inner-join on US equity trading dates (or common dates if crypto-only).
    - Intraday ('1h', '4h', '12h'): uniform UTC grid snapped to step_hours (1h, 4h, 12h),
      forward-filling each leg's latest close so equity closed hours & weekends mark cleanly.
    """
    syms = list(leg_bars.keys())
    step_hours = _parse_interval_hours(interval)
    if step_hours is None:
        date_maps: dict[str, dict[str, dict[str, Any]]] = {}
        for s in syms:
            date_maps[s] = {b["ts_utc"][:10]: b for b in leg_bars[s] if b["close"] > 0}
        common_dates = sorted(set.intersection(*(set(m.keys()) for m in date_maps.values())))
        if not common_dates:
            raise ValueError("No overlapping daily dates across basket legs.")
        last_dt = dt.date.fromisoformat(common_dates[-1])
        cutoff_dt = (last_dt - dt.timedelta(days=window_days)).isoformat()
        selected = [d for d in common_dates if d >= cutoff_dt]
        if len(selected) < 5:
            selected = common_dates
        timeline: list[dict[str, Any]] = []
        for idx, d in enumerate(selected):
            prices = {s: date_maps[s][d]["close"] for s in syms}
            ts = date_maps[syms[0]][d]["ts"]
            dt_hours = 24.0 if idx == 0 else (ts - timeline[-1]["ts"]) / 3600.0
            timeline.append({
                "ts": ts,
                "ts_utc": f"{d}T00:00:00Z",
                "dt_hours": max(0.0, dt_hours),
                "prices": prices,
            })
        return timeline

    # Uniform N-hour UTC grid (e.g. 1h, 4h at 00/04/08..., 12h at 00/12)
    step_sec = step_hours * 3600.0
    first_ts = max(leg_bars[s][0]["ts"] for s in syms)
    last_ts = max(leg_bars[s][-1]["ts"] for s in syms)
    start_grid = math.ceil(first_ts / step_sec) * step_sec
    end_grid = math.floor(last_ts / step_sec) * step_sec
    cutoff = end_grid - window_days * 86400.0
    grid_start = max(start_grid, math.ceil(cutoff / step_sec) * step_sec)
    if grid_start >= end_grid:
        grid_start = start_grid

    # Pointer forward-fill per symbol
    pointers = {s: 0 for s in syms}
    timeline = []
    t = grid_start
    while t <= end_grid + 1e-6:
        prices: dict[str, float] = {}
        ok = True
        for s in syms:
            bars = leg_bars[s]
            p = pointers[s]
            while p + 1 < len(bars) and bars[p + 1]["ts"] <= t:
                p += 1
            pointers[s] = p
            if bars[p]["ts"] > t or bars[p]["close"] <= 0:
                ok = False
                break
            prices[s] = bars[p]["close"]
        if ok:
            timeline.append({
                "ts": t,
                "ts_utc": dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "dt_hours": step_hours if timeline else 0.0,
                "prices": prices,
            })
        t += step_sec

    if len(timeline) < 10:
        raise ValueError(f"Insufficient aligned {interval} bars ({len(timeline)}).")
    return timeline


def compute_leg_stats(
    timeline: list[dict[str, Any]], syms: list[str], interval: str
) -> dict[str, dict[str, float]]:
    """Compute period return, annualized volatility, and active-bar volatility per leg."""
    step_hours = _parse_interval_hours(interval)
    ann_factor = 252.0 if step_hours is None else (8760.0 / step_hours)
    stats: dict[str, dict[str, float]] = {}
    for s in syms:
        closes = [row["prices"][s] for row in timeline]
        rets_all = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
        # For hourly forward-filled equity series, active volatility uses non-zero changes scaled properly,
        # while total calendar variance uses all hourly steps (identical total variance over calendar time!).
        std_all = statistics.stdev(rets_all) if len(rets_all) >= 2 else 0.0
        ann_vol = std_all * math.sqrt(ann_factor)
        total_ret_pct = (closes[-1] / closes[0] - 1.0) * 100.0
        stats[s] = {
            "start_px": closes[0],
            "end_px": closes[-1],
            "ret_pct": total_ret_pct,
            "ann_vol": max(ann_vol, 1e-4),
            "bar_vol": max(std_all, 1e-6),
        }
    return stats


def compute_weights(
    legs: list[tuple[str, float, str]],
    leg_stats: dict[str, dict[str, float]],
    sizing: str,
    net_tilt: float,
    ai_share: float = 0.65,
) -> dict[str, float]:
    """
    Compute signed portfolio weights summing in absolute value to 1.0.
    - explicit: preserves relative weights from input, normalized to sum(|w|) = 1.0
    - dollar_neutral: 50% Long (equal) / 50% Short (equal)
    - vol_parity_neutral: 50% Long (1/vol) / 50% Short (1/vol)
    - vol_parity_tilt: (0.5 + tilt/2) Long / (0.5 - tilt/2) Short using (|w_base| / vol) so conviction like CRWV > NBIS is respected
    - sleeve_vol_parity: splits gross into ai_share / (1-ai_share), vol-parity within each sleeve's Long & Short sides
    """
    longs = [(s, w, slv) for s, w, slv in legs if w > 0]
    shorts = [(s, w, slv) for s, w, slv in legs if w < 0]

    if sizing == "explicit" or not longs or not shorts:
        tot = sum(abs(w) for _, w, _ in legs)
        return {s: w / tot for s, w, _ in legs}

    if sizing == "dollar_neutral":
        wl = 0.5 / len(longs)
        ws = -0.5 / len(shorts)
        out = {s: wl for s, _, _ in longs}
        out.update({s: ws for s, _, _ in shorts})
        return out

    if sizing == "vol_parity_neutral":
        inv_l = {s: 1.0 / leg_stats[s]["ann_vol"] for s, _, _ in longs}
        inv_s = {s: 1.0 / leg_stats[s]["ann_vol"] for s, _, _ in shorts}
        sl, ss = sum(inv_l.values()), sum(inv_s.values())
        out = {s: 0.5 * inv_l[s] / sl for s, _, _ in longs}
        out.update({s: -0.5 * inv_s[s] / ss for s, _, _ in shorts})
        return out

    if sizing == "vol_parity_tilt":
        # Preserve relative conviction bias (e.g. CRWV vs NBIS) scaled by 1/vol
        long_budget = max(0.05, min(0.95, 0.5 + 0.5 * net_tilt))
        short_budget = 1.0 - long_budget
        raw_l = {s: abs(w) / leg_stats[s]["ann_vol"] for s, w, _ in longs}
        raw_s = {s: abs(w) / leg_stats[s]["ann_vol"] for s, w, _ in shorts}
        sl, ss = sum(raw_l.values()), sum(raw_s.values())
        out = {s: long_budget * raw_l[s] / sl for s, _, _ in longs}
        out.update({s: -short_budget * raw_s[s] / ss for s, _, _ in shorts})
        return out

    if sizing == "sleeve_vol_parity":
        sleeves = sorted(set(slv for _, _, slv in legs))
        if len(sleeves) == 1:
            return compute_weights(legs, leg_stats, "vol_parity_tilt", net_tilt, ai_share)
        out: dict[str, float] = {}
        budgets = {"AI": ai_share, "CRYPTO": 1.0 - ai_share}
        for slv in sleeves:
            sub = [(s, w, sl) for s, w, sl in legs if sl == slv]
            sub_w = compute_weights(sub, leg_stats, "vol_parity_tilt", net_tilt, ai_share)
            b = budgets.get(slv, 1.0 / len(sleeves))
            for s, w in sub_w.items():
                out[s] = w * b
        # Renormalize just in case
        tot = sum(abs(v) for v in out.values())
        return {s: v / tot for s, v in out.items()}

    raise ValueError(f"Unknown sizing mode: {sizing}")


def simulate_basket(
    *,
    timeline: list[dict[str, Any]],
    legs: list[tuple[str, float, str]],
    weights: dict[str, float],
    specs: dict[str, dict[str, Any]],
    notional: float,
    start_equity: float,
    exec_mode: str,
    slippage_bps: float,
    rebalance: str,
    stop_usd: float,
    tp_usd: float,
) -> dict[str, Any]:
    """Run bar-by-bar portfolio mark-to-market simulation with Vest fees, slippage, and hourly funding."""
    syms = [s for s, _, _ in legs]
    sleeve_map = {s: slv for s, _, slv in legs}
    slip_rate = slippage_bps / 10000.0

    def get_fee(sym: str) -> float:
        return specs[sym]["maker_fee"] if exec_mode == "maker" else specs[sym]["taker_fee"]

    # Initial entry at bar 0
    p0 = timeline[0]["prices"]
    qty: dict[str, float] = {}
    entry_cost = 0.0
    for s in syms:
        leg_notional = weights[s] * notional
        qty[s] = leg_notional / p0[s]
        entry_cost += abs(leg_notional) * (get_fee(s) + slip_rate)

    eq = start_equity - entry_cost
    peak = eq
    max_dd = 0.0
    total_fees = entry_cost
    total_funding = 0.0
    sleeve_pnl = {"AI": 0.0, "CRYPTO": 0.0}
    leg_pnl = {s: 0.0 for s in syms}
    leg_funding_totals = {s: 0.0 for s in syms}

    rows: list[dict[str, Any]] = [{
        "ts": timeline[0]["ts"],
        "ts_utc": timeline[0]["ts_utc"],
        "equity": eq,
        "bar_pnl": -entry_cost,
        "bar_price_pnl": 0.0,
        "bar_funding": 0.0,
        "bar_fees": entry_cost,
        "drawdown": 0.0,
        "gross_notional": notional,
    }]

    bar_pnls: list[float] = []
    last_reb_day = timeline[0]["ts_utc"][:10]
    last_reb_week = dt.date.fromisoformat(last_reb_day).isocalendar()[:2]
    stopped_reason = None

    for i in range(1, len(timeline)):
        prev_p = timeline[i - 1]["prices"]
        curr_p = timeline[i]["prices"]
        dt_hours = timeline[i]["dt_hours"]

        bar_price_pnl = 0.0
        bar_funding = 0.0
        gross_now = 0.0

        for s in syms:
            dp_pnl = qty[s] * (curr_p[s] - prev_p[s])
            # Mid-bar signed notional for hourly funding
            signed_notional = qty[s] * prev_p[s]
            # Positive funding_rate_1h: longs pay, shorts receive -> -signed_notional * rate * hours
            f_pnl = -signed_notional * specs[s]["funding_rate_1h"] * dt_hours

            bar_price_pnl += dp_pnl
            bar_funding += f_pnl
            leg_pnl[s] += dp_pnl + f_pnl
            leg_funding_totals[s] += f_pnl
            sleeve_pnl[sleeve_map[s]] += dp_pnl + f_pnl
            gross_now += abs(qty[s] * curr_p[s])

        bar_fees = 0.0
        curr_day = timeline[i]["ts_utc"][:10]
        curr_week = dt.date.fromisoformat(curr_day).isocalendar()[:2]
        do_reb = False
        if rebalance == "daily" and curr_day != last_reb_day:
            do_reb = True
        elif rebalance == "weekly" and curr_week != last_reb_week:
            do_reb = True

        if do_reb and i < len(timeline) - 1:
            for s in syms:
                target_q = (weights[s] * notional) / curr_p[s]
                trade_notional = abs(target_q - qty[s]) * curr_p[s]
                if trade_notional > 1.0:
                    bar_fees += trade_notional * (get_fee(s) + slip_rate)
                    qty[s] = target_q
            last_reb_day = curr_day
            last_reb_week = curr_week
            gross_now = notional

        bar_net = bar_price_pnl + bar_funding - bar_fees
        eq += bar_net
        total_funding += bar_funding
        total_fees += bar_fees
        bar_pnls.append(bar_net)

        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

        rows.append({
            "ts": timeline[i]["ts"],
            "ts_utc": timeline[i]["ts_utc"],
            "equity": eq,
            "bar_pnl": bar_net,
            "bar_price_pnl": bar_price_pnl,
            "bar_funding": bar_funding,
            "bar_fees": bar_fees,
            "drawdown": dd,
            "gross_notional": gross_now,
        })

        if stop_usd > 0 and (eq - start_equity) <= -stop_usd:
            stopped_reason = f"STOP (-${stop_usd:.0f})"
            break
        if tp_usd > 0 and (eq - start_equity) >= tp_usd:
            stopped_reason = f"TP (+${tp_usd:.0f})"
            break

    # Mark exit friction on final bar (for round-trip net metric)
    exit_cost = sum(abs(qty[s] * timeline[len(rows) - 1]["prices"][s]) * (get_fee(s) + slip_rate) for s in syms)
    net_pnl = (eq - exit_cost) - start_equity
    total_fees_rt = total_fees + exit_cost

    # Portfolio Sharpe (annualized from bar PnLs)
    dt_med = statistics.median(r["dt_hours"] for r in timeline[1:]) if len(timeline) > 1 else 24.0
    bars_per_year = 252.0 if dt_med >= 20.0 else (8760.0 / max(1.0, dt_med))
    sharpe = 0.0
    if len(bar_pnls) >= 2:
        sd = statistics.stdev(bar_pnls)
        if sd > 0:
            sharpe = (statistics.mean(bar_pnls) / sd) * math.sqrt(bars_per_year)

    total_hours = sum(r["dt_hours"] for r in timeline[1:len(rows)])
    days_elapsed = total_hours / 24.0 if total_hours > 0 else 1.0
    # Compute static daily funding at initial sizing
    daily_funding_usd = sum(-(weights[s] * notional) * specs[s]["funding_rate_1h"] * 24.0 for s in syms)

    return {
        "net_pnl": net_pnl,
        "net_ret_on_notional_pct": (net_pnl / notional) * 100.0,
        "net_ret_on_equity_pct": (net_pnl / start_equity) * 100.0,
        "max_dd_usd": max_dd,
        "max_dd_from_start_usd": max(0.0, start_equity - min(r["equity"] for r in rows)),
        "sharpe": sharpe,
        "total_funding_usd": total_funding,
        "daily_funding_usd": daily_funding_usd,
        "total_fees_usd": total_fees_rt,
        "sleeve_pnl": sleeve_pnl,
        "leg_pnl": leg_pnl,
        "leg_funding": leg_funding_totals,
        "bar_pnls": bar_pnls,
        "rows": rows,
        "days_elapsed": days_elapsed,
        "stopped_reason": stopped_reason,
    }


def run_block_bootstrap_mc(
    *,
    bar_pnls: list[float],
    scale_factor: float,
    drift_keep: float,
    start_equity: float,
    target_equity: float,
    breach_floor: float,
    safety_floor: float,
    block_size: int,
    horizon_bars: int,
    paths: int,
    seed: int = 42,
) -> dict[str, Any]:
    """Block-bootstrap portfolio bar PnLs against static drawdown barriers with optional drift haircut."""
    if not bar_pnls:
        raise ValueError("Empty bar_pnls for Monte Carlo.")
    scaled = [x * scale_factor for x in bar_pnls]
    mean_bar = statistics.mean(scaled)
    # Subtract (1 - drift_keep) * mean_bar to test zero-drift or halved-drift regimes
    adj = [x - (1.0 - drift_keep) * mean_bar for x in scaled]

    n = len(adj)
    blk = max(1, min(block_size, n))
    rng = random.Random(seed)

    passed = 0
    breached = 0
    safety_hits = 0
    pass_bars: list[float] = []
    max_dds_start: list[float] = []
    final_eqs: list[float] = []

    for _ in range(paths):
        eq = start_equity
        min_eq = start_equity
        hit_safety = False
        t = 0
        outcome = "unresolved"
        while t < horizon_bars:
            start_idx = rng.randrange(n)
            for k in range(blk):
                if t >= horizon_bars:
                    break
                eq += adj[(start_idx + k) % n]
                t += 1
                if eq < min_eq:
                    min_eq = eq
                if safety_floor > breach_floor and eq <= safety_floor:
                    hit_safety = True
                if eq <= breach_floor:
                    outcome = "breach"
                    breached += 1
                    break
                if eq >= target_equity:
                    outcome = "pass"
                    passed += 1
                    pass_bars.append(float(t))
                    break
            if outcome != "unresolved":
                break
        if hit_safety:
            safety_hits += 1
        max_dds_start.append(max(0.0, start_equity - min_eq))
        final_eqs.append(eq)

    max_dds_start.sort()
    pass_bars.sort()
    p95_idx = min(len(max_dds_start) - 1, int(0.95 * (len(max_dds_start) - 1)))
    med_pass = pass_bars[len(pass_bars) // 2] if pass_bars else None
    return {
        "drift_keep": drift_keep,
        "pass_pct": (passed / paths) * 100.0,
        "breach_pct": (breached / paths) * 100.0,
        "unresolved_pct": ((paths - passed - breached) / paths) * 100.0,
        "safety_pct": (safety_hits / paths) * 100.0,
        "median_bars_to_pass": med_pass,
        "p95_dd_start": max_dds_start[p95_idx],
        "mean_final_eq": statistics.mean(final_eqs),
    }


def write_equity_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["ts_utc", "equity", "bar_pnl", "bar_price_pnl", "bar_funding", "bar_fees", "drawdown", "gross_notional"],
        )
        w.writeheader()
        for r in rows:
            w.writerow({
                "ts_utc": r["ts_utc"],
                "equity": f"{r['equity']:.2f}",
                "bar_pnl": f"{r['bar_pnl']:.2f}",
                "bar_price_pnl": f"{r['bar_price_pnl']:.2f}",
                "bar_funding": f"{r['bar_funding']:.4f}",
                "bar_fees": f"{r['bar_fees']:.4f}",
                "drawdown": f"{r['drawdown']:.2f}",
                "gross_notional": f"{r['gross_notional']:.2f}",
            })


def _mc_params_for_interval(interval: str, block_size_override: int, horizon_days: int) -> tuple[int, int]:
    """Compute (block_size, horizon_bars) matching the bar frequency."""
    step_hours = _parse_interval_hours(interval)
    if step_hours is None:
        blk = block_size_override if block_size_override > 0 else 3
        horizon_bars = int(round(horizon_days * (252.0 / 365.0)))
        return blk, horizon_bars
    default_blk = 4 if step_hours >= 12.0 else max(1, int(round(24.0 / step_hours)))
    blk = block_size_override if block_size_override > 0 else default_blk
    horizon_bars = max(1, int(round(horizon_days * (24.0 / step_hours))))
    return blk, horizon_bars


def run_timeframe_eval(
    *,
    interval: str,
    legs: list[tuple[str, float, str]],
    specs: dict[str, dict[str, Any]],
    tag: str,
    desc: str,
    net_tilt: float,
    args: argparse.Namespace,
    verbose: bool = True,
) -> dict[str, Any]:
    """Load/resample bars for one timeframe, simulate portfolio, save CSV, and optionally run MC."""
    syms = [s for s, _, _ in legs]
    step_hours = _parse_interval_hours(interval)
    fetch_iv = "1d" if step_hours is None else "1h"
    range_str = "3mo" if step_hours is None else "60d"
    leg_bars: dict[str, list[dict[str, Any]]] = {}
    for s in syms:
        sp = specs[s]
        leg_bars[s] = bt.load_bars_yf(s, sp["yahoo_finance_ticker"], fetch_iv, range_str, prepost=False, refresh=args.refresh)

    timeline = align_basket_bars(leg_bars, interval, args.window_days)
    leg_stats = compute_leg_stats(timeline, syms, interval)

    if verbose:
        print(f"\n=== Vest Basket Backtest: {tag} ({interval}, {args.window_days}d window) ===")
        print(f"Thesis: {desc}")
        print(f"Period: {timeline[0]['ts_utc'][:16]} -> {timeline[-1]['ts_utc'][:16]} | Aligned Bars: {len(timeline)}")
        print(f"Setup:  Gross=${args.notional:,.0f} | Exec={args.exec_mode} (slip={args.slippage_bps:.1f}bps) | Rebal={args.rebalance} | StartEq=${args.start_equity:,.2f}")

    if verbose and args.compare_sizing:
        print("\n--- Sizing Mode Comparison ---")
        print(f"{'Sizing Mode':20s} {'Long%':>6s} {'Short%':>7s} {'NetPnL':>10s} {'Ret(Eq)':>8s} {'MaxDD':>9s} {'Sharpe':>7s} {'Fund/d':>8s} {'TotFund':>9s} {'TotFees':>8s}")
        for mode in ["explicit", "dollar_neutral", "vol_parity_neutral", "vol_parity_tilt", "sleeve_vol_parity"]:
            w_m = compute_weights(legs, leg_stats, mode, net_tilt, args.ai_share)
            r_m = simulate_basket(
                timeline=timeline, legs=legs, weights=w_m, specs=specs, notional=args.notional,
                start_equity=args.start_equity, exec_mode=args.exec_mode, slippage_bps=args.slippage_bps,
                rebalance=args.rebalance, stop_usd=args.stop_usd, tp_usd=args.tp_usd,
            )
            l_pct = sum(v for v in w_m.values() if v > 0) * 100.0
            s_pct = sum(abs(v) for v in w_m.values() if v < 0) * 100.0
            print(
                f"{mode:20s} {l_pct:5.1f}% {s_pct:6.1f}% {r_m['net_pnl']:+9.2f}$ {r_m['net_ret_on_equity_pct']:+7.2f}% "
                f"{r_m['max_dd_usd']:8.2f}$ {r_m['sharpe']:7.2f} {r_m['daily_funding_usd']:+7.2f}$ "
                f"{r_m['total_funding_usd']:+8.2f}$ {r_m['total_fees_usd']:7.2f}$"
            )

    weights = compute_weights(legs, leg_stats, args.sizing, net_tilt, args.ai_share)
    res = simulate_basket(
        timeline=timeline, legs=legs, weights=weights, specs=specs, notional=args.notional,
        start_equity=args.start_equity, exec_mode=args.exec_mode, slippage_bps=args.slippage_bps,
        rebalance=args.rebalance, stop_usd=args.stop_usd, tp_usd=args.tp_usd,
    )

    if verbose:
        print(f"\n--- Leg Allocation & Attribution ({args.sizing}) ---")
        print(
            f"{'Symbol':16s} {'Slv':6s} {'Side':5s} {'Weight':>7s} {'Notional':>9s} {'Qty':>10s} "
            f"{'Margin':>8s} {'LegRet':>8s} {'AnnVol':>7s} {'Fund/d':>8s} {'LegPnL':>9s} {'24hVol':>10s}"
        )
        tot_margin = 0.0
        for s, _, slv in legs:
            w = weights[s]
            not_usd = w * args.notional
            px = specs[s]["mark_price"] or leg_stats[s]["end_px"]
            qty_est = abs(not_usd) / px if px > 0 else 0.0
            lev_cap = min(5.0, specs[s]["max_leverage_capital"])
            margin = abs(not_usd) / lev_cap
            tot_margin += margin
            fund_d = -not_usd * specs[s]["funding_rate_1h"] * 24.0
            vol_24h = specs[s]["volume_24h_usd"]
            vol_str = f"${vol_24h/1e6:.1f}M" if vol_24h >= 1e6 else f"${vol_24h/1e3:.0f}k"
            side = "LONG" if w > 0 else "SHORT"
            decs = min(4, specs[s]["size_decimals"])
            print(
                f"{s:16s} {slv:6s} {side:5s} {w*100:+6.2f}% {abs(not_usd):8.0f}$ {qty_est:10.{decs}f} "
                f"{margin:7.0f}$ {leg_stats[s]['ret_pct']:+7.2f}% {leg_stats[s]['ann_vol']*100:6.1f}% "
                f"{fund_d:+7.2f}$ {res['leg_pnl'][s]:+8.2f}$ {vol_str:>10s}"
            )

        long_not = sum(weights[s] * args.notional for s in syms if weights[s] > 0)
        short_not = sum(abs(weights[s] * args.notional) for s in syms if weights[s] < 0)
        print(
            f"TOTALS: Long=${long_not:,.0f} | Short=${short_not:,.0f} | Net=${long_not - short_not:+,.0f} | "
            f"Gross=${long_not + short_not:,.0f} | Est Margin=${tot_margin:,.0f} | "
            f"Net PnL={res['net_pnl']:+,.2f}$ | Peak-to-Trough MaxDD=${res['max_dd_usd']:,.2f} | "
            f"MaxDD From Start=${res['max_dd_from_start_usd']:,.2f} | Sharpe={res['sharpe']:.2f}"
        )
        print(
            f"SLEEVES: AI=${res['sleeve_pnl']['AI']:+,.2f} | CRYPTO=${res['sleeve_pnl']['CRYPTO']:+,.2f} | "
            f"Funding=${res['total_funding_usd']:+,.2f} (${res['daily_funding_usd']:+,.2f}/day) | "
            f"Fees+Slip=${res['total_fees_usd']:,.2f}"
            + (f" | Stopped: {res['stopped_reason']}" if res["stopped_reason"] else "")
        )

    out_csv = DEFAULT_OUT_DIR / f"basket_{tag}_{args.sizing}_{interval}_{args.window_days}d.csv"
    write_equity_csv(out_csv, res["rows"])
    if verbose:
        print(f"Saved equity curve: {out_csv}")

    mc_summary: dict[float, dict[str, Any]] = {}
    if args.run_mc:
        blk, horizon_bars = _mc_params_for_interval(interval, args.block_size, args.horizon_days)
        if verbose:
            print(f"\n--- Block-Bootstrap Monte Carlo (Start=${args.start_equity:,.2f} -> Target=${args.target_equity:,.0f} | Floor=${args.breach_floor:,.0f}) ---")
            print(f"Block={blk} bars | Horizon={args.horizon_days}d ({horizon_bars} bars) | Paths={args.mc_sims:,}")
            print(f"{'Drift Scenario':18s} {'Pass%':>8s} {'Breach%':>9s} {'Unres%':>8s} {'Safety%':>9s} {'MedPassBars':>12s} {'p95 DD':>9s} {'MeanEndEq':>11s}")
        for dk, label in [(1.0, "100% Hist Drift"), (0.5, "50% Drift Haircut"), (0.25, "25% Drift Haircut"), (0.0, "0% Drift (Stress)")]:
            mc_out = run_block_bootstrap_mc(
                bar_pnls=res["bar_pnls"], scale_factor=1.0, drift_keep=dk,
                start_equity=args.start_equity, target_equity=args.target_equity,
                breach_floor=args.breach_floor, safety_floor=args.safety_floor,
                block_size=blk, horizon_bars=horizon_bars, paths=args.mc_sims,
            )
            mc_summary[dk] = mc_out
            if verbose:
                mp = f"{mc_out['median_bars_to_pass']:.0f}" if mc_out["median_bars_to_pass"] is not None else "-"
                print(
                    f"{label:18s} {mc_out['pass_pct']:7.2f}% {mc_out['breach_pct']:8.2f}% {mc_out['unresolved_pct']:7.2f}% "
                    f"{mc_out['safety_pct']:8.2f}% {mp:>12s} {mc_out['p95_dd_start']:8.0f}$ {mc_out['mean_final_eq']:10.2f}$"
                )

        if verbose and args.sweep_notional:
            notionals = [float(x.strip()) for x in args.sweep_notional.split(",") if x.strip()]
            print(f"\n--- Gross Notional Sizing Sweep (at 100% and 50% Drift) ---")
            print(f"{'Notional':>10s} {'100%Pass':>9s} {'100%Brch':>9s} {'100%p95DD':>10s} {'50%Pass':>9s} {'50%Brch':>9s} {'50%p95DD':>10s}")
            for n_val in notionals:
                sc = n_val / args.notional
                m100 = run_block_bootstrap_mc(
                    bar_pnls=res["bar_pnls"], scale_factor=sc, drift_keep=1.0,
                    start_equity=args.start_equity, target_equity=args.target_equity,
                    breach_floor=args.breach_floor, safety_floor=args.safety_floor,
                    block_size=blk, horizon_bars=horizon_bars, paths=args.mc_sims,
                )
                m50 = run_block_bootstrap_mc(
                    bar_pnls=res["bar_pnls"], scale_factor=sc, drift_keep=0.5,
                    start_equity=args.start_equity, target_equity=args.target_equity,
                    breach_floor=args.breach_floor, safety_floor=args.safety_floor,
                    block_size=blk, horizon_bars=horizon_bars, paths=args.mc_sims,
                )
                print(
                    f"{n_val:9.0f}$ {m100['pass_pct']:8.2f}% {m100['breach_pct']:8.2f}% {m100['p95_dd_start']:9.0f}$ "
                    f"{m50['pass_pct']:8.2f}% {m50['breach_pct']:8.2f}% {m50['p95_dd_start']:9.0f}$"
                )

    return {
        "interval": interval,
        "bars": len(timeline),
        "period_start": timeline[0]["ts_utc"][:16],
        "period_end": timeline[-1]["ts_utc"][:16],
        "res": res,
        "mc": mc_summary,
        "out_csv": out_csv,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Multi-leg Vest basket backtester + Monte Carlo eval-pass simulator.")
    p.add_argument("--preset", choices=sorted(PRESETS.keys()), default="ai_crypto_tilt", help="Built-in basket preset.")
    p.add_argument("--legs", default="", help="Custom legs override, e.g. 'GOOGL-USD-PERP:0.3,NVDA-USD-PERP:-0.3'.")
    p.add_argument("--sizing", choices=["explicit", "dollar_neutral", "vol_parity_neutral", "vol_parity_tilt", "sleeve_vol_parity"], default="sleeve_vol_parity")
    p.add_argument("--compare-sizing", action="store_true", help="Compare all 5 sizing modes side-by-side.")
    p.add_argument("--compare-timeframes", default="", help="Comma-separated intervals to compare side-by-side, e.g. '1h,4h,12h,1d'.")
    p.add_argument("--net-tilt", type=float, default=None, help="Net directional tilt (-1..+1; -0.20 = 40%%L/60%%S). Defaults to preset.")
    p.add_argument("--ai-share", type=float, default=0.65, help="AI sleeve share in sleeve_vol_parity (default 0.65).")
    p.add_argument("--notional", type=float, default=20000.0, help="Gross notional exposure USD (default 20000).")
    p.add_argument("--interval", default="1d", help="Bar interval: 1h, 4h, 12h, or 1d (default 1d).")
    p.add_argument("--window-days", type=int, default=60, help="Trailing calendar days to evaluate (default 60).")
    p.add_argument("--exec-mode", choices=["maker", "taker"], default="taker", help="Execution mode (default taker).")
    p.add_argument("--slippage-bps", type=float, default=1.5, help="Estimated slippage bps per leg trade (default 1.5).")
    p.add_argument("--rebalance", choices=["none", "weekly", "daily"], default="none", help="Rebalancing cadence (default none).")
    p.add_argument("--stop-usd", type=float, default=0.0, help="Optional portfolio stop-loss USD (0 = off).")
    p.add_argument("--tp-usd", type=float, default=0.0, help="Optional portfolio take-profit USD (0 = off).")
    p.add_argument("--start-equity", type=float, default=9850.00, help="Starting account equity (default 9850.00 -> $450 max DD to 9400).")
    p.add_argument("--target-equity", type=float, default=11000.0, help="Target equity (default 11000).")
    p.add_argument("--breach-floor", type=float, default=9400.0, help="Static breach floor (default 9400).")
    p.add_argument("--safety-floor", type=float, default=9500.0, help="Safety cushion floor (default 9500).")
    p.add_argument("--run-mc", action="store_true", help="Run block-bootstrap Monte Carlo with drift haircuts.")
    p.add_argument("--mc-sims", type=int, default=10000, help="Monte Carlo paths (default 10000).")
    p.add_argument("--block-size", type=int, default=0, help="Bootstrap block size in bars (auto: 3 for 1d, 4 for 12h, 6 for 4h, 24 for 1h).")
    p.add_argument("--horizon-days", type=int, default=60, help="Monte Carlo horizon in calendar days (default 60).")
    p.add_argument("--sweep-notional", default="", help="Comma-separated notionals for MC sweep, e.g. '5000,10000,15000,20000'.")
    p.add_argument("--refresh", action="store_true", help="Force re-download from Yahoo Finance.")
    args = p.parse_args()

    specs = load_extended_vest_specs()
    if args.legs:
        legs = parse_legs_arg(args.legs)
        tag = "custom"
        desc = args.legs
        net_tilt = args.net_tilt if args.net_tilt is not None else 0.0
    else:
        preset = PRESETS[args.preset]
        legs = preset["legs"]
        tag = args.preset
        desc = preset["description"]
        net_tilt = args.net_tilt if args.net_tilt is not None else preset["default_net_tilt"]

    if args.compare_timeframes:
        intervals = [x.strip() for x in args.compare_timeframes.split(",") if x.strip()]
        print(f"\n=== Multi-Timeframe Basket Comparison: {tag} ({args.sizing}, {args.window_days}d, Gross=${args.notional:,.0f}) ===")
        print(f"Thesis: {desc}")
        print(
            f"{'TF':>4s} {'Bars':>5s} {'NetPnL':>10s} {'MaxDD':>9s} {'StartDD':>8s} {'Sharpe':>7s} {'Funding':>9s} "
            f"{'100%Pass':>9s} {'100%Brch':>9s} {'50%Pass':>9s} {'50%Brch':>9s} {'100%p95DD':>10s}"
        )
        for iv in intervals:
            out = run_timeframe_eval(
                interval=iv, legs=legs, specs=specs, tag=tag, desc=desc,
                net_tilt=net_tilt, args=args, verbose=False,
            )
            r = out["res"]
            m100 = out["mc"].get(1.0)
            m50 = out["mc"].get(0.5)
            p100 = f"{m100['pass_pct']:8.2f}%" if m100 else "      n/a"
            b100 = f"{m100['breach_pct']:8.2f}%" if m100 else "      n/a"
            p50 = f"{m50['pass_pct']:8.2f}%" if m50 else "      n/a"
            b50 = f"{m50['breach_pct']:8.2f}%" if m50 else "      n/a"
            dd100 = f"{m100['p95_dd_start']:9.0f}$" if m100 else "       n/a"
            print(
                f"{iv:>4s} {out['bars']:5d} {r['net_pnl']:+9.2f}$ {r['max_dd_usd']:8.2f}$ {r['max_dd_from_start_usd']:7.2f}$ "
                f"{r['sharpe']:7.2f} {r['total_funding_usd']:+8.2f}$ {p100} {b100} {p50} {b50} {dd100}"
            )
        return

    run_timeframe_eval(
        interval=args.interval, legs=legs, specs=specs, tag=tag, desc=desc,
        net_tilt=net_tilt, args=args, verbose=True,
    )


if __name__ == "__main__":
    main()
