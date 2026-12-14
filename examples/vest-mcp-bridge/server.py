"""Vest MCP bridge (read-only).

Two data paths:
  * Request/response: tools like get_snapshot ask the extension to read the page right now.
  * Push: the extension streams copies of the WebSocket frames and API responses the Vest
    tab receives; they are cached in live_state.LiveState and served instantly by the live tools.

Routing:
    Agent --(MCP over stdio)--> this process --(WebSocket on 127.0.0.1:8765)--> Chrome extension
    --(chrome.tabs.sendMessage)--> content script on next.vestmarkets.com --> JSON back the same way.

Every request carries a unique id. The extension replies with the same id, so the
matching asyncio Future is resolved and the MCP tool call returns that data.
"""

import asyncio
import json
import logging
import os
import sys
import uuid
from typing import Any

from mcp.server.mcpserver import MCPServer
from websockets.asyncio.server import ServerConnection, serve

from execution import ExecutionEngine
from historical import HistoricalStore, VestHistoricalCollector
from live_state import LiveState
from risk import RiskLimits, compute_account_risk

STATE = LiveState()
ENGINE = ExecutionEngine(RiskLimits.from_env())

# stdout is reserved for the MCP protocol, so all logs go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[vest-bridge] %(message)s")
log = logging.getLogger("vest-bridge")

HOST = "127.0.0.1"
PORT = int(os.environ.get("VEST_BRIDGE_PORT", "8765"))
REQUEST_TIMEOUT_S = 10.0
AUTHORIZED_ACCOUNT_ID = os.environ.get("VEST_AUTHORIZED_ACCOUNT_ID", "00000000-0000-0000-0000-000000000000")
AUTHORIZED_ACCOUNT_NAME = os.environ.get("VEST_AUTHORIZED_ACCOUNT_NAME", "YOUR_ACCOUNT_NAME")
MAX_ORDER_NOTIONAL_USD = float(os.environ.get("VEST_MAX_ORDER_USD", "250"))

mcp = MCPServer(
    "vest-bridge",
    instructions=(
        "Read-only bridge to the user's logged-in Vest Markets tab via a Chrome extension. "
        "Call bridge_status first if a tool reports the extension is not connected."
    ),
)

_client: ServerConnection | None = None
_client_info: dict[str, Any] = {}
_pending: dict[str, asyncio.Future] = {}
_ws_error: str | None = None


async def _ws_handler(ws: ServerConnection) -> None:
    """One connection per extension. Only chrome-extension:// origins are accepted, so
    ordinary websites open in the browser cannot connect to this local port."""
    global _client, _client_info
    origin = ws.request.headers.get("Origin", "") if ws.request else ""
    if not origin.startswith("chrome-extension://"):
        log.warning("Rejected connection from origin %r", origin)
        await ws.close(code=1008, reason="origin not allowed")
        return

    if _client is not None:
        await _client.close(code=1000, reason="replaced by newer connection")
    _client, _client_info = ws, {"origin": origin}
    log.info("Extension connected (%s)", origin)

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            kind = msg.get("type")
            if kind == "hello":
                _client_info.update(msg.get("info", {}))
                continue
            if kind == "ping":
                continue
            if kind == "feed":
                STATE.ingest(msg)
                continue
            fut = _pending.pop(msg.get("id", ""), None)
            if fut and not fut.done():
                fut.set_result(msg)
    finally:
        if _client is ws:
            _client, _client_info = None, {}
            for fut in _pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("Extension disconnected"))
            _pending.clear()
        log.info("Extension disconnected")


async def _call_extension(cmd: str, params: dict[str, Any] | None = None) -> Any:
    if _ws_error:
        raise RuntimeError(_ws_error)
    if _client is None:
        raise RuntimeError(
            "Chrome extension is not connected. Make sure the 'Vest Portfolio JSON Reader' "
            "extension is loaded/reloaded in chrome://extensions and Chrome is open."
        )
    req_id = uuid.uuid4().hex
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _pending[req_id] = fut
    await _client.send(json.dumps({"id": req_id, "cmd": cmd, "params": params or {}}))
    try:
        reply = await asyncio.wait_for(fut, REQUEST_TIMEOUT_S)
    finally:
        _pending.pop(req_id, None)
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error", "Unknown extension error"))
    return reply.get("data")


