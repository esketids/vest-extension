# Vest MCP Bridge (`examples/vest-mcp-bridge`)

Reference MCP server bridging the `vest-extension` Chrome extension (`../../`) to AI agents via MCP stdio and a local WebSocket server (`ws://127.0.0.1:8765`).

## Architecture

```text
AI Agent <--(MCP stdio)--> server.py <--(ws://127.0.0.1:8765)--> Chrome Extension (../../background.js)
                             ├── live_state.py    (in-memory WS/REST/SSE compiler)
                             ├── historical.py    (on-demand Vest REST -> SQLite WAL backfill)
                             ├── risk.py          (live equity, drawdown buffer, pre-trade guards)
                             └── execution.py     (idempotent orders + TWAP Limit / Market)
```

- **Zero credentials relayed:** The extension's `page-hook.js` skips `/auth/` REST paths and WebSocket `AUTH` sends, and redacts any `token`/`secret`/`signature`/`authorization`/`password`/`key` keys before forwarding frames.
- **Origin-locked WebSocket & reconnect replay:** `server.py` accepts only `chrome-extension://` origins on `127.0.0.1:8765`, and `background.js` replays cached REST/WS/SSE state automatically whenever the bridge reconnects.
- **Account-locked execution & risk guards:** `place_limit_order`, `cancel_order`, `navigate_vest`, and `start_twap_order` validate the active Vest tab against `VEST_AUTHORIZED_ACCOUNT_ID` / `VEST_AUTHORIZED_ACCOUNT_NAME` and enforce `RiskLimits` (notional cap `$250`, drawdown buffer, daily loss limit, leverage cap, symbol exposure cap, and kill switch).

## MCP Tools (28)

### Connection & Account
- `bridge_status()` — WebSocket listener & extension connection state/version.
- `list_vest_tabs()` — Open `next.vestmarkets.com` tabs (`id`, `url`, `title`, `active`).
- `get_snapshot(tab_id?)` — Live DOM snapshot (health, value, drawdown left, leverage, market header, visible tabs, passive order form, and structured tables).
- `get_active_account(tab_id?)` — Verifies tab account against `VEST_AUTHORIZED_ACCOUNT_ID` / `VEST_AUTHORIZED_ACCOUNT_NAME`.

### Compiled Website State
- `get_website_state(sections?, symbols?, account_id?, include_dom=False, tab_id?)` — Unified compilation across `markets`, `accounts`, `positions`, `open_orders`, `order_books`, `recent_trades`, `klines`, `history`, `performance`, `notifications`, `user_state`, `payments`, `stream_health`, and optional `dom`.
- `get_markets_overview(symbols?)` — Merges `/v3/exchangeInfo`, `/v3/ticker/24hr`, `/v3/oi`, `/v4/market-hours`, WS `vest_events`, and live WS `@ticker` / `@depth` top-of-book.
- `get_portfolio_overview(account_id?)` — Merges `/v3/accounts`, `/v3/capital/accounts/active`, `/v3/user-state`, per-account WS `account_state` / `capital_account`, open positions, open orders, performance series, and payouts.
- `get_notifications(limit=20)` — Merges notification inbox counts, inbox items, and live WS notification events.

### Real-Time WebSocket Cache
- `get_stream_stats(channel_contains?)` — Active channels, message counts, tabs, sockets, heartbeats skipped, SSE endpoints, subscriptions, and captured REST paths/URLs.
- `get_live_prices(symbols?)` — Latest `@ticker` frames.
- `get_order_book(symbol, recent?)` — Latest `@depth` / `@depth_0.01` frame (plus optional recent frames).
- `get_recent_trades(symbol, limit?)` — Recent `@trades_batch` frames.
- `get_live_klines(symbol, limit?)` — Recent `@kline_*` frames.
- `get_live_account()` — Latest private `account_state` / `capital_account` frames (latest and keyed by `account_id`).
- `get_raw_frames(channel, limit?)` — Last `N` raw frames for any channel name.

### Captured REST History & On-Demand SQLite Backfill
- `get_trade_history()` — Captured trade/order/fill/payout/close REST responses.
- `get_api_response(path_contains)` — Latest captured REST responses matching a URL path/query substring.
- `collect_historical_data(symbols, intervals?, pages?, limit?, include_trades?, include_metadata?, db_path?)` — On-demand backfill from Vest's REST API into local SQLite WAL (`data/vest_history.sqlite`).
- `query_historical_data(symbol?, interval="15m", limit=100, db_path?)` — Query stored SQLite table stats or OHLCV klines.

### Execution, Risk & TWAP (Account-Locked)
- `get_risk_status(account_id?)` — Live computed equity, drawdown buffer, account health, leverage, hourly funding, fail prices, and active `RiskLimits`.
- `set_risk_limits(...)` — Update runtime `RiskLimits` or arm/disarm the kill switch.
- `place_limit_order(symbol, side, size, price, reduce_only=False, dry_run=True, tab_id=None)` — Fills the Limit order form and submits only when `dry_run=False`.
- `cancel_order(symbol=None, order_id_prefix=None, dry_run=True, tab_id=None)` — Switches to Open Orders, matches the authorized row, and clicks Cancel only when `dry_run=False`.
- `navigate_vest(page, symbol=None, section=None, tab_id=None)` — Navigates the authorized tab to `trade`, `portfolio`, or `markets`.
- `start_twap_order(...)` — Starts a `twap_limit` or `twap_market` schedule, risk-checked on every slice.
- `get_twap_status(twap_id?)` — Inspect active or completed TWAP schedules.
- `cancel_twap_order(twap_id)` — Cancel a running TWAP schedule.
- `get_execution_orders(status?)` — List idempotent execution records.

## Setup & Tests

```bash
cd examples/vest-mcp-bridge
uv sync
uv run python tests/test_bridge.py
```

Configure in your MCP client (e.g. Claude Desktop, Cursor, Antigravity):
```json
{
  "mcpServers": {
    "vest-bridge": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/vest-extension/examples/vest-mcp-bridge", "server.py"],
      "env": {
        "VEST_AUTHORIZED_ACCOUNT_ID": "<YOUR_VEST_ACCOUNT_UUID>",
        "VEST_AUTHORIZED_ACCOUNT_NAME": "<YOUR_VEST_ACCOUNT_NAME>",
        "VEST_MAX_ORDER_USD": "250"
      }
    }
  }
}
```
