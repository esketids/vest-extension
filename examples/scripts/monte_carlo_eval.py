#!/usr/bin/env python3
"""Monte Carlo Eval-Pass Simulator for Vest Capital static drawdown accounts."""

import argparse
import csv
import json
from pathlib import Path
import random
import statistics
import sys
from typing import Any


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def _to_float(val: Any) -> float | None:
    if val is None or str(val).strip() == "":
        return None
    return float(val)


def load_trades_csv(path: Path, mode: str = "r") -> tuple[list[float], int]:
    """Load R-multiples or USD PnL samples from a backtester output CSV."""
    with path.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    samples: list[float] = []
    skipped = 0
    col = "r_multiple" if mode == "r" else "net_pnl_usd"
    for r in rows:
        val = _to_float(r.get(col))
        if val is None:
            skipped += 1
            continue
        samples.append(val)
    return samples, skipped


def load_journal_trades(
    path: Path, origin: str = "all", strategy: str = "", mode: str = "auto"
) -> tuple[list[float], str, int]:
    """Load closed trade samples from trade_journal.csv filtered by origin/strategy."""
    with path.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    closed = [r for r in rows if r.get("status") == "closed"]
    if origin != "all":
        closed = [r for r in closed if r.get("trade_origin") == origin]
    if strategy:
        closed = [r for r in closed if r.get("strategy_id") == strategy]

    if not closed:
        raise ValueError(f"No closed trades matched origin={origin!r} strategy={strategy!r} in {path}.")

    if mode == "auto":
        has_all_r = all(_to_float(r.get("r_multiple")) is not None for r in closed)
        resolved_mode = "r" if has_all_r else "pnl"
    else:
        resolved_mode = mode

    col = "r_multiple" if resolved_mode == "r" else "net_pnl_usd"
    samples: list[float] = []
    skipped = 0
    for r in closed:
        val = _to_float(r.get(col))
        if val is None:
            skipped += 1
            continue
        samples.append(val)

    if not samples:
        raise ValueError(f"Matched {len(closed)} closed trades, but none had valid {col!r}.")
    return samples, resolved_mode, skipped