@mcp.tool(description="Check whether the Chrome extension is connected to this bridge.")
async def bridge_status() -> dict:
    return {
        "websocket": f"ws://{HOST}:{PORT}",
        "listening": _ws_error is None,
        "error": _ws_error,
        "extension_connected": _client is not None,
        "extension": _client_info,
    }


@mcp.tool(description="List open next.vestmarkets.com tabs (id, url, title, active).")
async def list_vest_tabs() -> list | dict:
    try:
        return await _call_extension("list_tabs")
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}


@mcp.tool(
    description=(
        "Read a JSON snapshot of a Vest Markets tab: account health, value, leverage, "
        "unrealized PnL, max drawdown left, in-positions/in-orders, and visible table rows. "
        "Uses the active Vest tab unless tab_id is given."
    )
)
async def get_snapshot(tab_id: int | None = None) -> dict:
    try:
        return await _call_extension("get_snapshot", {"tabId": tab_id})
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}

# ---------------------------------------------------------------------------
# Live feed tools (real-time WebSocket path). These read the in-memory cache and
# return instantly; the extension keeps it current as the Vest tab receives frames.
# Only channels the open Vest tab subscribes to are available (e.g. depth for the
# market currently on screen, tickers for watched/held symbols).
# ---------------------------------------------------------------------------

_NO_DATA = (
    "No live frames yet. Reload the Vest tab once after (re)loading the extension "
    "so the page hook can attach before Vest opens its sockets."
)


@mcp.tool(description="Overview of the live feed: channels seen, message counts, seconds since last update, tabs, sockets, heartbeats skipped, page subscriptions, and captured REST paths/URLs.")
async def get_stream_stats(channel_contains: str = "") -> dict:
    return {
        "source_tab": STATE.source,
        "tabs": STATE.tabs,
        "sockets": STATE.sockets,
        "channels": STATE.channels(channel_contains),
        "recent_subscriptions": list(STATE.subscriptions)[-20:],
        "heartbeats_skipped": STATE.heartbeats,
        "binary_frames_skipped": STATE.binary_frames,
        "sse_endpoints": sorted(STATE.sse_latest),
        "rest_paths": sorted(STATE.rest_latest),
        "rest_urls": sorted(STATE.rest_by_url),
        "hint": None if (STATE.latest or STATE.rest_by_url) else _NO_DATA,
    }


@mcp.tool(description="Latest live ticker (mark/mid/index price) frames per symbol, e.g. symbols=['GOOGL','ANT']. Omit symbols for all.")
async def get_live_prices(symbols: list[str] | None = None) -> dict:
    data = STATE.latest_for("@ticker", symbols)
    return data or {"error": _NO_DATA if not STATE.latest else "No ticker frames for those symbols yet."}


@mcp.tool(description="Latest live order-book depth frame for a symbol (e.g. 'GOOGL-USD-PERP' or 'GOOGL'). Matches @depth and @depth_0.01 channels. Set recent>0 to also return the last N raw depth frames.")
async def get_order_book(symbol: str, recent: int = 0) -> dict:
    books = STATE.latest_for("@depth", [symbol])
    if not books:
        return {"error": f"No depth frames for {symbol}. Open that market's trade page in the Vest tab."}
    out: dict = {"latest": books}
    if recent > 0:
        out["recent"] = {s: STATE.recent(info["channel"], min(recent, 50)) for s, info in books.items()}
    return out


