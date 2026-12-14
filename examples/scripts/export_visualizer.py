#!/usr/bin/env python3
"""Export compact backtest, sleeve-attribution, and Monte Carlo JSON data for the HTML visualizer."""

import argparse
import json
from pathlib import Path
import sys
from typing import Any

import backtester as bt
import basket_backtester as bb

RESEARCH_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_JSON = RESEARCH_DIR / "visualizer_data.json"
DEFAULT_STANDALONE_HTML = RESEARCH_DIR / "basket_visualizer.html"

RECOMMENDED_LEGS = (
    "GOOGL-USD-PERP:0.25,HYPE-PERP:0.15,NVDA-USD-PERP:-0.14,"
    "CRWV-USD-PERP:-0.14,NBIS-USD-PERP:-0.06,QQQ-USD-PERP:-0.11,"
    "BTC-PERP:-0.09,ETH-PERP:-0.06"
)
TIMEFRAMES = ["1h", "4h", "12h", "1d"]
NOTIONALS = [7500, 10000, 12500, 15000, 20000]
DRIFTS = [1.0, 0.5, 0.25, 0.0]

STANDALONE_CSS_INJECT = """  <style>
    :root {
      --background: #0b0f17;
      --content: #0f1623;
      --card: #131b2b;
      --sidebar: #111827;
      --card-border: #222e45;
      --border: #25334d;
      --foreground: #e6edf7;
      --muted-foreground: #94a3b8;
      --placeholder: #64748b;
      --code-foreground: #cbd5e1;
      --primary: #38bdf8;
      --primary-foreground: #08121f;
      --secondary: #1e293b;
      --secondary-foreground: #e2e8f0;
      --accent: #1d283a;
      --link: #38bdf8;
      --success: #22c55e;
      --warning: #f59e0b;
      --error: #ef4444;
      --chart-1: #38bdf8;
      --chart-2: #a855f7;
      --chart-3: #22c55e;
      --chart-4: #f59e0b;
      --chart-5: #ef4444;
      --chart-6: #94a3b8;
    }
    body { background: var(--background); color: var(--foreground); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  </style>
"""


def compute_sleeve_curves(
    *,
    timeline: list[dict[str, Any]],
    legs: list[tuple[str, float, str]],
    weights: dict[str, float],
    specs: dict[str, dict[str, Any]],
    notional: float,
    exec_mode: str,
    slippage_bps: float,
) -> tuple[list[float], list[float], float]:
    """Compute bar-by-bar cumulative AI and CRYPTO sleeve PnLs (including entry cost, excl. exit cost)."""
    syms = [s for s, _, _ in legs]
    sleeve_map = {s: slv for s, _, slv in legs}
    slip_rate = slippage_bps / 10000.0
    p0 = timeline[0]["prices"]
    qty = {s: (weights[s] * notional) / p0[s] for s in syms}

    def fee_of(s: str) -> float:
        return specs[s]["maker_fee"] if exec_mode == "maker" else specs[s]["taker_fee"]

    ai_cum_val = 0.0
    cr_cum_val = 0.0
    for s in syms:
        c0 = abs(weights[s] * notional) * (fee_of(s) + slip_rate)
        if sleeve_map[s] == "AI":
            ai_cum_val -= c0
        else:
            cr_cum_val -= c0

    ai_series = [round(ai_cum_val, 2)]
    cr_series = [round(cr_cum_val, 2)]
    for i in range(1, len(timeline)):
        prev_p = timeline[i - 1]["prices"]
        curr_p = timeline[i]["prices"]
        dt_hours = timeline[i]["dt_hours"]
        for s in syms:
            dp = qty[s] * (curr_p[s] - prev_p[s])
            f = -(qty[s] * prev_p[s]) * specs[s]["funding_rate_1h"] * dt_hours
            if sleeve_map[s] == "AI":
                ai_cum_val += dp + f
            else:
                cr_cum_val += dp + f
        ai_series.append(round(ai_cum_val, 2))
        cr_series.append(round(cr_cum_val, 2))

    last_p = timeline[-1]["prices"]
    exit_cost = sum(abs(qty[s] * last_p[s]) * (fee_of(s) + slip_rate) for s in syms)
    return ai_series, cr_series, round(exit_cost, 2)


