"""CLI entrypoint for the standalone headless Vest Markets implementation."""

import argparse
import asyncio
import json
from pathlib import Path
import signal

from browser_runner import HeadlessVestRunner
from config import HeadlessConfig, normalize_symbol
from historical import DEFAULT_DB_PATH, HistoricalStore, VestHistoricalCollector
from mcp_server import run_mcp_server


def _add_browser_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--profile-dir", type=Path, default=None, help="Persistent Chromium profile directory.")
    p.add_argument("--executable-path", type=str, default=None, help="Explicit Chromium/Chrome binary path.")
    p.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (for restricted Linux containers).")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone headless Playwright Vest Markets runner.")
    sub = parser.add_subparsers(dest="command", required=True)

    login_p = sub.add_parser("login", help="Open a visible Chromium window to log in and save session state.")
    _add_browser_flags(login_p)

    wlogin_p = sub.add_parser("wallet-login", help="Log in headlessly using VEST_WALLET_PRIVATE_KEY from .env.")
    wlogin_p.add_argument("--headed", action="store_true", help="Show the browser window while signing in.")
    wlogin_p.add_argument("--timeout", type=float, default=45.0, help="Seconds to wait for wallet auth completion.")
    _add_browser_flags(wlogin_p)

    exp_p = sub.add_parser("export-session", help="Export cookies & localStorage to a portable session JSON file.")
    exp_p.add_argument("--output", type=Path, default=Path("session.json"), help="Output session JSON path.")
    _add_browser_flags(exp_p)

    imp_p = sub.add_parser("import-session", help="Import a session JSON file into the local persistent profile.")
    imp_p.add_argument("--input", type=Path, default=Path("session.json"), help="Input session JSON path.")
    _add_browser_flags(imp_p)

    run_p = sub.add_parser("run", help="Run headless multi-tab data collection for one or more Vest symbols.")
    run_p.add_argument("--symbols", nargs="+", default=None, help="Symbols to open in parallel tabs, e.g. BTC-PERP NVDA-USD-PERP.")
    run_p.add_argument("--headed", action="store_true", help="Show the browser window instead of running headless.")
    run_p.add_argument("--dump-path", type=Path, default=None, help="Optional path to periodically write compiled website state JSON.")
    run_p.add_argument("--dump-interval", type=float, default=10.0, help="Seconds between JSON dumps when --dump-path is set.")
    _add_browser_flags(run_p)

    mcp_p = sub.add_parser("serve-mcp", help="Run the standalone vest-headless MCP server over stdio.")
    mcp_p.add_argument("--symbols", nargs="+", default=None, help="Initial symbols to open in parallel tabs.")
    mcp_p.add_argument("--headed", action="store_true", help="Show the browser window instead of running headless.")
    mcp_p.add_argument("--lazy", action="store_true", help="Defer launching Chromium until a tool call needs it.")
    _add_browser_flags(mcp_p)

    bf_p = sub.add_parser("backfill", help="On-demand: fetch historical klines, trades, and market metadata into SQLite.")
    bf_p.add_argument("--symbols", nargs="+", required=True, help="Symbols to collect, e.g. BTC-PERP NVDA-USD-PERP.")
    bf_p.add_argument("--intervals", nargs="+", default=["15m"], help="Kline intervals, e.g. 1m 5m 15m 1h 4h 1d.")
    bf_p.add_argument("--pages", type=int, default=1, help="Number of kline pages to paginate backwards per symbol/interval.")
    bf_p.add_argument("--limit", type=int, default=500, help="Candles per page (default 500).")
    bf_p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="SQLite database path.")
    bf_p.add_argument("--no-trades", action="store_true", help="Skip /v2/trades collection.")
    bf_p.add_argument("--no-metadata", action="store_true", help="Skip /v2/exchangeInfo, /v2/oi, and /v2/ticker/24hr.")

    hs_p = sub.add_parser("history-stats", help="Show row counts and date ranges stored in the historical SQLite database.")
    hs_p.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="SQLite database path.")
    return parser


def _apply_common_overrides(cfg: HeadlessConfig, args: argparse.Namespace) -> HeadlessConfig:
    if getattr(args, "profile_dir", None):
        cfg.profile_dir = args.profile_dir.expanduser().resolve()
    if getattr(args, "executable_path", None):
        cfg.chromium_executable = args.executable_path
    if getattr(args, "no_sandbox", False):
        cfg.no_sandbox = True
    if getattr(args, "symbols", None):
        cfg.symbols = [normalize_symbol(s) for s in args.symbols]
    if getattr(args, "headed", False):
        cfg.headless = False
    return cfg


async def _run_collector(cfg: HeadlessConfig, dump_path: Path | None, dump_interval: float) -> None:
    runner = HeadlessVestRunner(cfg)
    stop_evt = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_evt.set)
        except NotImplementedError:
            pass

    await runner.start()
    print(f"Headless tabs open: {[t['symbol'] for t in await runner.list_tabs()]}")
    try:
        while not stop_evt.is_set():
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=dump_interval)
            except asyncio.TimeoutError:
                pass
            if dump_path is not None:
                dump_path.parent.mkdir(parents=True, exist_ok=True)
                payload = runner.state.compile_website_state()
                dump_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    finally:
        await runner.stop()


def main() -> None:
    args = _build_parser().parse_args()
    cfg = _apply_common_overrides(HeadlessConfig.from_env(), args)
    if args.command == "login":
        asyncio.run(HeadlessVestRunner(cfg).login_interactive())
    elif args.command == "wallet-login":
        print(json.dumps(asyncio.run(HeadlessVestRunner(cfg).login_with_wallet(timeout_s=args.timeout)), indent=2))
    elif args.command == "export-session":
        print(json.dumps(asyncio.run(HeadlessVestRunner(cfg).export_session(args.output)), indent=2))
    elif args.command == "import-session":
        print(json.dumps(asyncio.run(HeadlessVestRunner(cfg).import_session(args.input)), indent=2))
    elif args.command == "run":
        asyncio.run(_run_collector(cfg, args.dump_path, args.dump_interval))
    elif args.command == "serve-mcp":
        asyncio.run(run_mcp_server(cfg, auto_start=not args.lazy))
    elif args.command == "backfill":
        collector = VestHistoricalCollector(db_path=args.db_path)
        res = collector.collect(
            symbols=args.symbols,
            intervals=args.intervals,
            pages=args.pages,
            limit=args.limit,
            include_trades=not args.no_trades,
            include_metadata=not args.no_metadata,
        )
        print(json.dumps(res, indent=2))
    elif args.command == "history-stats":
        print(json.dumps(HistoricalStore(args.db_path).stats(), indent=2))


if __name__ == "__main__":
    main()