@mcp.tool(description="Latest live trades for a symbol from the trades_batch stream.")
async def get_recent_trades(symbol: str, limit: int = 20) -> dict:
    found = STATE.latest_for("@trades_batch", [symbol])
    if not found:
        return {"error": f"No trade frames for {symbol}. Open that market's trade page in the Vest tab."}
    return {s: STATE.recent(f"{s}@trades_batch", min(limit, 100)) for s in found}


@mcp.tool(description="Latest live candlestick (kline) frames for a symbol.")
async def get_live_klines(symbol: str, limit: int = 20) -> dict:
    found = {k: v for k, v in STATE.matching(("@kline",)).items() if symbol.upper() in k.upper()}
    if not found:
        return {"error": f"No kline frames for {symbol}. Open that market's chart in the Vest tab."}
    return {k: STATE.recent(k, min(limit, 100)) for k in found}


@mcp.tool(description="Latest private account frames: account_state (positions, orders, balances) and capital_account (drawdown floor, limits, breach info), both latest and keyed by account_id.")
async def get_live_account() -> dict:
    data = STATE.matching(("account", "capital", "position", "order", "balance"))
    if not data and not STATE.account_state_by_id and not STATE.capital_account_by_id:
        return {"error": _NO_DATA if not STATE.latest else "No private account frames yet."}
    return {
        **data,
        "accounts_by_id": {
            aid: {"age_s": STATE._age(e.get("ts")), "data": e.get("data")}
            for aid, e in STATE.account_state_by_id.items()
        },
        "capital_accounts_by_id": {
            aid: {"age_s": STATE._age(e.get("ts")), "data": e.get("data")}
            for aid, e in STATE.capital_account_by_id.items()
        },
    }


@mcp.tool(description="Last N raw frames for an exact channel name (see get_stream_stats). For inspecting message formats.")
async def get_raw_frames(channel: str, limit: int = 10) -> list | dict:
    frames = STATE.recent(channel, min(limit, 100))
    return frames or {"error": f"No frames for channel {channel!r}."}


# ---------------------------------------------------------------------------
# History tools (asynchronous REST path). Captured whenever the page loads these
# endpoints, e.g. when the Trade History / Order History tabs are opened.
# ---------------------------------------------------------------------------


@mcp.tool(description="Most recent captured trade/order/position/payout history responses from Vest's API. Open the Trade History or Order History tab in Vest to refresh them.")
async def get_trade_history() -> dict:
    data = STATE.rest(("history", "trades", "fills", "payouts", "positions/close"))
    return data or {
        "error": "No history captured yet. Open the Trade History (or Order History) tab on the Vest portfolio page once."
    }


@mcp.tool(description="Most recent captured Vest API response(s) whose path/URL contains the given text, e.g. 'positions/opened' or 'capital/accounts'.")
async def get_api_response(path_contains: str) -> dict:
    data = STATE.rest((path_contains.lower(),))
    return data or {"error": f"No captured API response matching {path_contains!r}.", "captured_urls": sorted(STATE.rest_by_url)}


@mcp.tool(
    description=(
        "Compiled overview of all Vest Markets instruments: merges /v3/exchangeInfo, 24hr stats, "
        "open interest, market hours, trading state WS events, and live WS ticker/depth top-of-book. "
        "Optionally filter by symbols=['BTC-PERP','GOOGL']."
    )
)
async def get_markets_overview(symbols: list[str] | None = None) -> dict:
    if not (STATE.latest or STATE.rest_by_url):
        return {"error": _NO_DATA}
    return STATE.compile_markets(symbols)


@mcp.tool(
    description=(
        "Compiled overview of all Vest accounts: merges /v3/accounts, /v3/capital/accounts/active, "
        "/v3/user-state, per-account WS account_state/capital_account, open positions, open orders, "
        "performance series, and payouts. Optionally filter to a single account_id."
    )
)
async def get_portfolio_overview(account_id: str | None = None) -> dict:
    if not (STATE.latest or STATE.rest_by_url):
        return {"error": _NO_DATA}
    return STATE.compile_portfolio(account_id)