def export_payload(base_notional: float = 12500.0, start_equity: float = 9850.00) -> dict[str, Any]:
    specs = bb.load_extended_vest_specs()
    legs = bb.parse_legs_arg(RECOMMENDED_LEGS)
    syms = [s for s, _, _ in legs]

    tf_data: dict[str, Any] = {}
    for iv in TIMEFRAMES:
        step_hours = bb._parse_interval_hours(iv)
        fetch_iv = "1d" if step_hours is None else "1h"
        range_str = "3mo" if step_hours is None else "60d"
        leg_bars = {
            s: bt.load_bars_yf(s, specs[s]["yahoo_finance_ticker"], fetch_iv, range_str, prepost=False, refresh=False)
            for s in syms
        }
        timeline = bb.align_basket_bars(leg_bars, iv, 60)
        leg_stats = bb.compute_leg_stats(timeline, syms, iv)
        weights = bb.compute_weights(legs, leg_stats, "sleeve_vol_parity", -0.20, 0.65)
        res = bb.simulate_basket(
            timeline=timeline,
            legs=legs,
            weights=weights,
            specs=specs,
            notional=base_notional,
            start_equity=start_equity,
            exec_mode="taker",
            slippage_bps=1.5,
            rebalance="none",
            stop_usd=0.0,
            tp_usd=0.0,
        )
        ai_cum, cr_cum, exit_cost = compute_sleeve_curves(
            timeline=timeline,
            legs=legs,
            weights=weights,
            specs=specs,
            notional=base_notional,
            exec_mode="taker",
            slippage_bps=1.5,
        )

        # Cumulative equity delta and cumulative funding relative to start_equity
        eq_delta: list[float] = []
        fund_cum: list[float] = []
        f_acc = 0.0
        for r in res["rows"]:
            f_acc += r["bar_funding"]
            eq_delta.append(round(r["equity"] - start_equity, 2))
            fund_cum.append(round(f_acc, 2))

        blk, horizon_bars = bb._mc_params_for_interval(iv, 0, 60)
        mc_grid: dict[str, dict[str, Any]] = {}
        for n_val in NOTIONALS:
            sc = n_val / base_notional
            n_key = str(n_val)
            mc_grid[n_key] = {}
            for dk in DRIFTS:
                m = bb.run_block_bootstrap_mc(
                    bar_pnls=res["bar_pnls"],
                    scale_factor=sc,
                    drift_keep=dk,
                    start_equity=start_equity,
                    target_equity=11000.0,
                    breach_floor=9400.0,
                    safety_floor=9500.0,
                    block_size=blk,
                    horizon_bars=horizon_bars,
                    paths=10000,
                )
                mc_grid[n_key][str(dk)] = {
                    "pass": round(m["pass_pct"], 2),
                    "breach": round(m["breach_pct"], 2),
                    "unres": round(m["unresolved_pct"], 2),
                    "safety": round(m["safety_pct"], 2),
                    "med_bars": m["median_bars_to_pass"],
                    "p95_dd": round(m["p95_dd_start"], 0),
                    "mean_end": round(m["mean_final_eq"], 2),
                }

        leg_rows = []
        for s, _, slv in legs:
            w = weights[s]
            not_usd = w * base_notional
            px = specs[s]["mark_price"] or leg_stats[s]["end_px"]
            qty_est = abs(not_usd) / px if px > 0 else 0.0
            lev_cap = min(5.0, specs[s]["max_leverage_capital"])
            margin = abs(not_usd) / lev_cap
            fund_d = -not_usd * specs[s]["funding_rate_1h"] * 24.0
            leg_rows.append({
                "symbol": s,
                "sleeve": slv,
                "side": "LONG" if w > 0 else "SHORT",
                "weight_pct": round(w * 100.0, 2),
                "notional": round(abs(not_usd), 2),
                "qty": round(qty_est, min(4, specs[s]["size_decimals"])),
                "margin": round(margin, 2),
                "leg_ret_pct": round(leg_stats[s]["ret_pct"], 2),
                "ann_vol_pct": round(leg_stats[s]["ann_vol"] * 100.0, 1),
                "fund_day": round(fund_d, 2),
                "leg_pnl": round(res["leg_pnl"][s], 2),
                "vol_24h": round(specs[s]["volume_24h_usd"], 0),
            })

        tf_entry: dict[str, Any] = {
            "bars": len(timeline),
            "period_start": timeline[0]["ts_utc"][:16],
            "period_end": timeline[-1]["ts_utc"][:16],
            "step_hours": step_hours if step_hours is not None else 24.0,
            "block_size": blk,
            "horizon_bars": horizon_bars,
            "timestamps": [r["ts_utc"][:16].replace("T", " ") for r in res["rows"]]
            if step_hours is None
            else None,
            "start_ts": int(res["rows"][0]["ts"]),
            "eq_delta": eq_delta,
            "ai_cum": ai_cum,
            "cr_cum": cr_cum,
            "fund_cum": fund_cum,
            "bar_pnls": [round(x, 2) for x in res["bar_pnls"]],
            "exit_cost": exit_cost,
            "metrics": {
                "net_pnl": round(res["net_pnl"], 2),
                "max_dd": round(res["max_dd_usd"], 2),
                "start_dd": round(res["max_dd_from_start_usd"], 2),
                "sharpe": round(res["sharpe"], 2),
                "total_funding": round(res["total_funding_usd"], 2),
                "daily_funding": round(res["daily_funding_usd"], 2),
                "total_fees": round(res["total_fees_usd"], 2),
                "ai_pnl": round(res["sleeve_pnl"]["AI"], 2),
                "crypto_pnl": round(res["sleeve_pnl"]["CRYPTO"], 2),
            },
            "mc": mc_grid,
            "legs": leg_rows,
        }
        tf_data[iv] = tf_entry

    return {
        "meta": {
            "strategy": "ai_unwind_crypto_alpha_basket_v1",
            "sizing": "sleeve_vol_parity (40% Long / 60% Short)",
            "base_notional": base_notional,
            "start_equity": start_equity,
            "target_equity": 11000.0,
            "safety_floor": 9500.0,
            "breach_floor": 9400.0,
            "notionals": NOTIONALS,
            "drifts": DRIFTS,
            "timeframes": TIMEFRAMES,
        },
        "timeframes": tf_data,
    }


