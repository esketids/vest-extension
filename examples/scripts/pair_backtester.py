#!/usr/bin/env python3
"""Relative-strength & pair-spread backtester for Vest using Yahoo Finance / CSV proxies + Monte Carlo."""

import argparse
import csv
import datetime as dt
import math
from pathlib import Path
import statistics
import sys
from typing import Any

import backtester as bt
import monte_carlo_eval as mc

RESEARCH_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = RESEARCH_DIR / "backtests"

PRESET_PAIRS: list[tuple[str, str]] = [
    ("NDX-USD-PERP", "SPX-USD-PERP"),
    ("NDX-USD-PERP", "YM-USD-PERP"),
    ("GC-PERP", "SI-PERP"),
    ("EUR-USD-PERP", "GBP-USD-PERP"),
    ("AUD-USD-PERP", "NZD-USD-PERP"),
    ("BTC-PERP", "ETH-PERP"),
    ("BTC-PERP", "SOL-PERP"),
    ("NVDA-USD-PERP", "AMD-USD-PERP"),
    ("NVDA-USD-PERP", "QQQ-USD-PERP"),
    ("META-USD-PERP", "MSFT-USD-PERP"),
]


def align_bars(bars_a: list[dict[str, Any]], bars_b: list[dict[str, Any]], interval: str) -> list[dict[str, Any]]:
    """Inner-join two bar series by date (for daily+) or exact UTC timestamp (for intraday)."""
    use_date = interval.lower() in ("1d", "5d", "1wk", "1mo", "3mo")
    key_fn = (lambda b: b["ts_utc"][:10]) if use_date else (lambda b: int(b["ts"]))
    map_b = {key_fn(b): b for b in bars_b}
    aligned = []
    for ba in bars_a:
        bb = map_b.get(key_fn(ba))
        if bb is None:
            continue
        if ba["close"] <= 0 or bb["close"] <= 0 or ba["open"] <= 0 or bb["open"] <= 0:
            continue
        aligned.append({
            "ts": ba["ts"],
            "ts_utc": ba["ts_utc"],
            "a": ba,
            "b": bb,
            "spread_close": math.log(ba["close"] / bb["close"]),
            "spread_open": math.log(ba["open"] / bb["open"]),
        })
    return aligned


