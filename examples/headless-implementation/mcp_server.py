"""Standalone MCP server backed by HeadlessVestRunner (no Chrome extension needed)."""

import asyncio
from typing import Any

from mcp.server.mcpserver import MCPServer

from browser_runner import HeadlessVestRunner
from config import HeadlessConfig
from execution import ExecutionEngine
from historical import HistoricalStore, VestHistoricalCollector
from risk import RiskLimits, compute_account_risk

_RUNNER: HeadlessVestRunner | None = None
_ENGINE = ExecutionEngine(RiskLimits.from_env())

mcp = MCPServer(
    "vest-headless",
    instructions=(
        "Standalone headless Playwright runner for Vest Markets supporting multiple concurrent "
        "symbol tabs, live WebSocket/REST compilation, and account-locked order execution."
    ),
)


def _runner() -> HeadlessVestRunner:
    global _RUNNER
    if _RUNNER is None:
        _RUNNER = HeadlessVestRunner(HeadlessConfig.from_env())
    return _RUNNER


async def _ensure_started() -> HeadlessVestRunner:
    r = _runner()
    if not r.is_running:
        await r.start()
    return r


@mcp.tool(description="Status of the headless Vest runner: running state, profile directory, open tabs, and account lock settings.")
async def headless_status() -> dict[str, Any]:
    r = _runner()
    return {
        "running": r.is_running,
        "headless": r.config.headless,
        "profile_dir": str(r.config.profile_dir),
        "configured_symbols": r.config.symbols,
        "tabs": await r.list_tabs() if r.is_running else [],
        "account_lock": {
            "authorized_account_id": r.config.authorized_account_id,
            "authorized_account_name": r.config.authorized_account_name,
            "max_order_notional_usd": r.config.max_order_notional_usd,
        },
        "stream_summary": {
            "ws_channels": len(r.state.latest),
            "rest_urls": len(r.state.rest_by_url),
            "heartbeats_skipped": r.state.heartbeats,
        },
    }


@mcp.tool(description="Open a headless Vest Markets tab for a symbol (e.g. 'BTC-PERP' or 'NVDA-USD-PERP') to stream its klines, depth, and trades.")
async def open_symbol_tab(symbol: str) -> dict[str, Any]:
    r = await _ensure_started()
    return await r.open_symbol(symbol)


@mcp.tool(description="Close an open headless Vest Markets symbol tab.")
async def close_symbol_tab(symbol: str) -> dict[str, Any]:
    r = _runner()
    if not r.is_running:
        return {"symbol": symbol, "closed": False, "reason": "not_running"}
    return await r.close_symbol(symbol)


@mcp.tool(description="List open tabs managed by the headless Vest runner.")
async def list_tabs() -> list[dict[str, Any]]:
    r = _runner()
    return await r.list_tabs() if r.is_running else []


@mcp.tool(description="Overview of captured headless WebSocket channels, tabs, sockets, heartbeats skipped, and REST paths/URLs.")
async def get_stream_stats(channel_contains: str = "") -> dict[str, Any]:
    return _runner().state.stream_stats(channel_contains)


@mcp.tool(description="Live DOM snapshot from a headless Vest tab (defaults to the first open symbol tab).")
async def get_dom_snapshot(symbol: str | None = None) -> dict[str, Any]:
    r = await _ensure_started()
    return await r.get_dom_snapshot(symbol)


@mcp.tool(description="Latest live @ticker frames across open headless tabs, optionally filtered by symbols.")
async def get_live_prices(symbols: list[str] | None = None) -> dict[str, Any]:
    data = _runner().state.latest_for("@ticker", symbols)
    return data or {"error": "No ticker frames captured yet."}


@mcp.tool(description="Latest live order-book depth frame for a symbol (plus optional recent frames).")
async def get_order_book(symbol: str, recent: int = 0) -> dict[str, Any]:
    s = _runner().state
    books = s.latest_for("@depth", [symbol])
    if not books:
        return {"error": f"No depth frames for {symbol}. Open that symbol tab first."}
    out: dict[str, Any] = {"latest": books}
    if recent > 0:
        out["recent"] = {sym: s.recent(info["channel"], min(recent, 50)) for sym, info in books.items()}
    return out


@mcp.tool(description="Latest live kline frames for a symbol across all intervals captured.")
async def get_live_klines(symbol: str, limit: int = 20) -> dict[str, Any]:
    s = _runner().state
    found = {k: v for k, v in s.matching(("@kline",)).items() if symbol.upper() in k.upper()}
    if not found:
        return {"error": f"No kline frames for {symbol}. Open that symbol tab first."}
    return {k: s.recent(k, min(limit, 100)) for k in found}


