#!/usr/bin/env python3
"""Fetch live price comparisons and historical OHLCV data from Yahoo Finance for Vest symbols."""

import argparse
import concurrent.futures
import csv
import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

RESEARCH_DIR = Path(__file__).resolve().parent
ALL_CSV = RESEARCH_DIR / "vest_markets_all.csv"
DEFAULT_OUT_DIR = RESEARCH_DIR / "yf_history"
USER_AGENT = "Mozilla/5.0"


def _fetch_chart(
    yf_ticker: str,
    interval: str = "1d",
    range_str: str = "5d",
    period1: int | None = None,
    period2: int | None = None,
    include_prepost: bool = False,
) -> dict:
    params = [f"interval={urllib.parse.quote(interval)}"]
    if period1 is not None and period2 is not None:
        params.append(f"period1={period1}")
        params.append(f"period2={period2}")
    else:
        params.append(f"range={urllib.parse.quote(range_str)}")
    if include_prepost:
        params.append("includePrePost=true")

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(yf_ticker)}?{'&'.join(params)}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 422):
            raise RuntimeError(
                f"HTTP {exc.code} for {yf_ticker} (interval={interval}). "
                "Yahoo Finance intraday retention limits: 1m (~7d), 2m/5m/15m/30m/90m (~60d), "
                "1h/60m (~730d), 1d+ (full)."
            ) from exc
        raise

    results = data.get("chart", {}).get("result") or []
    if not results:
        err = data.get("chart", {}).get("error")
        raise RuntimeError(f"No chart result for {yf_ticker}: {err}")
    return results[0]


def _parse_dt(value: str, tz: ZoneInfo, end_of_day: bool = False) -> dt.datetime:
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        d = dt.date.fromisoformat(s)
        t = dt.time(23, 59, 59) if end_of_day else dt.time(0, 0, 0)
        return dt.datetime.combine(d, t, tzinfo=tz)
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed


def cmd_compare(args: argparse.Namespace) -> None:
    csv_path = Path(args.csv) if args.csv else ALL_CSV
    with csv_path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if args.symbol:
        wanted = {s.strip().upper() for s in args.symbol}
        rows = [r for r in rows if (r.get("symbol") or "").upper() in wanted]

    def check_row(row: dict) -> dict:
        sym = row["symbol"]
        yf = row.get("yahoo_finance_ticker", "")
        vest_px = float(row["mark_price"]) if row.get("mark_price") else None
        if not yf or yf.startswith("N/A"):
            return {
                "symbol": sym,
                "yf_ticker": yf,
                "vest_price": vest_px,
                "yf_price": None,
                "currency": "",
                "diff_pct": None,
                "status": "Private / N/A",
            }
        try:
            res = _fetch_chart(yf, interval="1d", range_str="5d")
            meta = res.get("meta", {})
            yf_px = meta.get("regularMarketPrice")
            ccy = meta.get("currency", "")
            diff = ((vest_px - yf_px) / yf_px * 100.0) if (vest_px is not None and yf_px) else None
            return {
                "symbol": sym,
                "yf_ticker": yf,
                "vest_price": vest_px,
                "yf_price": yf_px,
                "currency": ccy,
                "diff_pct": diff,
                "status": "OK",
            }
        except Exception as exc:
            return {
                "symbol": sym,
                "yf_ticker": yf,
                "vest_price": vest_px,
                "yf_price": None,
                "currency": "",
                "diff_pct": None,
                "status": f"ERR: {exc}",
            }

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(check_row, rows))

    print(f"{'VEST Symbol':16} | {'YF Ticker':14} | {'Vest Price':>12} | {'YF Price':>12} | {'Diff %':>8} | Status")
    print("-" * 86)
    for r in results:
        v_s = f"{r['vest_price']:.4f}" if r["vest_price"] is not None else ""
        y_s = f"{r['yf_price']:.4f}" if r["yf_price"] is not None else ""
        d_s = f"{r['diff_pct']:+.2f}%" if r["diff_pct"] is not None else "N/A"
        print(f"{r['symbol']:16} | {r['yf_ticker']:14} | {v_s:>12} | {y_s:>12} | {d_s:>8} | {r['status']}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fields = ["symbol", "yf_ticker", "vest_price", "yf_price", "currency", "diff_pct", "status"]
        with out_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(results)
        print(f"\nSaved comparison CSV to {out_path}")


def _load_ticker_map(csv_path: Path | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    path = csv_path or ALL_CSV
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                sym = row.get("symbol", "")
                yf = row.get("yahoo_finance_ticker", "")
                if sym and yf:
                    mapping[sym] = yf
    return mapping


def _download_symbol_history(
    sym: str,
    yf_ticker: str,
    interval: str,
    range_str: str,
    out_dir: Path,
    tz: ZoneInfo,
    period1: int | None = None,
    period2: int | None = None,
    window_tag: str | None = None,
    include_prepost: bool = False,
    exact_out: Path | None = None,
    print_rows: int = 0,
) -> Path:
    res = _fetch_chart(
        yf_ticker,
        interval=interval,
        range_str=range_str,
        period1=period1,
        period2=period2,
        include_prepost=include_prepost,
    )
    timestamps = res.get("timestamp") or []
    quote = (res.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    if exact_out is not None:
        out_path = exact_out
        out_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_sym = sym.replace("/", "_")
        suffix = f"_{window_tag}" if window_tag else ""
        out_path = out_dir / f"{safe_sym}_{interval}{suffix}.csv"

    rows_out: list[list] = []
    for i, ts in enumerate(timestamps):
        if period1 is not None and ts < period1:
            continue
        if period2 is not None and ts > period2:
            continue
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        utc_dt = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
        loc_dt = utc_dt.astimezone(tz)
        rows_out.append([
            utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            loc_dt.isoformat(),
            opens[i] if i < len(opens) else "",
            highs[i] if i < len(highs) else "",
            lows[i] if i < len(lows) else "",
            c,
            vols[i] if i < len(vols) else "",
        ])

    header = ["timestamp_utc", "timestamp_local", "open", "high", "low", "close", "volume"]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows_out)

    print(f"{sym} ({yf_ticker}): wrote {len(rows_out)} bars to {out_path}")
    if print_rows > 0 and rows_out:
        print(",".join(header))
        for r in rows_out[:print_rows]:
            print(",".join(str(x) for x in r))
    return out_path


def cmd_history(args: argparse.Namespace) -> None:
    csv_path = Path(args.csv) if args.csv else ALL_CSV
    ticker_map = _load_ticker_map(csv_path)
    out_dir = Path(args.out_dir)
    tz = ZoneInfo(args.tz)

    period1: int | None = None
    period2: int | None = None
    window_tag: str | None = None

    if args.date:
        start_dt = _parse_dt(args.date, tz, end_of_day=False)
        end_dt = _parse_dt(args.date, tz, end_of_day=True)
        period1 = int(start_dt.timestamp())
        period2 = int(end_dt.timestamp())
        window_tag = f"{start_dt.strftime('%Y%m%dT%H%M')}_to_{end_dt.strftime('%Y%m%dT%H%M')}"
    elif args.start or args.end:
        if not args.start:
            raise SystemExit("Provide --start when using --end.")
        start_dt = _parse_dt(args.start, tz, end_of_day=False)
        end_dt = _parse_dt(args.end, tz, end_of_day=True) if args.end else dt.datetime.now(tz=tz)
        if end_dt <= start_dt:
            raise SystemExit("--end must be after --start.")
        period1 = int(start_dt.timestamp())
        period2 = int(end_dt.timestamp())
        window_tag = f"{start_dt.strftime('%Y%m%dT%H%M')}_to_{end_dt.strftime('%Y%m%dT%H%M')}"

    targets: list[tuple[str, str]] = []
    if args.all:
        with csv_path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                sym = row["symbol"]
                yf = row.get("yahoo_finance_ticker", "")
                if yf and not yf.startswith("N/A"):
                    targets.append((sym, yf))
    elif args.symbol:
        for sym in args.symbol:
            yf = ticker_map.get(sym, sym)
            if yf.startswith("N/A"):
                print(f"Skipping {sym}: no public Yahoo Finance ticker ({yf}).")
                continue
            targets.append((sym, yf))
    else:
        raise SystemExit("Provide --symbol <SYMBOL...> or --all.")

    exact_out = Path(args.out) if (args.out and len(targets) == 1) else None
    for sym, yf in targets:
        try:
            _download_symbol_history(
                sym=sym,
                yf_ticker=yf,
                interval=args.interval,
                range_str=args.range,
                out_dir=out_dir,
                tz=tz,
                period1=period1,
                period2=period2,
                window_tag=window_tag,
                include_prepost=args.prepost,
                exact_out=exact_out,
                print_rows=args.print_rows,
            )
        except Exception as exc:
            print(f"{sym} ({yf}): ERROR - {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Yahoo Finance research helper for Vest Markets.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cmp = sub.add_parser("compare", help="Compare Vest mark prices against live Yahoo Finance quotes.")
    p_cmp.add_argument("--symbol", nargs="+", help="Optional filter for specific Vest symbols.")
    p_cmp.add_argument("--csv", help="Optional custom markets CSV path (defaults to vest_markets_all.csv).")
    p_cmp.add_argument("--out", help="Optional output CSV path.")
    p_cmp.set_defaults(func=cmd_compare)

    p_hist = sub.add_parser("history", help="Download historical OHLCV bars from Yahoo Finance.")
    p_hist.add_argument("--symbol", nargs="+", help="One or more Vest symbols (e.g. NVDA-USD-PERP) or raw Yahoo tickers.")
    p_hist.add_argument("--all", action="store_true", help="Download history for all public listed symbols in --csv.")
    p_hist.add_argument("--csv", help="Optional custom markets CSV path (defaults to vest_markets_all.csv).")
    p_hist.add_argument("--interval", default="1d", help="Bar interval (1m, 2m, 5m, 15m, 30m, 60m, 1h, 90m, 1d, 1wk, 1mo).")
    p_hist.add_argument("--range", default="6mo", help="Lookback range when --date/--start are omitted (5d, 1mo, 6mo, 1y, 5y).")
    p_hist.add_argument("--date", help="Single day YYYY-MM-DD (00:00:00 to 23:59:59 in --tz).")
    p_hist.add_argument("--start", help="Start date/time (YYYY-MM-DD or 'YYYY-MM-DD HH:MM').")
    p_hist.add_argument("--end", help="End date/time (YYYY-MM-DD or 'YYYY-MM-DD HH:MM').")
    p_hist.add_argument("--tz", default="America/New_York", help="IANA timezone for --date/--start/--end (default: America/New_York).")
    p_hist.add_argument("--prepost", action="store_true", help="Include pre-market and after-hours bars.")
    p_hist.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="Output directory for CSV files.")
    p_hist.add_argument("--out", help="Exact output CSV path (when fetching a single symbol).")
    p_hist.add_argument("--print-rows", type=int, default=0, help="Print first N bars to stdout.")
    p_hist.set_defaults(func=cmd_history)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