@mcp.tool(description="Compiled Vest notifications: inbox counts, recent inbox items, and live WS notification events.")
async def get_notifications(limit: int = 20) -> dict:
    if not (STATE.latest or STATE.rest_by_url):
        return {"error": _NO_DATA}
    return STATE.compile_notifications(min(max(limit, 1), 100))


@mcp.tool(
    description=(
        "Unified compilation of all data observed from the Vest Markets website (REST + WebSocket + SSE, "
        "plus optional live DOM snapshot when include_dom=True or 'dom' in sections). "
        "Supported sections: markets, accounts, positions, open_orders, order_books, recent_trades, "
        "klines, history, performance, notifications, user_state, payments, stream_health, dom."
    )
)
async def get_website_state(
    sections: list[str] | None = None,
    symbols: list[str] | None = None,
    account_id: str | None = None,
    include_dom: bool = False,
    tab_id: int | None = None,
) -> dict:
    want_dom = include_dom or bool(sections and any(s.strip().lower() == "dom" for s in sections))
    out = STATE.compile_website_state(sections=sections, symbols=symbols, account_id=account_id)
    if want_dom:
        if "dom" not in out["sections_included"]:
            out["sections_included"].append("dom")
        try:
            out["dom"] = await _call_extension("get_snapshot", {"tabId": tab_id})
        except (RuntimeError, asyncio.TimeoutError) as exc:
            out["dom"] = {"error": str(exc) or "Timed out waiting for the extension"}
    return out


@mcp.tool(description="Check which Vest account is currently displayed in the tab and whether it matches the configured authorized account lock.")
async def get_active_account(tab_id: int | None = None) -> dict:
    try:
        snap = await _call_extension("get_snapshot", {"tabId": tab_id})
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}
    return {
        "tab_account": snap.get("activeAccount"),
        "rest_account_ids_seen": STATE.active_account_ids_from_rest(),
        "server_lock": {
            "authorized_account_id": AUTHORIZED_ACCOUNT_ID,
            "authorized_account_name": AUTHORIZED_ACCOUNT_NAME,
            "max_order_notional_usd": MAX_ORDER_NOTIONAL_USD,
        },
    }


async def _verify_account_hash(tab_id: int | None, action: str) -> dict | None:
    """Return an error dict if the target tab's account hash does not match AUTHORIZED_ACCOUNT_ID."""
    if tab_id is None:
        return None
    snap = await _call_extension("get_snapshot", {"tabId": tab_id})
    acct = snap.get("activeAccount") or {}
    tab_hash = acct.get("storedAccountId")
    if (tab_hash and tab_hash != AUTHORIZED_ACCOUNT_ID) or not acct.get("isAuthorized"):
        return {
            "error": (
                f"Account hash mismatch on {action}: tab has {tab_hash or acct.get('displayedName')!r}, "
                f"expected {AUTHORIZED_ACCOUNT_ID!r} ({AUTHORIZED_ACCOUNT_NAME})."
            ),
            "activeAccount": acct,
        }
    return None


@mcp.tool(
    description=(
        "Place a GTC Limit order on Vest Markets, hard-locked to the configured authorized account "
        "(VEST_AUTHORIZED_ACCOUNT_NAME / VEST_AUTHORIZED_ACCOUNT_ID) and capped at MAX_ORDER_NOTIONAL_USD. "
        "Defaults to dry_run=True (fills the order form without clicking Submit)."
    )
)
async def place_limit_order(
    symbol: str,
    side: str,
    size: float,
    price: float,
    reduce_only: bool = False,
    dry_run: bool = True,
    tab_id: int | None = None,
) -> dict:
    side_norm = side.strip().lower()
    if side_norm not in ("buy", "sell"):
        return {"error": f"Invalid side {side!r}; must be 'buy' or 'sell'."}
    if price <= 0 or size <= 0:
        return {"error": "price and size must be positive numbers."}
    notional = round(price * size, 2)
    if not reduce_only and notional > MAX_ORDER_NOTIONAL_USD:
        return {
            "error": (
                f"Order notional ${notional} exceeds safety cap ${MAX_ORDER_NOTIONAL_USD:.2f} "
                "(override with VEST_MAX_ORDER_USD env var or use reduce_only=True)."
            )
        }
    try:
        if err := await _verify_account_hash(tab_id, "place_limit_order"):
            return err
        return await _call_extension(
            "place_limit_order",
            {
                "tabId": tab_id,
                "symbol": symbol,
                "side": side_norm,
                "size": size,
                "price": price,
                "reduceOnly": reduce_only,
                "dryRun": dry_run,
            },
        )
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}