def _sample_summary(samples: list[float]) -> dict[str, Any]:
    wins = [x for x in samples if x > 0]
    losses = [x for x in samples if x <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    return {
        "count": len(samples),
        "win_rate_pct": round((len(wins) / len(samples)) * 100.0, 2),
        "avg_win": round(statistics.mean(wins), 4) if wins else 0.0,
        "avg_loss": round(statistics.mean(losses), 4) if losses else 0.0,
        "profit_factor": round(gw / gl, 3) if gl > 0 else None,
        "expectancy": round(statistics.mean(samples), 4),
    }


def run_monte_carlo(
    *,
    samples: list[float] | None = None,
    sample_mode: str = "r",
    win_rate: float | None = None,
    avg_win_r: float = 1.8,
    avg_loss_r: float = 1.0,
    win_std_r: float = 0.0,
    loss_std_r: float = 0.0,
    fee_drag_r: float = 0.0,
    start_equity: float = 9911.70,
    target_equity: float = 11000.0,
    breach_floor: float = 9400.0,
    safety_floor: float = 9500.0,
    risk_usd: float = 75.0,
    throttle_below_dd: float = 300.0,
    throttle_factor: float = 0.5,
    taper_above_equity: float = 10750.0,
    taper_factor: float = 0.5,
    daily_loss_cap: float = 0.0,
    trades_per_day: int = 3,
    paths: int = 10000,
    max_trades: int = 500,
    seed: int = 42,
    eval_cost: float = 0.0,
) -> dict[str, Any]:
    """Simulate Vest Capital evaluation paths against static drawdown and profit target barriers."""
    if start_equity <= breach_floor:
        raise ValueError("start_equity must be above breach_floor.")
    if start_equity >= target_equity:
        raise ValueError("start_equity must be below target_equity.")
    if samples is None and win_rate is None:
        raise ValueError("Provide either empirical samples or parametric win_rate.")
    if win_rate is not None and not (0.0 < win_rate < 1.0):
        raise ValueError("win_rate must be between 0 and 1.")

    rng = random.Random(seed)
    passed = 0
    breached = 0
    unresolved = 0
    safety_hits = 0

    pass_trades: list[float] = []
    breach_trades: list[float] = []
    max_dds_from_start: list[float] = []
    max_dds_from_peak: list[float] = []
    max_loss_streaks: list[float] = []
    final_equities: list[float] = []

    use_empirical = samples is not None
    n_samples = len(samples) if samples is not None else 0

    for _ in range(paths):
        eq = start_equity
        peak = start_equity
        min_eq = start_equity
        max_peak_dd = 0.0
        cur_streak = 0
        best_streak = 0
        hit_safety = False
        day_pnl = 0.0
        day_trades = 0
        outcome = "unresolved"

        for step in range(1, max_trades + 1):
            if daily_loss_cap > 0 and day_trades >= trades_per_day:
                day_pnl = 0.0
                day_trades = 0

            if use_empirical:
                raw = samples[rng.randrange(n_samples)]  # type: ignore[index]
            else:
                if rng.random() < win_rate:  # type: ignore[operator]
                    r_val = rng.gauss(avg_win_r, win_std_r) if win_std_r > 0 else avg_win_r
                    raw = max(0.05, r_val) - fee_drag_r
                else:
                    l_val = rng.gauss(avg_loss_r, loss_std_r) if loss_std_r > 0 else avg_loss_r
                    raw = -max(0.05, l_val) - fee_drag_r

            if sample_mode == "r":
                eff_r = risk_usd
                if throttle_below_dd > 0 and (eq - breach_floor) < throttle_below_dd:
                    eff_r *= throttle_factor
                elif taper_above_equity > 0 and eq >= taper_above_equity:
                    eff_r *= taper_factor
                pnl = raw * eff_r
            else:
                pnl = raw

            eq += pnl
            day_pnl += pnl
            day_trades += 1

            if pnl <= 0:
                cur_streak += 1
                if cur_streak > best_streak:
                    best_streak = cur_streak
            else:
                cur_streak = 0

            if eq > peak:
                peak = eq
            if eq < min_eq:
                min_eq = eq
            if (peak - eq) > max_peak_dd:
                max_peak_dd = peak - eq
            if safety_floor > breach_floor and eq <= safety_floor:
                hit_safety = True

            if eq <= breach_floor:
                outcome = "breach"
                breached += 1
                breach_trades.append(float(step))
                break
            if eq >= target_equity:
                outcome = "pass"
                passed += 1
                pass_trades.append(float(step))
                break

            if daily_loss_cap > 0 and day_pnl <= -daily_loss_cap:
                day_pnl = 0.0
                day_trades = 0

        if outcome == "unresolved":
            unresolved += 1
        if hit_safety:
            safety_hits += 1

        max_dds_from_start.append(max(0.0, start_equity - min_eq))
        max_dds_from_peak.append(max_peak_dd)
        max_loss_streaks.append(float(best_streak))
        final_equities.append(eq)

    pass_trades.sort()
    breach_trades.sort()
    max_dds_from_start.sort()
    max_dds_from_peak.sort()
    max_loss_streaks.sort()

    pass_rate = (passed / paths) * 100.0
    breach_rate = (breached / paths) * 100.0
    safety_rate = (safety_hits / paths) * 100.0
    exp_attempts = (100.0 / pass_rate) if pass_rate > 0 else None

    if use_empirical:
        input_info = {"kind": "empirical", "mode": sample_mode, **_sample_summary(samples)}  # type: ignore[arg-type]
    else:
        exp_r = (win_rate * avg_win_r) - ((1.0 - win_rate) * avg_loss_r) - fee_drag_r  # type: ignore[operator]
        pf = (win_rate * avg_win_r) / ((1.0 - win_rate) * avg_loss_r)  # type: ignore[operator]
        input_info = {
            "kind": "parametric",
            "mode": "r",
            "win_rate_pct": round(win_rate * 100.0, 2),  # type: ignore[operator]
            "avg_win": avg_win_r,
            "avg_loss": -avg_loss_r,
            "fee_drag_r": fee_drag_r,
            "profit_factor": round(pf, 3),
            "expectancy": round(exp_r, 4),
        }

    return {
        "input": input_info,
        "config": {
            "start_equity": start_equity,
            "target_equity": target_equity,
            "breach_floor": breach_floor,
            "safety_floor": safety_floor,
            "risk_usd": risk_usd,
            "throttle_below_dd": throttle_below_dd,
            "throttle_factor": throttle_factor,
            "taper_above_equity": taper_above_equity,
            "taper_factor": taper_factor,
            "daily_loss_cap": daily_loss_cap,
            "paths": paths,
            "max_trades": max_trades,
        },
        "results": {
            "pass_rate_pct": round(pass_rate, 2),
            "breach_rate_pct": round(breach_rate, 2),
            "unresolved_rate_pct": round((unresolved / paths) * 100.0, 2),
            "safety_cushion_hit_pct": round(safety_rate, 2),
            "median_trades_to_pass": _percentile(pass_trades, 50),
            "p25_trades_to_pass": _percentile(pass_trades, 25),
            "p75_trades_to_pass": _percentile(pass_trades, 75),
            "p90_trades_to_pass": _percentile(pass_trades, 90),
            "median_trades_to_breach": _percentile(breach_trades, 50),
            "median_max_dd_start": round(_percentile(max_dds_from_start, 50) or 0.0, 2),
            "p95_max_dd_start": round(_percentile(max_dds_from_start, 95) or 0.0, 2),
            "median_max_dd_peak": round(_percentile(max_dds_from_peak, 50) or 0.0, 2),
            "p95_max_dd_peak": round(_percentile(max_dds_from_peak, 95) or 0.0, 2),
            "median_loss_streak": int(_percentile(max_loss_streaks, 50) or 0),
            "p95_loss_streak": int(_percentile(max_loss_streaks, 95) or 0),
            "p99_loss_streak": int(_percentile(max_loss_streaks, 99) or 0),
            "mean_final_equity": round(statistics.mean(final_equities), 2),
            "expected_attempts_per_pass": round(exp_attempts, 2) if exp_attempts else None,
            "expected_cost_per_pass_usd": round(exp_attempts * eval_cost, 2) if (exp_attempts and eval_cost > 0) else None,
        },
    }


def format_report(res: dict[str, Any]) -> str:
    inp = res["input"]
    cfg = res["config"]
    out = res["results"]
    unit = "R" if inp["mode"] == "r" else "$"
    lines = [
        "=== Vest Capital Eval-Pass Monte Carlo Simulation ===",
        f"Barriers: Start=${cfg['start_equity']:,.2f} -> Target=${cfg['target_equity']:,.2f} "
        f"(+${cfg['target_equity'] - cfg['start_equity']:,.2f}) | Static Breach=${cfg['breach_floor']:,.2f} "
        f"(-${cfg['start_equity'] - cfg['breach_floor']:,.2f})",
        f"Sizing:   1R=${cfg['risk_usd']:.2f} | Throttle<{cfg['throttle_below_dd']:.0f}x{cfg['throttle_factor']} | "
        f"Taper>={cfg['taper_above_equity']:.0f}x{cfg['taper_factor']} | Paths={cfg['paths']:,}",
        f"Input:    {inp['kind']} ({inp['mode']}) | WR={inp['win_rate_pct']:.1f}% | "
        f"AvgWin={inp['avg_win']:+.2f}{unit} | AvgLoss={inp['avg_loss']:+.2f}{unit} | "
        f"PF={inp['profit_factor']} | Exp={inp['expectancy']:+.3f}{unit}",
        "--- Outcomes ---",
        f"  Pass Rate:           {out['pass_rate_pct']:.2f}%",
        f"  Hard Breach Rate:    {out['breach_rate_pct']:.2f}%  (Safety Floor <=${cfg['safety_floor']:,.0f}: {out['safety_cushion_hit_pct']:.2f}%)",
        f"  Unresolved (>{cfg['max_trades']}t): {out['unresolved_rate_pct']:.2f}%",
        f"  Trades to Pass:      median={out['median_trades_to_pass']} (p25={out['p25_trades_to_pass']}, p75={out['p75_trades_to_pass']}, p90={out['p90_trades_to_pass']})",
        f"  Trades to Breach:    median={out['median_trades_to_breach']}",
        f"  Max DD (vs Start):   median=${out['median_max_dd_start']:.2f} | p95=${out['p95_max_dd_start']:.2f}",
        f"  Max DD (Peak-Val):   median=${out['median_max_dd_peak']:.2f} | p95=${out['p95_max_dd_peak']:.2f}",
        f"  Max Loss Streak:     median={out['median_loss_streak']} | p95={out['p95_loss_streak']} | p99={out['p99_loss_streak']}",
    ]
    if out["expected_attempts_per_pass"] is not None:
        cost_part = (
            f" | Est. Cost/Pass=${out['expected_cost_per_pass_usd']:.2f}"
            if out["expected_cost_per_pass_usd"] is not None
            else ""
        )
        lines.append(f"  Attempts per Pass:   {out['expected_attempts_per_pass']:.2f}{cost_part}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate eval-pass vs. static breach probabilities.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--win-rate", type=float, default=None, help="Parametric win rate (0..1, e.g. 0.48).")
    src.add_argument("--trades-csv", type=str, default=None, help="Backtester output trades CSV.")
    src.add_argument("--journal", type=str, default=None, help="Trade journal CSV path.")

    parser.add_argument("--avg-win-r", type=float, default=1.8, help="Parametric average win in R.")
    parser.add_argument("--avg-loss-r", type=float, default=1.0, help="Parametric average loss in R (positive).")
    parser.add_argument("--win-std-r", type=float, default=0.0, help="Optional win R standard deviation.")
    parser.add_argument("--loss-std-r", type=float, default=0.0, help="Optional loss R standard deviation.")
    parser.add_argument("--fee-drag-r", type=float, default=0.0, help="Per-trade fee+funding drag in R.")

    parser.add_argument("--origin", default="all", choices=("all", "discretionary", "semi_auto", "systematic"))
    parser.add_argument("--strategy", default="", help="Optional strategy_id filter for --journal.")
    parser.add_argument("--mode", default="auto", choices=("auto", "r", "pnl"), help="Sample metric (r or pnl).")

    parser.add_argument("--start-equity", type=float, default=9911.70, help="Starting account equity (default: 9911.70).")
    parser.add_argument("--target-equity", type=float, default=11000.0, help="Pass target equity (default: 11000).")
    parser.add_argument("--breach-floor", type=float, default=9400.0, help="Static breach floor (default: 9400).")
    parser.add_argument("--safety-floor", type=float, default=9500.0, help="Internal safety cushion (default: 9500).")
    parser.add_argument("--risk-usd", type=float, default=75.0, help="1R risk in USD (default: 75).")
    parser.add_argument("--throttle-below-dd", type=float, default=300.0, help="Halve 1R when DD left < X (0=off).")
    parser.add_argument("--throttle-factor", type=float, default=0.5, help="Throttle multiplier (default: 0.5).")
    parser.add_argument("--taper-above-equity", type=float, default=10750.0, help="Taper 1R above equity X (0=off).")
    parser.add_argument("--taper-factor", type=float, default=0.5, help="Taper multiplier (default: 0.5).")
    parser.add_argument("--daily-loss-cap", type=float, default=0.0, help="Optional daily loss cap USD (0=off).")
    parser.add_argument("--trades-per-day", type=int, default=3, help="Simulated trades per day for daily cap.")
    parser.add_argument("--paths", type=int, default=10000, help="Number of Monte Carlo paths (default: 10000).")
    parser.add_argument("--max-trades", type=int, default=500, help="Max trades per path (default: 500).")
    parser.add_argument("--seed", type=int, default=42, help="PRNG seed.")
    parser.add_argument("--eval-cost", type=float, default=0.0, help="Optional eval fee USD to compute cost/pass.")
    parser.add_argument("--sweep-risk", default="", help="Comma-separated 1R values to sweep (e.g. 50,75,100,125).")
    parser.add_argument("--json-out", default="", help="Optional path to save simulation JSON results.")

    args = parser.parse_args()
    try:
        samples = None
        sample_mode = "r"
        if args.trades_csv:
            sample_mode = "r" if args.mode == "auto" else args.mode
            samples, skipped = load_trades_csv(Path(args.trades_csv), mode=sample_mode)
            if not samples:
                raise ValueError(f"No valid {sample_mode} samples found in {args.trades_csv}.")
            if skipped:
                print(f"Warning: skipped {skipped} row(s) missing {sample_mode}.", file=sys.stderr)
        elif args.journal:
            samples, sample_mode, skipped = load_journal_trades(
                Path(args.journal), origin=args.origin, strategy=args.strategy, mode=args.mode
            )
            if skipped:
                print(
                    f"Warning: skipped {skipped} unstopped/incomplete journal trade(s) in {sample_mode} mode.",
                    file=sys.stderr,
                )

        if args.sweep_risk:
            risks = [float(x.strip()) for x in args.sweep_risk.split(",") if x.strip()]
            sweep_results = []
            print("Risk_USD | Pass%   | Breach% | Cushion% | MedPassTr | p95_DD_Start | p95_Streak")
            print("-" * 78)
            for r_usd in risks:
                res = run_monte_carlo(
                    samples=samples,
                    sample_mode=sample_mode,
                    win_rate=args.win_rate,
                    avg_win_r=args.avg_win_r,
                    avg_loss_r=args.avg_loss_r,
                    win_std_r=args.win_std_r,
                    loss_std_r=args.loss_std_r,
                    fee_drag_r=args.fee_drag_r,
                    start_equity=args.start_equity,
                    target_equity=args.target_equity,
                    breach_floor=args.breach_floor,
                    safety_floor=args.safety_floor,
                    risk_usd=r_usd,
                    throttle_below_dd=args.throttle_below_dd,
                    throttle_factor=args.throttle_factor,
                    taper_above_equity=args.taper_above_equity,
                    taper_factor=args.taper_factor,
                    daily_loss_cap=args.daily_loss_cap,
                    trades_per_day=args.trades_per_day,
                    paths=args.paths,
                    max_trades=args.max_trades,
                    seed=args.seed,
                    eval_cost=args.eval_cost,
                )
                sweep_results.append(res)
                o = res["results"]
                print(
                    f"${r_usd:6.2f} | {o['pass_rate_pct']:6.2f}% | {o['breach_rate_pct']:6.2f}% | "
                    f"{o['safety_cushion_hit_pct']:7.2f}% | {str(o['median_trades_to_pass']):9s} | "
                    f"${o['p95_max_dd_start']:11.2f} | {o['p95_loss_streak']}"
                )
            if args.json_out:
                Path(args.json_out).write_text(json.dumps(sweep_results, indent=2))
            return

        res = run_monte_carlo(
            samples=samples,
            sample_mode=sample_mode,
            win_rate=args.win_rate,
            avg_win_r=args.avg_win_r,
            avg_loss_r=args.avg_loss_r,
            win_std_r=args.win_std_r,
            loss_std_r=args.loss_std_r,
            fee_drag_r=args.fee_drag_r,
            start_equity=args.start_equity,
            target_equity=args.target_equity,
            breach_floor=args.breach_floor,
            safety_floor=args.safety_floor,
            risk_usd=args.risk_usd,
            throttle_below_dd=args.throttle_below_dd,
            throttle_factor=args.throttle_factor,
            taper_above_equity=args.taper_above_equity,
            taper_factor=args.taper_factor,
            daily_loss_cap=args.daily_loss_cap,
            trades_per_day=args.trades_per_day,
            paths=args.paths,
            max_trades=args.max_trades,
            seed=args.seed,
            eval_cost=args.eval_cost,
        )
        print(format_report(res))
        if args.json_out:
            Path(args.json_out).write_text(json.dumps(res, indent=2))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
