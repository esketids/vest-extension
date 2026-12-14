#!/usr/bin/env python3
"""Vest-aware OHLCV backtester using Yahoo Finance / CSV proxies (or optional Vest SQLite) + Monte Carlo."""

import argparse
import csv
import datetime as dt
from pathlib import Path
import sqlite3
import sys
from typing import Any
from zoneinfo import ZoneInfo

import fetch_yf_data as yf
import monte_carlo_eval as mc

RESEARCH_DIR = Path(__file__).resolve().parent
ALL_CSV = RESEARCH_DIR / "vest_markets_all.csv"
FAV_CSV = RESEARCH_DIR / "vest_markets_favorites.csv"
DEFAULT_DB = RESEARCH_DIR.parent / "vest-mcp-bridge" / "data" / "vest_history.sqlite"
DEFAULT_OUT_DIR = RESEARCH_DIR / "backtests"


def load_all_vest_specs() -> dict[str, dict[str, Any]]:
    """Load symbol -> Vest metadata, fees, funding, and Yahoo Finance ticker."""
    specs: dict[str, dict[str, Any]] = {}
    for path in (FAV_CSV, ALL_CSV):
        if not path.exists():
            continue
        with path.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                sym = (r.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                specs[sym] = {
                    "symbol": sym,
                    "sector_theme": r.get("sector_theme", ""),
                    "is_favorite": str(r.get("is_favorite", "")).strip().lower() == "true",
                    "yahoo_finance_ticker": (r.get("yahoo_finance_ticker") or "").strip(),
                    "maker_fee": float(r.get("maker_fee") or 0.0),
                    "taker_fee": float(r.get("taker_fee") or 0.0001),
                    "funding_rate_1h": float(r.get("funding_rate_1h") or 0.0),
                }
    return specs


def get_vest_specs(symbol: str, all_specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    sym = symbol.strip().upper()
    if sym in all_specs:
        return all_specs[sym]
    return {
        "symbol": sym,
        "sector_theme": "",
        "is_favorite": False,
        "yahoo_finance_ticker": sym,
        "maker_fee": 0.0,
        "taker_fee": 0.0001,
        "funding_rate_1h": 0.0,
    }


def _parse_iso_ts(raw: str) -> float:
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return dt.datetime.fromisoformat(s).timestamp()


def load_bars_csv(path: Path) -> list[dict[str, Any]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    bars = []
    for r in rows:
        if not all(str(r.get(k, "")).strip() for k in ("open", "high", "low", "close")):
            continue
        ts_str = r.get("timestamp_utc") or r.get("timestamp_local") or ""
        ts = _parse_iso_ts(ts_str)
        bars.append({
            "ts": ts,
            "ts_utc": dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": float(r["volume"]) if str(r.get("volume", "")).strip() else 0.0,
        })
    bars.sort(key=lambda b: b["ts"])
    return bars


def load_bars_yf(
    sym: str, yf_ticker: str, interval: str, range_str: str, prepost: bool, refresh: bool
) -> list[dict[str, Any]]:
    """Reuse cached Yahoo Finance CSV or download fresh bars via fetch_yf_data."""
    if not yf_ticker or yf_ticker.startswith("N/A"):
        raise ValueError(f"{sym}: no public Yahoo Finance ticker ({yf_ticker or 'missing'}).")
    safe_sym = sym.replace("/", "_")
    cached = yf.DEFAULT_OUT_DIR / f"{safe_sym}_{interval}.csv"
    if refresh or not cached.exists():
        cached = yf._download_symbol_history(
            sym=sym,
            yf_ticker=yf_ticker,
            interval=interval,
            range_str=range_str,
            out_dir=yf.DEFAULT_OUT_DIR,
            tz=ZoneInfo("America/New_York"),
            include_prepost=prepost,
        )
    return load_bars_csv(cached)


def load_bars_sqlite(db_path: Path, symbol: str, interval: str) -> list[dict[str, Any]]:
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found: {db_path}")
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """
            SELECT open_time_ms, open, high, low, close, volume
            FROM klines
            WHERE symbol = ? AND interval = ?
            ORDER BY open_time_ms ASC
            """,
            (symbol.strip().upper(), interval),
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        raise ValueError(f"No klines found in {db_path} for symbol={symbol!r}, interval={interval!r}.")
    return [
        {
            "ts": r[0] / 1000.0,
            "ts_utc": dt.datetime.fromtimestamp(r[0] / 1000.0, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5] or 0.0),
        }
        for r in rows
    ]


def _compute_ema(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _compute_atr(bars: list[dict[str, Any]], period: int = 14) -> list[float]:
    trs: list[float] = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"])
        else:
            prev_c = bars[i - 1]["close"]
            trs.append(max(b["high"] - b["low"], abs(b["high"] - prev_c), abs(b["low"] - prev_c)))
    out: list[float] = []
    cur = sum(trs[:period]) / min(period, len(trs))
    for i, tr in enumerate(trs):
        if i < period:
            cur = sum(trs[: i + 1]) / (i + 1)
        else:
            cur = (cur * (period - 1) + tr) / period
        out.append(cur)
    return out


def _generate_signal(
    i: int,
    bars: list[dict[str, Any]],
    fast_ema: list[float],
    slow_ema: list[float],
    atr: list[float],
    args: argparse.Namespace,
) -> tuple[str, float, float, float] | None:
    """Evaluate bar i close (no lookahead). Returns (side, entry_limit_px, sl_px, tp_px) or None."""
    b = bars[i]
    a = atr[i]
    if a <= 0:
        return None
    entry_ref = b["close"]

    if args.strategy == "ema_pullback":
        if i < args.slow_ema:
            return None
        fe, se = fast_ema[i], slow_ema[i]
        if fe > se and b["low"] <= fe < b["close"]:
            sl = entry_ref - args.atr_sl * a
            tp = entry_ref + args.rr * (entry_ref - sl)
            return ("long", entry_ref, sl, tp)
        if fe < se and b["high"] >= fe > b["close"]:
            sl = entry_ref + args.atr_sl * a
            tp = entry_ref - args.rr * (sl - entry_ref)
            return ("short", entry_ref, sl, tp)
        return None

    if args.strategy == "donchian_breakout":
        if i < args.lookback:
            return None
        window = bars[i - args.lookback : i]
        hi = max(x["high"] for x in window)
        lo = min(x["low"] for x in window)
        if b["close"] > hi:
            sl = entry_ref - args.atr_sl * a
            tp = entry_ref + args.rr * (entry_ref - sl)
            return ("long", entry_ref, sl, tp)
        if b["close"] < lo:
            sl = entry_ref + args.atr_sl * a
            tp = entry_ref - args.rr * (sl - entry_ref)
            return ("short", entry_ref, sl, tp)
        return None

    if args.strategy == "vwap_reversion":
        if i < args.lookback:
            return None
        window = bars[i - args.lookback + 1 : i + 1]
        tot_v = sum(x["volume"] for x in window)
        if tot_v > 0:
            vwap = sum(((x["high"] + x["low"] + x["close"]) / 3.0) * x["volume"] for x in window) / tot_v
        else:
            vwap = sum((x["high"] + x["low"] + x["close"]) / 3.0 for x in window) / len(window)
        band = args.band_atr * a
        if b["close"] < vwap - band:
            sl = entry_ref - args.atr_sl * a
            tp = max(vwap, entry_ref + 0.5 * a)
            return ("long", entry_ref, sl, tp)
        if b["close"] > vwap + band:
            sl = entry_ref + args.atr_sl * a
            tp = min(vwap, entry_ref - 0.5 * a)
            return ("short", entry_ref, sl, tp)
        return None

    raise ValueError(f"Unknown strategy {args.strategy!r}")


def run_backtest(bars: list[dict[str, Any]], specs: dict[str, Any], args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if len(bars) < 2:
        raise ValueError(f"Need at least 2 bars to backtest {specs['symbol']}, got {len(bars)}.")

    closes = [b["close"] for b in bars]
    fast_ema = _compute_ema(closes, args.fast_ema)
    slow_ema = _compute_ema(closes, args.slow_ema)
    atr = _compute_atr(bars, 14)

    maker_fee = args.maker_fee if args.maker_fee is not None else specs["maker_fee"]
    taker_fee = args.taker_fee if args.taker_fee is not None else specs["taker_fee"]
    funding_1h = args.funding_1h if args.funding_1h is not None else specs["funding_rate_1h"]
    slip = args.slippage_bps / 10000.0

    equity = args.start_equity
    peak_eq = equity
    max_dd = 0.0
    breached_floor = False
    passed_target = False

    pending: tuple[str, float, float, float] | None = None
    open_pos: dict[str, Any] | None = None
    trades: list[dict[str, Any]] = []

    for i, b in enumerate(bars):
        if open_pos is None and pending is not None:
            side, sig_px, sl_px, tp_px = pending
            pending = None
            fill_px: float | None = None
            if args.entry_mode == "maker":
                if b["low"] <= sig_px <= b["high"]:
                    fill_px = sig_px
                entry_fee_rate = maker_fee
            else:
                fill_px = b["open"] * (1.0 + slip if side == "long" else 1.0 - slip)
                entry_fee_rate = taker_fee
                risk_d = abs(sig_px - sl_px)
                tp_d = abs(tp_px - sig_px)
                sl_px = (fill_px - risk_d) if side == "long" else (fill_px + risk_d)
                tp_px = (fill_px + tp_d) if side == "long" else (fill_px - tp_d)

            if fill_px is not None:
                risk_dist = abs(fill_px - sl_px)
                if risk_dist > 0:
                    qty = min(args.risk_usd / risk_dist, args.max_notional_usd / fill_px)
                    planned_risk = round(qty * risk_dist, 4)
                    notional = fill_px * qty
                    open_pos = {
                        "side": side,
                        "entry_px": fill_px,
                        "entry_ts": b["ts"],
                        "entry_utc": b["ts_utc"],
                        "sl": sl_px,
                        "tp": tp_px,
                        "qty": qty,
                        "notional": notional,
                        "planned_risk": planned_risk,
                        "entry_fee": notional * entry_fee_rate,
                    }

        if open_pos is not None:
            side = open_pos["side"]
            exit_px: float | None = None
            exit_reason = ""
            exit_fee_rate = taker_fee

            if side == "long":
                hit_sl = b["low"] <= open_pos["sl"]
                hit_tp = b["high"] >= open_pos["tp"]
                if hit_sl:
                    exit_px = min(b["open"], open_pos["sl"]) * (1.0 - slip)
                    exit_reason = "SL"
                elif hit_tp:
                    exit_px = open_pos["tp"] if args.tp_mode == "maker" else open_pos["tp"] * (1.0 - slip)
                    exit_reason = "TP"
                    exit_fee_rate = maker_fee if args.tp_mode == "maker" else taker_fee
            else:
                hit_sl = b["high"] >= open_pos["sl"]
                hit_tp = b["low"] <= open_pos["tp"]
                if hit_sl:
                    exit_px = max(b["open"], open_pos["sl"]) * (1.0 + slip)
                    exit_reason = "SL"
                elif hit_tp:
                    exit_px = open_pos["tp"] if args.tp_mode == "maker" else open_pos["tp"] * (1.0 + slip)
                    exit_reason = "TP"
                    exit_fee_rate = maker_fee if args.tp_mode == "maker" else taker_fee

            if exit_px is None and i == len(bars) - 1:
                exit_px = b["close"]
                exit_reason = "EOD"
                exit_fee_rate = taker_fee

            if exit_px is not None:
                qty = open_pos["qty"]
                gross = (exit_px - open_pos["entry_px"]) * qty if side == "long" else (open_pos["entry_px"] - exit_px) * qty
                hold_hours = max(0.0, (b["ts"] - open_pos["entry_ts"]) / 3600.0)
                exit_fee = (exit_px * qty) * exit_fee_rate
                total_fees = open_pos["entry_fee"] + exit_fee
                funding_usd = (open_pos["notional"] * funding_1h * hold_hours) * (1.0 if side == "short" else -1.0)
                net = gross - total_fees + funding_usd
                r_mult = net / open_pos["planned_risk"] if open_pos["planned_risk"] > 0 else 0.0

                equity += net
                peak_eq = max(peak_eq, equity)
                max_dd = max(max_dd, peak_eq - equity)
                if equity <= args.breach_floor:
                    breached_floor = True
                if equity >= args.target_equity:
                    passed_target = True

                trades.append({
                    "trade_num": len(trades) + 1,
                    "symbol": specs["symbol"],
                    "sector_theme": specs["sector_theme"],
                    "strategy_id": args.strategy,
                    "side": side,
                    "entry_utc": open_pos["entry_utc"],
                    "exit_utc": b["ts_utc"],
                    "hold_hours": round(hold_hours, 2),
                    "entry_price": round(open_pos["entry_px"], 6),
                    "stop_loss": round(open_pos["sl"], 6),
                    "take_profit": round(open_pos["tp"], 6),
                    "exit_price": round(exit_px, 6),
                    "exit_reason": exit_reason,
                    "quantity": round(qty, 6),
                    "notional_usd": round(open_pos["notional"], 2),
                    "planned_risk_usd": round(open_pos["planned_risk"], 2),
                    "fees_usd": round(total_fees, 4),
                    "funding_usd": round(funding_usd, 4),
                    "gross_pnl_usd": round(gross, 4),
                    "net_pnl_usd": round(net, 4),
                    "r_multiple": round(r_mult, 4),
                    "equity_after": round(equity, 2),
                })
                open_pos = None

        if open_pos is None and pending is None and i < len(bars) - 1:
            pending = _generate_signal(i, bars, fast_ema, slow_ema, atr, args)

    return trades, _summarize_trades(bars, trades, equity, max_dd, breached_floor, passed_target)


def _summarize_trades(
    bars: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    end_equity: float,
    max_dd: float,
    breached_floor: bool,
    passed_target: bool,
) -> dict[str, Any]:
    wins = [t["net_pnl_usd"] for t in trades if t["net_pnl_usd"] > 0]
    losses = [t["net_pnl_usd"] for t in trades if t["net_pnl_usd"] <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    return {
        "bars": len(bars),
        "trades": len(trades),
        "win_rate_pct": round((len(wins) / len(trades)) * 100.0, 2) if trades else 0.0,
        "gross_pnl": round(sum(t["gross_pnl_usd"] for t in trades), 2),
        "fees": round(sum(t["fees_usd"] for t in trades), 2),
        "funding": round(sum(t["funding_usd"] for t in trades), 2),
        "net_pnl": round(sum(t["net_pnl_usd"] for t in trades), 2),
        "profit_factor": round(gw / gl, 3) if gl > 0 else None,
        "expectancy_usd": round(sum(t["net_pnl_usd"] for t in trades) / len(trades), 2) if trades else 0.0,
        "expectancy_r": round(sum(t["r_multiple"] for t in trades) / len(trades), 4) if trades else 0.0,
        "max_dd_usd": round(max_dd, 2),
        "end_equity": round(end_equity, 2),
        "breached_floor": breached_floor,
        "passed_target": passed_target,
    }


def write_trades_csv(path: Path, trades: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "trade_num", "symbol", "sector_theme", "strategy_id", "side", "entry_utc", "exit_utc",
        "hold_hours", "entry_price", "stop_loss", "take_profit", "exit_price", "exit_reason",
        "quantity", "notional_usd", "planned_risk_usd", "fees_usd", "funding_usd", "gross_pnl_usd",
        "net_pnl_usd", "r_multiple", "equity_after",
    ]
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows(trades)
    tmp.replace(path)


def _resolve_targets(args: argparse.Namespace, all_specs: dict[str, dict[str, Any]]) -> list[str]:
    if args.symbol:
        return [args.symbol.strip().upper()]
    if args.symbols:
        return [s.strip().upper() for s in args.symbols]
    if args.theme:
        q = args.theme.strip().lower()
        matches = [
            s for s, info in sorted(all_specs.items())
            if q in info.get("sector_theme", "").lower() and not info.get("yahoo_finance_ticker", "").startswith("N/A")
        ]
        if not matches:
            raise ValueError(f"No public symbols matched --theme {args.theme!r}.")
        return matches
    if args.favorites:
        matches = [
            s for s, info in sorted(all_specs.items())
            if info.get("is_favorite") and not info.get("yahoo_finance_ticker", "").startswith("N/A")
        ]
        if not matches:
            raise ValueError("No public favorite symbols found.")
        return matches
    raise ValueError("Provide --symbol, --symbols, --theme, or --favorites.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backtest strategies using Yahoo Finance / CSV market proxies (or optional Vest SQLite) + Monte Carlo."
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--csv", type=str, default=None, help="Path to local OHLCV CSV (single-symbol mode).")
    src.add_argument("--yf", action="store_true", help="Fetch/reuse Yahoo Finance proxy data automatically (default when no --csv/--sqlite).")
    src.add_argument("--sqlite", nargs="?", const=str(DEFAULT_DB), default=None, help="Optional: load klines from Vest SQLite DB.")

    tgt = parser.add_mutually_exclusive_group(required=True)
    tgt.add_argument("--symbol", help="Single Vest symbol (e.g. NDX-USD-PERP, BTC-PERP).")
    tgt.add_argument("--symbols", nargs="+", help="Multiple Vest symbols for a portfolio/idea test.")
    tgt.add_argument("--theme", help="Filter Vest symbols by sector_theme substring (e.g. Semiconductors, Commodities).")
    tgt.add_argument("--favorites", action="store_true", help="Backtest across all public favorite symbols.")

    parser.add_argument("--interval", default="1h", help="Bar interval for Yahoo Finance / SQLite (default: 1h).")
    parser.add_argument("--range", dest="range_str", default="6mo", help="Yahoo Finance lookback range (default: 6mo).")
    parser.add_argument("--prepost", action="store_true", help="Include Yahoo Finance pre/post-market bars.")
    parser.add_argument("--refresh", action="store_true", help="Force re-download from Yahoo Finance instead of reusing cache.")

    parser.add_argument("--strategy", required=True, choices=("ema_pullback", "donchian_breakout", "vwap_reversion"))
    parser.add_argument("--risk-usd", type=float, default=75.0, help="1R risk per trade in USD (default: 75).")
    parser.add_argument("--max-notional-usd", type=float, default=50000.0, help="Position notional cap (default: 50000).")
    parser.add_argument("--start-equity", type=float, default=9911.70, help="Starting equity (default: 9911.70).")
    parser.add_argument("--target-equity", type=float, default=11000.0, help="Pass equity target (default: 11000).")
    parser.add_argument("--breach-floor", type=float, default=9400.0, help="Static breach floor (default: 9400).")

    parser.add_argument("--entry-mode", default="maker", choices=("maker", "taker"), help="Entry execution mode.")
    parser.add_argument("--tp-mode", default="maker", choices=("maker", "taker"), help="TP execution mode.")
    parser.add_argument("--slippage-bps", type=float, default=1.0, help="Taker/SL slippage in bps (default: 1.0).")
    parser.add_argument("--maker-fee", type=float, default=None, help="Override maker fee decimal.")
    parser.add_argument("--taker-fee", type=float, default=None, help="Override taker fee decimal.")
    parser.add_argument("--funding-1h", type=float, default=None, help="Override 1h funding rate decimal.")

    parser.add_argument("--fast-ema", type=int, default=20)
    parser.add_argument("--slow-ema", type=int, default=50)
    parser.add_argument("--lookback", type=int, default=20)
    parser.add_argument("--atr-sl", type=float, default=1.5)
    parser.add_argument("--rr", type=float, default=2.0)
    parser.add_argument("--band-atr", type=float, default=2.0)

    parser.add_argument("--out", default="", help="Output trades CSV path.")
    parser.add_argument("--run-mc", action="store_true", help="Immediately run 10,000-path Monte Carlo on output trades.")

    args = parser.parse_args()
    try:
        all_specs = load_all_vest_specs()
        targets = _resolve_targets(args, all_specs)
        if args.csv and len(targets) > 1:
            raise ValueError("--csv only applies to a single --symbol.")

        all_trades: list[dict[str, Any]] = []
        per_symbol_rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

        for sym in targets:
            specs = get_vest_specs(sym, all_specs)
            if args.csv:
                bars = load_bars_csv(Path(args.csv))
            elif args.sqlite:
                bars = load_bars_sqlite(Path(args.sqlite), sym, args.interval)
            else:
                bars = load_bars_yf(
                    sym, specs["yahoo_finance_ticker"], args.interval, args.range_str, args.prepost, args.refresh
                )

            trades, summary = run_backtest(bars, specs, args)
            all_trades.extend(trades)
            per_symbol_rows.append((sym, specs, summary))

        for i, t in enumerate(all_trades, 1):
            t["trade_num"] = i

        tag = targets[0] if len(targets) == 1 else (f"theme_{args.theme.replace(' ', '_')}" if args.theme else "basket")
        out_path = Path(args.out) if args.out else (DEFAULT_OUT_DIR / f"{tag}_{args.strategy}_trades.csv")
        write_trades_csv(out_path, all_trades)

        if len(per_symbol_rows) == 1:
            sym, specs, s = per_symbol_rows[0]
            print(f"=== Backtest Summary: {sym} | {args.strategy} ({args.entry_mode} entry / {args.tp_mode} TP) ===")
            print(
                f"Sector:   {specs['sector_theme'] or 'N/A'} | Maker={specs['maker_fee']*10000:.2f}bps "
                f"Taker={specs['taker_fee']*10000:.2f}bps Funding1h={specs['funding_rate_1h']*100:+.5f}%"
            )
            print(f"Bars:     {s['bars']} | Trades: {s['trades']} | WinRate: {s['win_rate_pct']:.1f}%")
            print(
                f"PnL:      Gross=${s['gross_pnl']:+.2f} | Fees=${s['fees']:.2f} | "
                f"Funding=${s['funding']:+.2f} | Net=${s['net_pnl']:+.2f}"
            )
            print(
                f"Quality:  PF={s['profit_factor']} | Exp=${s['expectancy_usd']:+.2f} ({s['expectancy_r']:+.3f}R) | "
                f"MaxDD=${s['max_dd_usd']:.2f} | EndEq=${s['end_equity']:,.2f}"
            )
            print(f"Barriers: Breached_${args.breach_floor:.0f}={s['breached_floor']} | Hit_${args.target_equity:.0f}={s['passed_target']}")
        else:
            print(f"=== Portfolio / Theme Backtest: {len(targets)} symbols | {args.strategy} ({args.interval}, {args.range_str}) ===")
            for sym, specs, s in per_symbol_rows:
                print(
                    f"  {sym:15s} bars={s['bars']:4d} trades={s['trades']:3d} win={s['win_rate_pct']:5.1f}% "
                    f"net=${s['net_pnl']:+8.2f} exp={s['expectancy_r']:+.3f}R ({specs['sector_theme']})"
                )
            tot_net = sum(t["net_pnl_usd"] for t in all_trades)
            tot_r = sum(t["r_multiple"] for t in all_trades) / len(all_trades) if all_trades else 0.0
            wins = sum(1 for t in all_trades if t["net_pnl_usd"] > 0)
            wr = (wins / len(all_trades) * 100.0) if all_trades else 0.0
            print(f"Combined: {len(all_trades)} trades | WinRate={wr:.1f}% | Net=${tot_net:+.2f} | Exp={tot_r:+.3f}R")

        print(f"Saved:    {out_path}")

        if args.run_mc:
            if not all_trades:
                print("\nSkipping Monte Carlo: zero trades generated on this bar sample.")
            else:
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