@mcp.tool(
    description=(
        "Cancel an open order on Vest Markets, hard-locked to the configured authorized account "
        "(VEST_AUTHORIZED_ACCOUNT_NAME / VEST_AUTHORIZED_ACCOUNT_ID). "
        "Filter by order_id_prefix and/or symbol. Defaults to dry_run=True."
    )
)
async def cancel_order(
    symbol: str | None = None,
    order_id_prefix: str | None = None,
    dry_run: bool = True,
    tab_id: int | None = None,
) -> dict:
    try:
        if err := await _verify_account_hash(tab_id, "cancel_order"):
            return err
        return await _call_extension(
            "cancel_order",
            {
                "tabId": tab_id,
                "symbol": symbol,
                "orderIdPrefix": order_id_prefix,
                "dryRun": dry_run,
            },
        )
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}


@mcp.tool(
    description=(
        "Navigate the authorized Vest tab to 'trade' (with symbol, e.g. 'GOOGL-USD-PERP'), "
        "'portfolio' (with optional section like 'Trade History', 'Open Orders', 'Active Positions'), or 'markets'."
    )
)
async def navigate_vest(
    page: str,
    symbol: str | None = None,
    section: str | None = None,
    tab_id: int | None = None,
) -> dict:
    p = page.strip().lower()
    if p == "trade":
        if not symbol:
            return {"error": "symbol is required when page='trade' (e.g. 'GOOGL-USD-PERP')."}
        sym = symbol.strip().upper()
        if "-" not in sym:
            sym = f"{sym}-USD-PERP"
        url = f"https://next.vestmarkets.com/trade/{sym}"
    elif p == "portfolio":
        url = "https://next.vestmarkets.com/portfolio"
    elif p == "markets":
        url = "https://next.vestmarkets.com/markets"
    else:
        return {"error": f"Invalid page {page!r}; must be 'trade', 'portfolio', or 'markets'."}

    try:
        if err := await _verify_account_hash(tab_id, "navigate_vest"):
            return err
        return await _call_extension("navigate", {"tabId": tab_id, "url": url, "section": section})
    except (RuntimeError, asyncio.TimeoutError) as exc:
        return {"error": str(exc) or "Timed out waiting for the extension"}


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
) -> dict:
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
) -> dict:
    store = HistoricalStore(db_path=db_path)
    if not symbol:
        return await asyncio.to_thread(store.stats)
    klines = await asyncio.to_thread(store.query_klines, symbol, interval, limit)
    return {"db_path": str(store.db_path), "symbol": symbol.upper(), "interval": interval, "count": len(klines), "klines": klines}


def _live_account_risk(account_id: str | None = None) -> dict[str, Any]:
    aid = account_id or AUTHORIZED_ACCOUNT_ID
    portfolio = STATE.compile_portfolio(aid)
    bundle = portfolio.get("accounts", {}).get(aid) or {"account_id": aid, "name": AUTHORIZED_ACCOUNT_NAME}
    return compute_account_risk(bundle, STATE.latest_for("@ticker"), STATE.latest_for("@depth"))