@mcp.tool(description="Compiled markets overview across all open headless tabs (exchangeInfo, 24h stats, OI, market hours, WS ticker/depth).")
async def get_markets_overview(symbols: list[str] | None = None) -> dict[str, Any]:
    return _runner().state.compile_markets(symbols)


@mcp.tool(description="Compiled multi-account portfolio overview (balances, capital plans, WS account_state, open positions, orders, payouts).")
async def get_portfolio_overview(account_id: str | None = None) -> dict[str, Any]:
    return _runner().state.compile_portfolio(account_id)


@mcp.tool(description="Compiled notifications (inbox counts, inbox items, and live WS notification events).")
async def get_notifications(limit: int = 20) -> dict[str, Any]:
    return _runner().state.compile_notifications(min(max(limit, 1), 100))


@mcp.tool(description="Unified compilation of all Vest Markets website data observed by the headless runner (plus optional DOM snapshot).")
async def get_website_state(
    sections: list[str] | None = None,
    symbols: list[str] | None = None,
    account_id: str | None = None,
    include_dom: bool = False,
    symbol: str | None = None,
) -> dict[str, Any]:
    r = _runner()
    want_dom = include_dom or bool(sections and any(s.strip().lower() == "dom" for s in sections))
    out = r.state.compile_website_state(sections=sections, symbols=symbols, account_id=account_id)
    if want_dom:
        if "dom" not in out["sections_included"]:
            out["sections_included"].append("dom")
        try:
            await _ensure_started()
            out["dom"] = await r.get_dom_snapshot(symbol)
        except Exception as exc:
            out["dom"] = {"error": str(exc)}
    return out


@mcp.tool(description="Most recent captured REST API response(s) matching a path/URL substring.")
async def get_api_response(path_contains: str) -> dict[str, Any]:
    s = _runner().state
    data = s.rest((path_contains.lower(),))
    return data or {"error": f"No captured API response matching {path_contains!r}.", "captured_urls": sorted(s.rest_by_url)}