def compute_pair_diagnostics(
    aligned: list[dict[str, Any]], specs_a: dict[str, Any], specs_b: dict[str, Any]
) -> dict[str, Any]:
    """Compute return correlation, OU mean-reversion half-life, annualized vol, and funding carry."""
    ret_a = [math.log(aligned[i]["a"]["close"] / aligned[i - 1]["a"]["close"]) for i in range(1, len(aligned))]
    ret_b = [math.log(aligned[i]["b"]["close"] / aligned[i - 1]["b"]["close"]) for i in range(1, len(aligned))]
    n = len(ret_a)

    corr = 0.0
    if n >= 2:
        ma, mb = statistics.mean(ret_a), statistics.mean(ret_b)
        sa, sb = statistics.stdev(ret_a), statistics.stdev(ret_b)
        if sa > 0 and sb > 0:
            corr = sum((ret_a[i] - ma) * (ret_b[i] - mb) for i in range(n)) / ((n - 1) * sa * sb)

    spreads = [x["spread_close"] for x in aligned]
    # AR(1) OLS: delta_s = alpha + beta * s_{t-1}
    half_life: float | None = None
    if len(spreads) >= 20:
        sx = spreads[:-1]
        sy = [spreads[i] - spreads[i - 1] for i in range(1, len(spreads))]
        mx, my = statistics.mean(sx), statistics.mean(sy)
        denom = sum((x - mx) ** 2 for x in sx)
        if denom > 0:
            beta = sum((sx[i] - mx) * (sy[i] - my) for i in range(len(sx))) / denom
            if beta < -1e-6:
                half_life = round(-math.log(2.0) / beta, 1)

    dts = sorted(aligned[i]["ts"] - aligned[i - 1]["ts"] for i in range(1, len(aligned)) if aligned[i]["ts"] > aligned[i - 1]["ts"])
    med_dt = dts[len(dts) // 2] if dts else 86400.0
    bars_per_year = 252.0 if med_dt >= 80000 else (252.0 * max(1.0, (6.5 * 3600.0) / med_dt))
    ds = [spreads[i] - spreads[i - 1] for i in range(1, len(spreads))]
    ann_vol_pct = (statistics.stdev(ds) * math.sqrt(bars_per_year) * 100.0) if len(ds) >= 2 else 0.0

    # Net carry in bps/day for equal-weight Long A / Short B
    carry_bps_day = 24.0 * 10000.0 * 0.5 * (specs_b["funding_rate_1h"] - specs_a["funding_rate_1h"])

    return {
        "aligned_bars": len(aligned),
        "corr": round(corr, 3),
        "half_life_bars": half_life,
        "ann_spread_vol_pct": round(ann_vol_pct, 2),
        "carry_long_a_bps_day": round(carry_bps_day, 2),
    }


def _compute_ema(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _rolling_mean_std(values: list[float], lookback: int) -> tuple[list[float | None], list[float | None]]:
    means: list[float | None] = [None] * len(values)
    stds: list[float | None] = [None] * len(values)
    for i in range(lookback - 1, len(values)):
        win = values[i - lookback + 1 : i + 1]
        means[i] = statistics.mean(win)
        stds[i] = statistics.stdev(win) if len(win) >= 2 else 0.0
    return means, stds


def run_pair_backtest(
    aligned: list[dict[str, Any]],
    specs_a: dict[str, Any],
    specs_b: dict[str, Any],
    args: argparse.Namespace,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if len(aligned) < max(args.lookback, args.slow_ema) + 5:
        raise ValueError(
            f"Too few aligned bars ({len(aligned)}) for {specs_a['symbol']}/{specs_b['symbol']}."
        )

    diag = compute_pair_diagnostics(aligned, specs_a, specs_b)
    spreads = [x["spread_close"] for x in aligned]
    ret_a = [0.0] + [math.log(aligned[i]["a"]["close"] / aligned[i - 1]["a"]["close"]) for i in range(1, len(aligned))]
    ret_b = [0.0] + [math.log(aligned[i]["b"]["close"] / aligned[i - 1]["b"]["close"]) for i in range(1, len(aligned))]

    means, stds = _rolling_mean_std(spreads, args.lookback)
    z_scores: list[float | None] = [
        ((spreads[i] - means[i]) / stds[i]) if (means[i] is not None and stds[i] and stds[i] > 0) else None
        for i in range(len(spreads))
    ]
    fast_ema = _compute_ema(spreads, args.fast_ema)
    slow_ema = _compute_ema(spreads, args.slow_ema)
    spread_changes = [0.0] + [abs(spreads[i] - spreads[i - 1]) for i in range(1, len(spreads))]
    spread_atr = _compute_ema(spread_changes, 14)

    fee_a_entry = 0.0 if args.entry_mode == "maker" else specs_a["taker_fee"]
    fee_b_entry = 0.0 if args.entry_mode == "maker" else specs_b["taker_fee"]
    fee_a_tp = 0.0 if args.tp_mode == "maker" else specs_a["taker_fee"]
    fee_b_tp = 0.0 if args.tp_mode == "maker" else specs_b["taker_fee"]
    slip = args.slippage_bps / 10000.0

    equity = args.start_equity
    peak_eq = equity
    max_dd = 0.0
    breached_floor = False
    passed_target = False

    pending: tuple[str, int] | None = None
    open_pos: dict[str, Any] | None = None
    trades: list[dict[str, Any]] = []
    pair_label = f"{specs_a['symbol']}/{specs_b['symbol']}"

    for i, bar in enumerate(aligned):
        pa_o, pb_o = bar["a"]["open"], bar["b"]["open"]
        pa_c, pb_c = bar["a"]["close"], bar["b"]["close"]

        # 1. Fill pending entry at bar i open (no lookahead)
        if open_pos is None and pending is not None:
            direction, sig_idx = pending
            pending = None
            win_start = max(1, i - args.lookback + 1)
            va = statistics.stdev(ret_a[win_start : i + 1]) if (i - win_start + 1) >= 2 else 0.0
            vb = statistics.stdev(ret_b[win_start : i + 1]) if (i - win_start + 1) >= 2 else 0.0

            if args.sizing == "vol_parity" and va > 0 and vb > 0:
                inv_a, inv_b = 1.0 / va, 1.0 / vb
                wa = inv_a / (inv_a + inv_b)
                wb = 1.0 - wa
            else:
                wa, wb = 0.5, 0.5

            if direction == "long_a_short_b":
                port_rets = [wa * ret_a[k] - wb * ret_b[k] for k in range(win_start, i + 1)]
                entry_a = pa_o * (1.0 + (slip if args.entry_mode == "taker" else 0.0))
                entry_b = pb_o * (1.0 - (slip if args.entry_mode == "taker" else 0.0))
            else:
                port_rets = [-wa * ret_a[k] + wb * ret_b[k] for k in range(win_start, i + 1)]
                entry_a = pa_o * (1.0 - (slip if args.entry_mode == "taker" else 0.0))
                entry_b = pb_o * (1.0 + (slip if args.entry_mode == "taker" else 0.0))

            port_std = statistics.stdev(port_rets) if len(port_rets) >= 2 else 0.0
            if args.strategy == "pair_mean_reversion":
                z_dist = max(0.5, args.sl_z - abs(z_scores[sig_idx] or args.entry_z))
                stop_port_move = max(1e-5, z_dist * port_std)
            else:
                stop_port_move = max(1e-5, args.atr_sl * (spread_atr[sig_idx] or 0.005) * 0.5)

            gross_notional = min(args.max_gross_notional, args.risk_usd / stop_port_move)
            notional_a = gross_notional * wa
            notional_b = gross_notional * wb
            qty_a = notional_a / entry_a
            qty_b = notional_b / entry_b
            planned_risk = round(gross_notional * stop_port_move, 2)

            entry_fee = notional_a * fee_a_entry + notional_b * fee_b_entry
            open_pos = {
                "direction": direction,
                "entry_idx": i,
                "entry_ts": bar["ts"],
                "entry_utc": bar["ts_utc"],
                "entry_a": entry_a,
                "entry_b": entry_b,
                "qty_a": qty_a,
                "qty_b": qty_b,
                "notional_a": notional_a,
                "notional_b": notional_b,
                "planned_risk": max(1.0, planned_risk),
                "entry_fee": entry_fee,
                "entry_spread": bar["spread_open"],
                "stop_spread_move": max(1e-5, args.atr_sl * (spread_atr[sig_idx] or 0.005)),
                "tp_spread_move": max(1e-5, args.rr * args.atr_sl * (spread_atr[sig_idx] or 0.005)),
            }

        # 2. Check exit conditions on bar i close
        if open_pos is not None:
            direction = open_pos["direction"]
            hold_bars = i - open_pos["entry_idx"]
            z_cur = z_scores[i]

            if direction == "long_a_short_b":
                cur_gross = (pa_c - open_pos["entry_a"]) * open_pos["qty_a"] + (open_pos["entry_b"] - pb_c) * open_pos["qty_b"]
            else:
                cur_gross = (open_pos["entry_a"] - pa_c) * open_pos["qty_a"] + (pb_c - open_pos["entry_b"]) * open_pos["qty_b"]

            exit_reason = ""
            is_tp_exit = False

            if args.strategy == "pair_mean_reversion" and z_cur is not None:
                if direction == "long_a_short_b":
                    if z_cur >= -args.exit_z:
                        exit_reason, is_tp_exit = "TP", True
                    elif z_cur <= -args.sl_z:
                        exit_reason = "SL_Z"
                else:
                    if z_cur <= args.exit_z:
                        exit_reason, is_tp_exit = "TP", True
                    elif z_cur >= args.sl_z:
                        exit_reason = "SL_Z"
            elif args.strategy == "rs_momentum":
                s_move = (bar["spread_close"] - open_pos["entry_spread"]) * (1.0 if direction == "long_a_short_b" else -1.0)
                if s_move <= -open_pos["stop_spread_move"]:
                    exit_reason = "SL_ATR"
                elif s_move >= open_pos["tp_spread_move"]:
                    exit_reason, is_tp_exit = "TP", True

            if not exit_reason and cur_gross <= -1.25 * open_pos["planned_risk"]:
                exit_reason = "SL_USD"
            elif not exit_reason and hold_bars >= args.max_hold_bars:
                exit_reason = "TIME"
            elif not exit_reason and i == len(aligned) - 1:
                exit_reason = "EOD"

            if exit_reason:
                use_maker = is_tp_exit and args.tp_mode == "maker"
                ex_slip = 0.0 if use_maker else slip
                if direction == "long_a_short_b":
                    exit_a = pa_c * (1.0 - ex_slip)
                    exit_b = pb_c * (1.0 + ex_slip)
                    gross = (exit_a - open_pos["entry_a"]) * open_pos["qty_a"] + (open_pos["entry_b"] - exit_b) * open_pos["qty_b"]
                    signed_funding = (
                        open_pos["notional_b"] * specs_b["funding_rate_1h"] - open_pos["notional_a"] * specs_a["funding_rate_1h"]
                    )
                else:
                    exit_a = pa_c * (1.0 + ex_slip)
                    exit_b = pb_c * (1.0 - ex_slip)
                    gross = (open_pos["entry_a"] - exit_a) * open_pos["qty_a"] + (exit_b - open_pos["entry_b"]) * open_pos["qty_b"]
                    signed_funding = (
                        open_pos["notional_a"] * specs_a["funding_rate_1h"] - open_pos["notional_b"] * specs_b["funding_rate_1h"]
                    )

                fee_a_ex = fee_a_tp if is_tp_exit else specs_a["taker_fee"]
                fee_b_ex = fee_b_tp if is_tp_exit else specs_b["taker_fee"]
                exit_fee = (exit_a * open_pos["qty_a"]) * fee_a_ex + (exit_b * open_pos["qty_b"]) * fee_b_ex
                total_fees = open_pos["entry_fee"] + exit_fee

                hold_hours = max(0.0, (bar["ts"] - open_pos["entry_ts"]) / 3600.0)
                funding_usd = signed_funding * hold_hours
                net = gross - total_fees + funding_usd
                r_mult = net / open_pos["planned_risk"]

                equity += net
                peak_eq = max(peak_eq, equity)
                max_dd = max(max_dd, peak_eq - equity)
                if equity <= args.breach_floor:
                    breached_floor = True
                if equity >= args.target_equity:
                    passed_target = True

                trades.append({
                    "trade_num": len(trades) + 1,
                    "pair": pair_label,
                    "leg_a": specs_a["symbol"],
                    "leg_b": specs_b["symbol"],
                    "strategy_id": args.strategy,
                    "direction": direction,
                    "entry_utc": open_pos["entry_utc"],
                    "exit_utc": bar["ts_utc"],
                    "hold_hours": round(hold_hours, 2),
                    "entry_a": round(open_pos["entry_a"], 6),
                    "exit_a": round(exit_a, 6),
                    "entry_b": round(open_pos["entry_b"], 6),
                    "exit_b": round(exit_b, 6),
                    "notional_a": round(open_pos["notional_a"], 2),
                    "notional_b": round(open_pos["notional_b"], 2),
                    "exit_reason": exit_reason,
                    "planned_risk_usd": round(open_pos["planned_risk"], 2),
                    "fees_usd": round(total_fees, 4),
                    "funding_usd": round(funding_usd, 4),
                    "gross_pnl_usd": round(gross, 4),
                    "net_pnl_usd": round(net, 4),
                    "r_multiple": round(r_mult, 4),
                    "equity_after": round(equity, 2),
                })
                open_pos = None

        # 3. Generate signal on bar i close if flat
        if open_pos is None and pending is None and i < len(aligned) - 1:
            if args.strategy == "pair_mean_reversion":
                z_cur = z_scores[i]
                z_prev = z_scores[i - 1] if i > 0 else None
                if z_cur is not None:
                    if args.confirm_turn and z_prev is not None:
                        if z_prev <= -args.entry_z and z_cur > z_prev:
                            pending = ("long_a_short_b", i)
                        elif z_prev >= args.entry_z and z_cur < z_prev:
                            pending = ("short_a_long_b", i)
                    else:
                        if z_cur <= -args.entry_z:
                            pending = ("long_a_short_b", i)
                        elif z_cur >= args.entry_z:
                            pending = ("short_a_long_b", i)
            elif args.strategy == "rs_momentum" and i >= max(args.lookback, args.slow_ema):
                hi = max(spreads[i - args.lookback : i])
                lo = min(spreads[i - args.lookback : i])
                if spreads[i] > hi and fast_ema[i] > slow_ema[i]:
                    pending = ("long_a_short_b", i)
                elif spreads[i] < lo and fast_ema[i] < slow_ema[i]:
                    pending = ("short_a_long_b", i)

    wins = [t["net_pnl_usd"] for t in trades if t["net_pnl_usd"] > 0]
    losses = [t["net_pnl_usd"] for t in trades if t["net_pnl_usd"] <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    summary = {
        "pair": pair_label,
        **diag,
        "trades": len(trades),
        "win_rate_pct": round((len(wins) / len(trades)) * 100.0, 1) if trades else 0.0,
        "gross_pnl": round(sum(t["gross_pnl_usd"] for t in trades), 2),
        "fees": round(sum(t["fees_usd"] for t in trades), 2),
        "funding": round(sum(t["funding_usd"] for t in trades), 2),
        "net_pnl": round(sum(t["net_pnl_usd"] for t in trades), 2),
        "profit_factor": round(gw / gl, 2) if gl > 0 else (float("inf") if gw > 0 else 0.0),
        "expectancy_usd": round(sum(t["net_pnl_usd"] for t in trades) / len(trades), 2) if trades else 0.0,
        "expectancy_r": round(sum(t["r_multiple"] for t in trades) / len(trades), 3) if trades else 0.0,
        "max_dd_usd": round(max_dd, 2),
        "end_equity": round(equity, 2),
        "breached_floor": breached_floor,
        "passed_target": passed_target,
    }
    return trades, summary


def write_pair_trades_csv(path: Path, trades: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "trade_num", "pair", "leg_a", "leg_b", "strategy_id", "direction", "entry_utc", "exit_utc",
        "hold_hours", "entry_a", "exit_a", "entry_b", "exit_b", "notional_a", "notional_b",
        "exit_reason", "planned_risk_usd", "fees_usd", "funding_usd", "gross_pnl_usd",
        "net_pnl_usd", "r_multiple", "equity_after",
    ]
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(trades)
    tmp.replace(path)


def _resolve_pairs(args: argparse.Namespace, all_specs: dict[str, dict[str, Any]]) -> list[tuple[str, str]]:
    if args.leg_a or args.leg_b:
        if not (args.leg_a and args.leg_b):
            raise ValueError("Provide both --leg-a and --leg-b.")
        return [(args.leg_a.strip().upper(), args.leg_b.strip().upper())]
    if args.pairs:
        out = []
        for item in args.pairs.split(","):
            item = item.strip()
            if not item:
                continue
            parts = item.split(":")
            if len(parts) != 2:
                raise ValueError(f"Invalid pair {item!r}; expected LEG_A:LEG_B.")
            out.append((parts[0].strip().upper(), parts[1].strip().upper()))
        return out
    if args.preset_pairs:
        return PRESET_PAIRS
    if args.theme:
        q = args.theme.strip().lower()
        syms = [
            s for s, info in sorted(all_specs.items())
            if q in info.get("sector_theme", "").lower() and not info.get("yahoo_finance_ticker", "").startswith("N/A")
        ]
        if len(syms) < 2:
            raise ValueError(f"Need >= 2 public symbols matching --theme {args.theme!r}, found {syms}.")
        return [(syms[i], syms[j]) for i in range(len(syms)) for j in range(i + 1, len(syms))]
    raise ValueError("Provide --leg-a/--leg-b, --pairs, --preset-pairs, or --theme.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backtest Relative Strength & Pair Spread strategies using Yahoo Finance / CSV proxies + Monte Carlo."
    )
    tgt = parser.add_argument_group("Pair selection")
    tgt.add_argument("--leg-a", help="First leg Vest symbol (e.g. NDX-USD-PERP).")
    tgt.add_argument("--leg-b", help="Second leg Vest symbol (e.g. SPX-USD-PERP).")
    tgt.add_argument("--pairs", help="Comma-separated pairs (e.g. NDX-USD-PERP:SPX-USD-PERP,GC-PERP:SI-PERP).")
    tgt.add_argument("--preset-pairs", action="store_true", help="Scan 10 curated liquid Vest pairs across themes.")
    tgt.add_argument("--theme", help="Generate all pairs within a sector_theme substring (e.g. Semiconductors).")

    parser.add_argument("--csv-a", default="", help="Optional CSV path override for --leg-a.")
    parser.add_argument("--csv-b", default="", help="Optional CSV path override for --leg-b.")
    parser.add_argument("--interval", default="1d", help="Yahoo Finance bar interval (default: 1d; e.g. 1h, 15m, 1d).")
    parser.add_argument("--range", dest="range_str", default="1y", help="Yahoo Finance range (default: 1y; e.g. 60d, 6mo, 1y).")
    parser.add_argument("--prepost", action="store_true", help="Include pre/post-market Yahoo Finance bars.")
    parser.add_argument("--refresh", action="store_true", help="Re-download Yahoo Finance bars instead of using cache.")

    parser.add_argument("--strategy", required=True, choices=("pair_mean_reversion", "rs_momentum"))
    parser.add_argument("--sizing", default="vol_parity", choices=("vol_parity", "dollar_neutral"))
    parser.add_argument("--risk-usd", type=float, default=75.0, help="Target 1R risk per pair trade (default: 75).")
    parser.add_argument("--max-gross-notional", type=float, default=30000.0, help="Max |LegA|+|LegB| notional (default: 30000).")
    parser.add_argument("--start-equity", type=float, default=9911.70, help="Starting equity (default: 9911.70).")
    parser.add_argument("--target-equity", type=float, default=11000.0, help="Pass target equity (default: 11000).")
    parser.add_argument("--breach-floor", type=float, default=9400.0, help="Static breach floor (default: 9400).")

    parser.add_argument("--entry-mode", default="maker", choices=("maker", "taker"))
    parser.add_argument("--tp-mode", default="maker", choices=("maker", "taker"))
    parser.add_argument("--slippage-bps", type=float, default=1.0)

    parser.add_argument("--lookback", type=int, default=20, help="Z-score / Donchian / vol window (default: 20).")
    parser.add_argument("--entry-z", type=float, default=2.0, help="Entry Z-score threshold (default: 2.0).")
    parser.add_argument("--exit-z", type=float, default=0.0, help="Exit Z-score threshold (default: 0.0).")
    parser.add_argument("--sl-z", type=float, default=3.5, help="Hard Z-score stop threshold (default: 3.5).")
    parser.add_argument("--confirm-turn", action="store_true", help="Wait for Z-score to hook back before entering.")
    parser.add_argument("--max-hold-bars", type=int, default=30, help="Time stop in aligned bars (default: 30).")
    parser.add_argument("--fast-ema", type=int, default=10, help="Fast EMA for rs_momentum (default: 10).")
    parser.add_argument("--slow-ema", type=int, default=30, help="Slow EMA for rs_momentum (default: 30).")
    parser.add_argument("--atr-sl", type=float, default=1.5, help="Spread ATR stop multiple for rs_momentum.")
    parser.add_argument("--rr", type=float, default=2.0, help="Target R:R for rs_momentum.")

    parser.add_argument("--out", default="", help="Output trades CSV path.")
    parser.add_argument("--run-mc", action="store_true", help="Run 10,000-path Monte Carlo simulation on output trades.")

    args = parser.parse_args()
    try:
        all_specs = bt.load_all_vest_specs()
        pairs = _resolve_pairs(args, all_specs)
        bar_cache: dict[str, list[dict[str, Any]]] = {}

        def get_bars(sym: str, csv_override: str = "") -> list[dict[str, Any]]:
            if csv_override:
                return bt.load_bars_csv(Path(csv_override))
            if sym not in bar_cache:
                sp = bt.get_vest_specs(sym, all_specs)
                bar_cache[sym] = bt.load_bars_yf(
                    sym, sp["yahoo_finance_ticker"], args.interval, args.range_str, args.prepost, args.refresh
                )
            return bar_cache[sym]

        all_trades: list[dict[str, Any]] = []
        summaries: list[dict[str, Any]] = []

        for leg_a, leg_b in pairs:
            sp_a = bt.get_vest_specs(leg_a, all_specs)
            sp_b = bt.get_vest_specs(leg_b, all_specs)
            try:
                bars_a = get_bars(leg_a, args.csv_a if len(pairs) == 1 else "")
                bars_b = get_bars(leg_b, args.csv_b if len(pairs) == 1 else "")
                aligned = align_bars(bars_a, bars_b, args.interval)
                trades, summary = run_pair_backtest(aligned, sp_a, sp_b, args)
                all_trades.extend(trades)
                summaries.append(summary)
            except Exception as pair_exc:
                print(f"Skipping {leg_a}/{leg_b}: {pair_exc}", file=sys.stderr)

        if not summaries:
            raise RuntimeError("No pairs completed backtesting.")

        for i, t in enumerate(all_trades, 1):
            t["trade_num"] = i

        tag = f"{pairs[0][0]}_{pairs[0][1]}" if len(pairs) == 1 else ("preset" if args.preset_pairs else "pairs")
        out_path = Path(args.out) if args.out else (DEFAULT_OUT_DIR / f"pair_{tag}_{args.strategy}_trades.csv")
        write_pair_trades_csv(out_path, all_trades)

        print(f"=== Pair Backtest ({args.strategy} | {args.sizing} | {args.interval} {args.range_str}) ===")
        summaries.sort(key=lambda s: (s["expectancy_r"], s["net_pnl"]), reverse=True)
        print("Pair                          | Bars | Corr  | HalfL | Tr | Win%  | Net $    | PF   | ExpR   | Carry(bps/d)")
        print("-" * 106)
        for s in summaries:
            hl = f"{s['half_life_bars']:.1f}" if s["half_life_bars"] is not None else "-"
            pf_s = "inf" if s["profit_factor"] == float("inf") else f"{s['profit_factor']:.2f}"
            print(
                f"{s['pair']:29s} | {s['aligned_bars']:4d} | {s['corr']:+5.2f} | {hl:5s} | {s['trades']:2d} | "
                f"{s['win_rate_pct']:4.1f}% | {s['net_pnl']:+8.2f} | {pf_s:4s} | {s['expectancy_r']:+6.3f} | {s['carry_long_a_bps_day']:+6.2f}"
            )

        if len(summaries) > 1 and all_trades:
            wins = [t["net_pnl_usd"] for t in all_trades if t["net_pnl_usd"] > 0]
            losses = [t["net_pnl_usd"] for t in all_trades if t["net_pnl_usd"] <= 0]
            pf_all = (sum(wins) / abs(sum(losses))) if losses else float("inf")
            exp_r_all = sum(t["r_multiple"] for t in all_trades) / len(all_trades)
            print(
                f"Combined Portfolio: {len(all_trades)} trades | Win%={(len(wins)/len(all_trades))*100:.1f}% | "
                f"Net=${sum(t['net_pnl_usd'] for t in all_trades):+.2f} | PF={pf_all:.2f} | ExpR={exp_r_all:+.3f}R"
            )
        print(f"Saved: {out_path}")

        if args.run_mc and all_trades:
            print()
            mc_res = mc.run_monte_carlo(
                samples=[t["r_multiple"] for t in all_trades],
                sample_mode="r",
                start_equity=args.start_equity,
                target_equity=args.target_equity,
                breach_floor=args.breach_floor,
                risk_usd=args.risk_usd,
            )
            print(mc.format_report(mc_res))
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