def _live_ref_price(symbol: str) -> float | None:
    sym = symbol.strip().upper()
    books = STATE.latest_for("@depth", [sym])
    if sym in books:
        d = (books[sym].get("data") or {}).get("data") or {}
        if d.get("mid") is not None:
            return float(d["mid"])
    prices = STATE.latest_for("@ticker", [sym])
    if sym in prices:
        d = (prices[sym].get("data") or {}).get("data") or {}
        px = d.get("markPrice") or d.get("indexPrice")
        if px is not None:
            return float(px)
    return None


@mcp.tool(description="Live computed risk metrics (equity, drawdown buffer, account health, leverage, funding, fail prices) and active RiskLimits / kill switch.")
async def get_risk_status(account_id: str | None = None) -> dict:
    return {
        "limits": ENGINE.limits.to_dict(),
        "account_risk": _live_account_risk(account_id),
    }


@mcp.tool(description="Update runtime risk limits or arm/disarm the kill switch.")
async def set_risk_limits(
    max_order_notional_usd: float | None = None,
    min_drawdown_buffer_usd: float | None = None,
    max_daily_loss_usd: float | None = None,
    max_account_leverage: float | None = None,
    max_symbol_exposure_usd: float | None = None,
    kill_switch: bool | None = None,
) -> dict:
    return ENGINE.update_limits(
        max_order_notional_usd=max_order_notional_usd,
        min_drawdown_buffer_usd=min_drawdown_buffer_usd,
        max_daily_loss_usd=max_daily_loss_usd,
        max_account_leverage=max_account_leverage,
        max_symbol_exposure_usd=max_symbol_exposure_usd,
        kill_switch_active=kill_switch,
    )


@mcp.tool(
    description=(
        "Start a TWAP Limit ('twap_limit') or TWAP Market ('twap_market') order schedule, "
        "risk-checked on every slice and locked to the configured authorized account. Defaults to dry_run=True."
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
    tab_id: int | None = None,
) -> dict:
    async def _place(**kwargs: Any) -> dict:
        if err := await _verify_account_hash(tab_id, "start_twap_order"):
            return err
        return await _call_extension(
            "place_limit_order",
            {
                "tabId": tab_id,
                "symbol": kwargs["symbol"],
                "side": kwargs["side"],
                "size": kwargs["size"],
                "price": kwargs["price"],
                "reduceOnly": kwargs["reduce_only"],
                "dryRun": kwargs["dry_run"],
            },
        )

    return ENGINE.start_twap(
        symbol=symbol,
        side=side,
        total_size=total_size,
        slices=slices,
        interval_seconds=interval_seconds,
        mode=mode,
        price_fn=_live_ref_price,
        place_fn=_place,
        risk_fn=lambda: _live_account_risk(AUTHORIZED_ACCOUNT_ID),
        limit_price=limit_price,
        price_offset_bps=price_offset_bps,
        max_slippage_bps=max_slippage_bps,
        reduce_only=reduce_only,
        dry_run=dry_run,
    )


@mcp.tool(description="Inspect active or completed TWAP schedules and slice execution results.")
async def get_twap_status(twap_id: str | None = None) -> dict:
    return ENGINE.get_twap_status(twap_id)


@mcp.tool(description="Cancel a running TWAP order schedule immediately.")
async def cancel_twap_order(twap_id: str) -> dict:
    return ENGINE.cancel_twap(twap_id)


@mcp.tool(description="List tracked idempotent execution orders (optionally filtered by status).")
async def get_execution_orders(status: str | None = None) -> dict:
    return {"orders": ENGINE.list_orders(status)}


async def main() -> None:
    global _ws_error
    try:
        ws_server = await serve(_ws_handler, HOST, PORT)
    except OSError as exc:
        # e.g. another agent session already runs the bridge on this port.
        _ws_error = f"Could not listen on ws://{HOST}:{PORT}: {exc}"
        log.error(_ws_error)
        ws_server = None
    else:
        log.info("Listening for the extension on ws://%s:%d", HOST, PORT)

    try:
        await mcp.run_stdio_async()
    finally:
        if ws_server is not None:
            ws_server.close()


if __name__ == "__main__":
    asyncio.run(main())