def build_standalone_from_artifact(artifact_path: Path, out_path: Path) -> None:
    """Create self-contained offline HTML in Research/ from the Antigravity HTML artifact."""
    html = artifact_path.read_text(encoding="utf-8")
    # Inject fallback CSS variables right before </head> so local Chrome/Safari offline rendering works cleanly
    marker = "</head>"
    if marker not in html:
        raise ValueError("Missing </head> in artifact HTML.")
    standalone = html.replace(marker, STANDALONE_CSS_INJECT + marker, 1)
    out_path.write_text(standalone, encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description="Export basket visualizer JSON and optional standalone offline HTML.")
    p.add_argument("--out-json", type=Path, default=DEFAULT_DATA_JSON)
    p.add_argument("--from-artifact", type=Path, default=None, help="Copy artifact HTML and inject standalone theme tokens.")
    p.add_argument("--out-html", type=Path, default=DEFAULT_STANDALONE_HTML)
    args = p.parse_args()

    if args.from_artifact:
        build_standalone_from_artifact(args.from_artifact, args.out_html)
        print(f"Wrote standalone offline HTML: {args.out_html} ({args.out_html.stat().st_size:,} bytes)")
        return

    payload = export_payload()
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    print(f"Exported visualizer JSON: {args.out_json} ({args.out_json.stat().st_size:,} bytes)")
    for iv in TIMEFRAMES:
        m = payload["timeframes"][iv]["metrics"]
        mc100 = payload["timeframes"][iv]["mc"]["12500"]["1.0"]
        print(
            f"  {iv:>3s} ({payload['timeframes'][iv]['bars']:4d} bars): NetPnL={m['net_pnl']:+8.2f}$ "
            f"MaxDD={m['max_dd']:6.2f}$ Sharpe={m['sharpe']:.2f} | MC@12.5k ($450 DD) Pass={mc100['pass']:.2f}% Breach={mc100['breach']:.2f}%"
        )


if __name__ == "__main__":
    main()
