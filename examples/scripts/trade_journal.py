#!/usr/bin/env python3
"""Trade journal CLI for tracking discretionary, semi-auto, and systematic Vest trades."""

import argparse
import csv
import datetime as dt
from pathlib import Path
import sys
from typing import Any

RESEARCH_DIR = Path(__file__).resolve().parent
ALL_CSV = RESEARCH_DIR / "vest_markets_all.csv"
FAV_CSV = RESEARCH_DIR / "vest_markets_favorites.csv"
DEFAULT_JOURNAL = RESEARCH_DIR / "trade_journal.csv"

JOURNAL_COLUMNS = [
    "trade_id",
    "account",
    "status",
    "trade_origin",
    "strategy_id",
    "symbol",
    "sector_theme",
    "side",
    "opened_at_utc",
    "closed_at_utc",
    "entry_price",
    "stop_loss",
    "take_profit",
    "exit_price",
    "quantity",
    "notional_usd",
    "planned_risk_usd",
    "execution_type",
    "fees_usd",
    "funding_usd",
    "gross_pnl_usd",
    "net_pnl_usd",
    "r_multiple",
    "rule_plan_followed",
    "regime_tag",
    "vest_position_id",
    "thesis",
    "post_trade_notes",
]

VALID_ORIGINS = ("discretionary", "semi_auto", "systematic")
VALID_SIDES = ("long", "short")
VALID_EXEC_TYPES = ("maker_alo", "maker_gtc", "taker_market", "taker_limit", "mixed")
VALID_RULE_STATUS = ("yes", "partial", "no", "n/a")


def _now_utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _to_float(val: Any) -> float | None:
    if val is None or str(val).strip() == "":
        return None
    return float(val)


def _fmt_num(val: float | None, decimals: int = 4) -> str:
    if val is None:
        return ""
    return f"{val:.{decimals}f}".rstrip("0").rstrip(".") if "." in f"{val:.{decimals}f}" else str(val)


def load_market_metadata() -> dict[str, dict[str, str]]:
    """Load symbol -> metadata (sector_theme, maker_fee, taker_fee, funding_rate_1h) from CSVs."""
    meta: dict[str, dict[str, str]] = {}
    for path in (FAV_CSV, ALL_CSV):
        if not path.exists():
            continue
        with path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                sym = (row.get("symbol") or "").strip().upper()
                if sym:
                    meta[sym] = row
    return meta