@mcp.tool(description="Place a GTC Limit order in the headless Vest browser, locked to VEST_AUTHORIZED_ACCOUNT_NAME and capped at VEST_MAX_ORDER_USD (defaults to dry_run=True).")
async def place_limit_order(
    symbol: str,
    side: str,
    size: float,
    price: float,
    reduce_only: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    r = await _ensure_started()
    return await r.place_limit_order(symbol=symbol, side=side, size=size, price=price, reduce_only=reduce_only, dry_run=dry_run)


@mcp.tool(description="Cancel an open order in the headless Vest browser, locked to VEST_AUTHORIZED_ACCOUNT_NAME (defaults to dry_run=True).")
async def cancel_order(
    symbol: str | None = None,
    order_id_prefix: str | None = None,
    dry_run: bool = True,
) -> dict[str, Any]:
    r = await _ensure_started()
    return await r.cancel_order(symbol=symbol, order_id_prefix=order_id_prefix, dry_run=dry_run)


@mcp.tool(
    description=(
        "On-demand historical data backfill directly from Vest's public REST API into local SQLite "
        "(OHLCV klines, trades, exchangeInfo, OI, 24h stats). Runs only when explicitly called."
    )
)
async def collect_historical_data(
    symbols: list[str],
    intervals: list[str] | None = None,
    pages: int = 1,
    limit: int = 500,
    include_trades: bool = True,
    include_metadata: bool = True,
    db_path: str | None = None,
) -> dict[str, Any]:
    collector = VestHistoricalCollector(db_path=db_path)
    return await asyncio.to_thread(
        collector.collect,
        symbols=symbols,
        intervals=intervals,
        pages=pages,
        limit=limit,
        include_trades=include_trades,
        include_metadata=include_metadata,
    )


@mcp.tool(description="Query stored historical SQLite stats or recent OHLCV klines for a symbol/interval.")
async def query_historical_data(
    symbol: str | None = None,
    interval: str = "15m",
    limit: int = 100,
    db_path: str | None = None,
) -> dict[str, Any]:
    store = HistoricalStore(db_path=db_path)
    if not symbol:
        return await asyncio.to_thread(store.stats)
    klines = await asyncio.to_thread(store.query_klines, symbol, interval, limit)
    return {"db_path": str(store.db_path), "symbol": symbol.upper(), "interval": interval, "count": len(klines), "klines": klines}


def _headless_account_risk(account_id: str | None = None) -> dict[str, Any]:
    r = _runner()
    aid = account_id or r.config.authorized_account_id
    portfolio = r.state.compile_portfolio(aid)
    bundle = portfolio.get("accounts", {}).get(aid) or {"account_id": aid, "name": r.config.authorized_account_name}
    return compute_account_risk(bundle, r.state.latest_for("@ticker"), r.state.latest_for("@depth"))


def _headless_ref_price(symbol: str) -> float | None:
    s = _runner().state
    sym = symbol.strip().upper()
    books = s.latest_for("@depth", [sym])
    if sym in books:
        d = (books[sym].get("data") or {}).get("data") or {}
        if d.get("mid") is not None:
            return float(d["mid"])
    prices = s.latest_for("@ticker", [sym])
    if sym in prices:
        d = (prices[sym].get("data") or {}).get("data") or {}
        px = d.get("markPrice") or d.get("indexPrice")
        if px is not None:
            return float(px)
    return None


@mcp.tool(description="Live computed risk metrics (equity, drawdown buffer, account health, leverage, funding, fail prices) and active RiskLimits / kill switch.")
async def get_risk_status(account_id: str | None = None) -> dict[str, Any]:
    return {
        "limits": _ENGINE.limits.to_dict(),
        "account_risk": _headless_account_risk(account_id),
    }


@mcp.tool(description="Update runtime risk limits or arm/disarm the kill switch.")
async def set_risk_limits(
    max_order_notional_usd: float | None = None,
    min_drawdown_buffer_usd: float | None = None,
    max_daily_loss_usd: float | None = None,
    max_account_leverage: float | None = None,
    max_symbol_exposure_usd: float | None = None,
    kill_switch: bool | None = None,
) -> dict[str, Any]:
    return _ENGINE.update_limits(
        max_order_notional_usd=max_order_notional_usd,
        min_drawdown_buffer_usd=min_drawdown_buffer_usd,
        max_daily_loss_usd=max_daily_loss_usd,
        max_account_leverage=max_account_leverage,
        max_symbol_exposure_usd=max_symbol_exposure_usd,
        kill_switch_active=kill_switch,
    )


@mcp.tool(
    description=(
        "Start a TWAP Limit ('twap_limit') or TWAP Market ('twap_market') order schedule in the headless "
        "browser, risk-checked on every slice and locked to VEST_AUTHORIZED_ACCOUNT_NAME. Defaults to dry_run=True."
    )
)
async def start_twap_order(
    symbol: str,
    side: str,
    total_size: float,
    slices: int = 5,
    interval_seconds: float = 10.0,
    mode: str = "twap_limit",
    limit_price: float | None = None,
    price_offset_bps: float = 0.0,
    max_slippage_bps: float = 15.0,
    reduce_only: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    r = await _ensure_started()

    async def _place(**kwargs: Any) -> dict[str, Any]:
        return await r.place_limit_order(
            symbol=kwargs["symbol"],
            side=kwargs["side"],
            size=kwargs["size"],
            price=kwargs["price"],
            reduce_only=kwargs["reduce_only"],
            dry_run=kwargs["dry_run"],
        )

    return _ENGINE.start_twap(
        symbol=symbol,
        side=side,
        total_size=total_size,
        slices=slices,
        interval_seconds=interval_seconds,
        mode=mode,
        price_fn=_headless_ref_price,
        place_fn=_place,
        risk_fn=lambda: _headless_account_risk(r.config.authorized_account_id),
        limit_price=limit_price,
        price_offset_bps=price_offset_bps,
        max_slippage_bps=max_slippage_bps,
        reduce_only=reduce_only,
        dry_run=dry_run,
    )


@mcp.tool(description="Inspect active or completed TWAP schedules and slice execution results.")
async def get_twap_status(twap_id: str | None = None) -> dict[str, Any]:
    return _ENGINE.get_twap_status(twap_id)


@mcp.tool(description="Cancel a running TWAP order schedule immediately.")
async def cancel_twap_order(twap_id: str) -> dict[str, Any]:
    return _ENGINE.cancel_twap(twap_id)


@mcp.tool(description="List tracked idempotent execution orders (optionally filtered by status).")
async def get_execution_orders(status: str | None = None) -> dict[str, Any]:
    return {"orders": _ENGINE.list_orders(status)}


async def run_mcp_server(config: HeadlessConfig | None = None, auto_start: bool = True) -> None:
    global _RUNNER
    _RUNNER = HeadlessVestRunner(config or HeadlessConfig.from_env())
    if auto_start:
        await _RUNNER.start()
    try:
        await mcp.run_stdio_async()
    finally:
        await _RUNNER.stop()