def read_journal(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        raise FileNotFoundError(f"Journal file not found: {path}. Run 'init' first.")
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_journal(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=JOURNAL_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({col: r.get(col, "") for col in JOURNAL_COLUMNS})
    tmp.replace(path)


def next_trade_id(rows: list[dict[str, str]], account: str) -> str:
    acct = account.strip().upper()
    prefix = f"{acct}-"
    max_num = 0
    for r in rows:
        tid = (r.get("trade_id") or "").strip()
        if tid.startswith(prefix):
            suffix = tid[len(prefix) :]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
    return f"{prefix}{max_num + 1:03d}"


def _compute_planned_risk(
    entry: float, qty: float, sl: float | None, risk_usd: float | None
) -> float | None:
    if risk_usd is not None:
        return round(risk_usd, 2)
    if sl is not None:
        return round(abs(entry - sl) * qty, 2)
    return None


def _compute_pnl(
    side: str,
    entry: float,
    exit_px: float,
    qty: float,
    fees: float,
    funding: float,
    planned_risk: float | None,
) -> tuple[float, float, float | None]:
    if side == "long":
        gross = (exit_px - entry) * qty
    else:
        gross = (entry - exit_px) * qty
    net = gross - fees + funding
    r_mult = round(net / planned_risk, 4) if (planned_risk is not None and planned_risk > 0) else None
    return round(gross, 4), round(net, 4), r_mult


def _build_open_row(
    rows: list[dict[str, str]], args: argparse.Namespace, market_meta: dict[str, dict[str, str]]
) -> dict[str, Any]:
    sym = args.symbol.strip().upper()
    acct = args.account.strip().upper()
    origin = args.origin
    strategy = args.strategy.strip() if args.strategy else ("discretionary" if origin == "discretionary" else "")
    if not strategy:
        raise ValueError(f"--strategy is required when --origin is {origin!r}.")

    entry = float(args.entry)
    qty = float(args.qty)
    if entry <= 0 or qty <= 0:
        raise ValueError("entry and qty must be positive.")

    sl = args.sl
    tp = args.tp
    planned_risk = _compute_planned_risk(entry, qty, sl, args.risk_usd)
    sector = market_meta.get(sym, {}).get("sector_theme", "")
    notional = round(entry * qty, 2)

    return {
        "trade_id": next_trade_id(rows, acct),
        "account": acct,
        "status": "open",
        "trade_origin": origin,
        "strategy_id": strategy,
        "symbol": sym,
        "sector_theme": sector,
        "side": args.side,
        "opened_at_utc": args.opened_at or _now_utc_iso(),
        "closed_at_utc": "",
        "entry_price": _fmt_num(entry, 6),
        "stop_loss": _fmt_num(sl, 6),
        "take_profit": _fmt_num(tp, 6),
        "exit_price": "",
        "quantity": _fmt_num(qty, 6),
        "notional_usd": f"{notional:.2f}",
        "planned_risk_usd": f"{planned_risk:.2f}" if planned_risk is not None else "",
        "execution_type": args.exec_type,
        "fees_usd": f"{float(args.fees):.6f}",
        "funding_usd": f"{float(args.funding):.6f}",
        "gross_pnl_usd": "",
        "net_pnl_usd": "",
        "r_multiple": "",
        "rule_plan_followed": "n/a",
        "regime_tag": args.regime or "",
        "vest_position_id": args.position_id or "",
        "thesis": args.thesis or "",
        "post_trade_notes": "",
    }


def cmd_init(args: argparse.Namespace) -> None:
    path = Path(args.journal)
    if path.exists() and not args.force:
        print(f"Journal already exists at {path} (pass --force to overwrite).")
        return
    write_journal(path, [])
    print(f"Initialized trade journal at {path} ({len(JOURNAL_COLUMNS)} columns).")


def cmd_log_open(args: argparse.Namespace) -> None:
    path = Path(args.journal)
    rows = read_journal(path) if path.exists() else []
    row = _build_open_row(rows, args, load_market_metadata())
    rows.append(row)
    write_journal(path, rows)
    print(
        f"Logged OPEN trade {row['trade_id']}: {row['trade_origin']} ({row['strategy_id']}) "
        f"{row['side'].upper()} {row['quantity']} {row['symbol']} @ {row['entry_price']} "
        f"(notional ${row['notional_usd']}, planned_risk=${row['planned_risk_usd'] or 'NONE'})."
    )


def cmd_log_close(args: argparse.Namespace) -> None:
    path = Path(args.journal)
    rows = read_journal(path)
    target = None
    for r in rows:
        if (r.get("trade_id") or "").strip().upper() == args.id.strip().upper():
            target = r
            break
    if target is None:
        raise ValueError(f"Trade ID {args.id!r} not found in {path}.")
    if target.get("status") == "closed":
        raise ValueError(f"Trade {args.id!r} is already closed.")

    entry = float(target["entry_price"])
    qty = float(target["quantity"])
    exit_px = float(args.exit)
    if exit_px <= 0:
        raise ValueError("exit price must be positive.")

    prev_fees = _to_float(target.get("fees_usd")) or 0.0
    fees = float(args.total_fees) if args.total_fees is not None else (prev_fees + float(args.fees))
    prev_funding = _to_float(target.get("funding_usd")) or 0.0
    funding = float(args.funding) if args.funding is not None else prev_funding
    planned_risk = _to_float(target.get("planned_risk_usd"))

    gross, net, r_mult = _compute_pnl(target["side"], entry, exit_px, qty, fees, funding, planned_risk)

    target["status"] = "closed"
    target["closed_at_utc"] = args.closed_at or _now_utc_iso()
    target["exit_price"] = _fmt_num(exit_px, 6)
    target["fees_usd"] = f"{fees:.6f}"
    target["funding_usd"] = f"{funding:.6f}"
    target["gross_pnl_usd"] = f"{gross:.4f}"
    target["net_pnl_usd"] = f"{net:.4f}"
    target["r_multiple"] = f"{r_mult:.4f}" if r_mult is not None else ""
    target["rule_plan_followed"] = args.rule_followed
    if args.notes:
        target["post_trade_notes"] = args.notes

    write_journal(path, rows)
    r_str = f"{r_mult:+.2f}R" if r_mult is not None else "n/a R"
    print(
        f"Closed {target['trade_id']} ({target['symbol']} {target['side']}): "
        f"exit={target['exit_price']} net=${net:+.2f} ({r_str}) rule={target['rule_plan_followed']}."
    )


def cmd_log_trade(args: argparse.Namespace) -> None:
    path = Path(args.journal)
    rows = read_journal(path) if path.exists() else []
    row = _build_open_row(rows, args, load_market_metadata())
    entry = float(row["entry_price"])
    qty = float(row["quantity"])
    exit_px = float(args.exit)
    if exit_px <= 0:
        raise ValueError("exit price must be positive.")

    fees = float(args.fees)
    funding = float(args.funding)
    planned_risk = _to_float(row.get("planned_risk_usd"))
    gross, net, r_mult = _compute_pnl(row["side"], entry, exit_px, qty, fees, funding, planned_risk)

    row["status"] = "closed"
    row["closed_at_utc"] = args.closed_at or _now_utc_iso()
    row["exit_price"] = _fmt_num(exit_px, 6)
    row["gross_pnl_usd"] = f"{gross:.4f}"
    row["net_pnl_usd"] = f"{net:.4f}"
    row["r_multiple"] = f"{r_mult:.4f}" if r_mult is not None else ""
    row["rule_plan_followed"] = args.rule_followed
    row["post_trade_notes"] = args.notes or ""

    rows.append(row)
    write_journal(path, rows)
    r_str = f"{r_mult:+.2f}R" if r_mult is not None else "n/a R"
    print(
        f"Logged CLOSED trade {row['trade_id']}: {row['trade_origin']} ({row['strategy_id']}) "
        f"{row['symbol']} net=${net:+.2f} ({r_str})."
    )


def _filter_rows(rows: list[dict[str, str]], args: argparse.Namespace) -> list[dict[str, str]]:
    out = rows
    if getattr(args, "origin", None) and args.origin != "all":
        out = [r for r in out if r.get("trade_origin") == args.origin]
    if getattr(args, "status", None) and args.status != "all":
        out = [r for r in out if r.get("status") == args.status]
    if getattr(args, "symbol", None):
        sym = args.symbol.strip().upper()
        out = [r for r in out if (r.get("symbol") or "").upper() == sym]
    if getattr(args, "strategy", None):
        out = [r for r in out if r.get("strategy_id") == args.strategy]
    if getattr(args, "account", None):
        acct = args.account.strip().upper()
        out = [r for r in out if (r.get("account") or "").upper() == acct]
    return out


def cmd_list(args: argparse.Namespace) -> None:
    rows = _filter_rows(read_journal(Path(args.journal)), args)
    if not rows:
        print("No matching journal entries.")
        return

    headers = ["ID", "Status", "Origin", "Strategy", "Symbol", "Side", "Entry", "SL", "Exit", "Net $", "R", "Rule"]
    table = []
    for r in rows:
        net = _to_float(r.get("net_pnl_usd"))
        rm = _to_float(r.get("r_multiple"))
        table.append([
            r.get("trade_id", ""),
            r.get("status", ""),
            r.get("trade_origin", ""),
            r.get("strategy_id", "")[:18],
            r.get("symbol", ""),
            r.get("side", ""),
            r.get("entry_price", ""),
            r.get("stop_loss", "") or "-",
            r.get("exit_price", "") or "-",
            f"{net:+.2f}" if net is not None else "-",
            f"{rm:+.2f}R" if rm is not None else "-",
            r.get("rule_plan_followed", ""),
        ])

    widths = [max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)]
    fmt_row = lambda vals: "  ".join(v.ljust(widths[i]) for i, v in enumerate(vals))
    print(fmt_row(headers))
    print("  ".join("-" * w for w in widths))
    for row in table:
        print(fmt_row(row))


def _summarize_bucket(rows: list[dict[str, str]]) -> dict[str, Any]:
    closed = [r for r in rows if r.get("status") == "closed"]
    opened = [r for r in rows if r.get("status") == "open"]
    nets = [_to_float(r.get("net_pnl_usd")) or 0.0 for r in closed]
    grosses = [_to_float(r.get("gross_pnl_usd")) or 0.0 for r in closed]
    fees = sum(_to_float(r.get("fees_usd")) or 0.0 for r in closed)
    funding = sum(_to_float(r.get("funding_usd")) or 0.0 for r in closed)
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    r_vals = [v for r in closed if (v := _to_float(r.get("r_multiple"))) is not None]
    with_sl = sum(1 for r in rows if _to_float(r.get("stop_loss")) is not None)
    rule_eval = [r for r in closed if r.get("rule_plan_followed") in ("yes", "partial", "no")]
    rule_yes = sum(1 for r in rule_eval if r.get("rule_plan_followed") == "yes")

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    return {
        "closed": len(closed),
        "open": len(opened),
        "win_rate": (len(wins) / len(closed) * 100.0) if closed else None,
        "gross_pnl": sum(grosses),
        "fees": fees,
        "funding": funding,
        "net_pnl": sum(nets),
        "pf": pf if closed else None,
        "exp_usd": (sum(nets) / len(closed)) if closed else None,
        "exp_r": (sum(r_vals) / len(r_vals)) if r_vals else None,
        "r_count": len(r_vals),
        "sl_pct": (with_sl / len(rows) * 100.0) if rows else None,
        "rule_pct": (rule_yes / len(rule_eval) * 100.0) if rule_eval else None,
    }


def cmd_stats(args: argparse.Namespace) -> None:
    rows = _filter_rows(read_journal(Path(args.journal)), args)
    if not rows:
        print("Journal is empty.")
        return

    buckets = [("ALL", rows)] + [(o, [r for r in rows if r.get("trade_origin") == o]) for o in VALID_ORIGINS]
    headers = ["Origin", "Closed", "Open", "Win%", "Net $", "Fees $", "Fund $", "PF", "Exp $", "Exp R", "HasSL%", "RuleYes%"]
    table = []
    for label, sub in buckets:
        if label != "ALL" and not sub:
            continue
        s = _summarize_bucket(sub)
        pf_s = "inf" if (s["pf"] is not None and s["pf"] == float("inf")) else (f"{s['pf']:.2f}" if s["pf"] is not None else "-")
        table.append([
            label,
            str(s["closed"]),
            str(s["open"]),
            f"{s['win_rate']:.1f}%" if s["win_rate"] is not None else "-",
            f"{s['net_pnl']:+.2f}",
            f"{s['fees']:.2f}",
            f"{s['funding']:+.2f}",
            pf_s,
            f"{s['exp_usd']:+.2f}" if s["exp_usd"] is not None else "-",
            f"{s['exp_r']:+.2f}R" if s["exp_r"] is not None else "-",
            f"{s['sl_pct']:.0f}%" if s["sl_pct"] is not None else "-",
            f"{s['rule_pct']:.0f}%" if s["rule_pct"] is not None else "-",
        ])

    print("=== Performance by Trade Origin ===")
    widths = [max(len(h), *(len(row[i]) for row in table)) for i, h in enumerate(headers)]
    fmt_row = lambda vals: "  ".join(v.ljust(widths[i]) for i, v in enumerate(vals))
    print(fmt_row(headers))
    print("  ".join("-" * w for w in widths))
    for row in table:
        print(fmt_row(row))

    # Breakdown by strategy_id
    strat_keys = sorted({r.get("strategy_id") or "(none)" for r in rows})
    if len(strat_keys) > 1:
        print("\n=== Breakdown by Strategy ID ===")
        for sk in strat_keys:
            sub = [r for r in rows if (r.get("strategy_id") or "(none)") == sk]
            s = _summarize_bucket(sub)
            wr = f"{s['win_rate']:.1f}%" if s["win_rate"] is not None else "-"
            er = f"{s['exp_r']:+.2f}R" if s["exp_r"] is not None else "-"
            print(f"  {sk:24s} closed={s['closed']:2d} open={s['open']:2d} win={wr:6s} net=${s['net_pnl']:+8.2f} exp_r={er}")

    # Account progress summary (realized)
    acct_rows = [r for r in rows if (r.get("account") or "").upper() == "DEMO_ACCT"]
    if acct_rows:
        realized = sum(_to_float(r.get("net_pnl_usd")) or 0.0 for r in acct_rows if r.get("status") == "closed")
        open_no_sl = sum(1 for r in acct_rows if r.get("status") == "open" and _to_float(r.get("stop_loss")) is None)
        est_eq = 10000.0 + realized
        print(
            f"\nAccount Realized Summary: equity=${est_eq:,.2f} (realized=${realized:+.2f}), "
            f"to_$11k_target=${11000.0 - est_eq:,.2f}, above_$9.4k_floor=${est_eq - 9400.0:,.2f}"
            + (f" [WARNING: {open_no_sl} open trade(s) without hard SL!]" if open_no_sl else "")
        )


def _add_common_trade_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--account", default="DEMO_ACCT", help="Account label (default: DEMO_ACCT).")
    p.add_argument("--origin", required=True, choices=VALID_ORIGINS, help="Trade origin classification.")
    p.add_argument("--strategy", default="", help="Strategy ID (defaults to 'discretionary' for discretionary trades).")
    p.add_argument("--symbol", required=True, help="Vest symbol (e.g. BTC-PERP, NDX-USD-PERP).")
    p.add_argument("--side", required=True, choices=VALID_SIDES, help="long or short.")
    p.add_argument("--entry", required=True, type=float, help="Entry fill price.")
    p.add_argument("--qty", required=True, type=float, help="Position size in base units.")
    p.add_argument("--sl", type=float, default=None, help="Hard stop-loss price (optional for discretionary).")
    p.add_argument("--tp", type=float, default=None, help="Take-profit price.")
    p.add_argument("--risk-usd", type=float, default=None, help="Explicit planned 1R risk in USD.")
    p.add_argument("--exec-type", default="maker_alo", choices=VALID_EXEC_TYPES, help="Execution mode (default: maker_alo).")
    p.add_argument("--fees", type=float, default=0.0, help="Fees paid in USD (positive number).")
    p.add_argument("--funding", type=float, default=0.0, help="Signed funding USD (negative=paid, positive=received).")
    p.add_argument("--regime", default="", help="Optional market regime tag (e.g. ny_open, trend, range).")
    p.add_argument("--position-id", default="", help="Optional Vest position UUID.")
    p.add_argument("--opened-at", default="", help="ISO UTC open timestamp (default: now).")
    p.add_argument("--thesis", default="", help="Entry thesis or signal notes.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Track and compare discretionary, semi-auto, and systematic Vest trades.",
    )
    parser.add_argument("--journal", default=str(DEFAULT_JOURNAL), help="Path to trade journal CSV.")
    sub_journal_parent = argparse.ArgumentParser(add_help=False)
    sub_journal_parent.add_argument("--journal", default=argparse.SUPPRESS, help="Path to trade journal CSV.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", parents=[sub_journal_parent], help="Initialize an empty trade journal CSV.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing journal file.")
    p_init.set_defaults(func=cmd_init)

    p_open = sub.add_parser("log-open", parents=[sub_journal_parent], help="Log a newly opened trade.")
    _add_common_trade_args(p_open)
    p_open.set_defaults(func=cmd_log_open)

    p_close = sub.add_parser("log-close", parents=[sub_journal_parent], help="Close an existing open trade by ID.")
    p_close.add_argument("--id", required=True, help="Trade ID (e.g. DEMO_ACCT-001).")
    p_close.add_argument("--exit", required=True, type=float, help="Exit fill price.")
    p_close.add_argument("--fees", type=float, default=0.0, help="Additional exit fees USD (added to entry fees).")
    p_close.add_argument("--total-fees", type=float, default=None, help="Total round-trip fees USD (overrides entry fees).")
    p_close.add_argument("--funding", type=float, default=None, help="Signed total funding USD (negative=paid).")
    p_close.add_argument("--rule-followed", default="yes", choices=VALID_RULE_STATUS, help="Did trade follow plan?")
    p_close.add_argument("--closed-at", default="", help="ISO UTC close timestamp (default: now).")
    p_close.add_argument("--notes", default="", help="Post-trade review notes.")
    p_close.set_defaults(func=cmd_log_close)

    p_trade = sub.add_parser("log-trade", parents=[sub_journal_parent], help="Log a completed round-trip trade.")
    _add_common_trade_args(p_trade)
    p_trade.add_argument("--exit", required=True, type=float, help="Exit fill price.")
    p_trade.add_argument("--rule-followed", default="yes", choices=VALID_RULE_STATUS, help="Did trade follow plan?")
    p_trade.add_argument("--closed-at", default="", help="ISO UTC close timestamp (default: now).")
    p_trade.add_argument("--notes", default="", help="Post-trade review notes.")
    p_trade.set_defaults(func=cmd_log_trade)

    p_list = sub.add_parser("list", parents=[sub_journal_parent], help="List journal trades.")
    p_list.add_argument("--origin", default="all", choices=("all",) + VALID_ORIGINS)
    p_list.add_argument("--status", default="all", choices=("all", "open", "closed"))
    p_list.add_argument("--symbol", default="")
    p_list.add_argument("--strategy", default="")
    p_list.add_argument("--account", default="")
    p_list.set_defaults(func=cmd_list)

    p_stats = sub.add_parser("stats", parents=[sub_journal_parent], help="Print performance stats split by trade origin.")
    p_stats.add_argument("--origin", default="all", choices=("all",) + VALID_ORIGINS)
    p_stats.add_argument("--symbol", default="")
    p_stats.add_argument("--strategy", default="")
    p_stats.add_argument("--account", default="")
    p_stats.set_defaults(func=cmd_stats)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
