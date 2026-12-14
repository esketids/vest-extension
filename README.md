# VEST Extension (`vest-extension`)

A Manifest V3 Chrome extension (**Vest Portfolio JSON Reader**, `v1.5.0`) that passively captures live Vest Markets (`https://next.vestmarkets.com/*`) WebSocket, REST, Server-Sent Events (SSE), and DOM state—exposing a live JSON popup viewer and streaming data and account-locked Limit execution to local MCP servers over `ws://127.0.0.1:8765`.

> **Repository Layout**
> - **Root (`/`)**: The unpackable Chrome extension (`manifest.json`, `page-hook.js`, `feed-relay.js`, `background.js`, `content.js`, `popup.html`, `popup.js`). Load the repository root directly in `chrome://extensions`.
> - **[`examples/`](./examples/)**: Reference MCP bridge server (`vest-mcp-bridge`), standalone Playwright headless collector (`headless-implementation`), and market-data / Yahoo Finance / backtesting utility scripts (`scripts`).

---

## 1. Extension Overview & File Map

```text
https://next.vestmarkets.com/*
  ├── page-hook.js      (MAIN world, document_start)  ─► Taps WebSocket, fetch/XHR, EventSource; redacts secrets
  ├── feed-relay.js     (ISOLATED, document_start)    ─► Priority-batched relay (250 ms) to service worker
  ├── content.js        (ISOLATED, document_idle)     ─► DOM snapshots, account lock, Limit/Cancel automation
  │
  ▼ chrome.runtime
background.js           (MV3 Service Worker)          ─► Compiled cache + ws://127.0.0.1:8765 bridge + replay
  ├── popup.html / popup.js                           ─► Live 1s DOM / Feed JSON viewer, Copy & Download
  └── Local MCP Server (e.g. examples/vest-mcp-bridge) ─► Consumes live stream & sends RPC commands
```

| File | Execution World / Timing | Role |
|---|---|---|
| [`manifest.json`](./manifest.json) | MV3 Manifest | Declares `activeTab`, `alarms`, and `scripting` permissions, `https://next.vestmarkets.com/*` host permission, content scripts, background service worker, and popup action. |
| [`page-hook.js`](./page-hook.js) | `MAIN` world at `document_start` | Wraps `window.WebSocket`, `window.fetch`, `XMLHttpRequest`, and `window.EventSource` before Vest opens sockets; strips auth routes/frames and redacts sensitive keys. |
| [`feed-relay.js`](./feed-relay.js) | Isolated world at `document_start` | Listens for `__vest_bridge_feed__` `postMessage` events and forwards bounded, priority-ordered batches (`VEST_FEED`) to `background.js`. |
| [`background.js`](./background.js) | MV3 Service Worker | Maintains the compiled in-memory cache (`wsLatest`, `restByKey`, `sseLatest`, `sockets`, `subscriptions`, `tabs`), manages the `ws://127.0.0.1:8765` bridge & replay, and routes RPC commands. |
| [`content.js`](./content.js) | Isolated world at `document_idle` | Compiles structured DOM snapshots (`GET_SNAPSHOT`), enforces the authorized-account lock, and drives `PLACE_LIMIT_ORDER`, `CANCEL_ORDER`, and `SELECT_TAB`. |
| [`popup.html`](./popup.html) / [`popup.js`](./popup.js) | Browser Action Popup | Polls either live tab DOM (`Mode: DOM`) or compiled background cache (`Mode: Feed`) every `1s`, with `Pause`/`Resume`, `Copy JSON`, and `Download`. |

---

## 2. Extension Data Captured

The extension only observes traffic on `*.vestmarkets.com` and compiles four data layers:

### A. Real-Time WebSocket Streams (`page-hook.js` → `background.js`)
Tracks both `public` and `/private` WebSocket connections:
- **Lifecycle (`ws_lifecycle`):** Socket `open` and `close` events (with close code and URL) in `cache.sockets`.
- **Subscriptions (`ws_sub`):** Outbound `SUBSCRIBE` requests sent by the page (last `50` retained in `cache.subscriptions`).
- **Heartbeat Separation (`ws_heartbeat`):** `{"data":"pong"}` and `{"result":null,"id":...}` frames increment `cache.heartbeats` instead of polluting channel state.
- **Latest Channel Frames (`wsLatest`):** JSON messages are keyed by the first matching channel identifier (`channel`, `stream`, `topic`, `e`, `event`, `type`, `method`, including nested `data.*`), covering:
  - Public market channels: `@ticker`, `@depth` / `@depth_0.01`, `@trades_batch`, `@kline_*`, `vest_events`
  - Private account channels: `account_state`, `capital_account`, `notifications`

### B. REST API Responses (`fetch` + `XMLHttpRequest`)
- Intercepts JSON responses from both `window.fetch` (via `res.clone()`) and `XMLHttpRequest`.
- Keys responses in `cache.restByKey` by canonical `pathname?sorted_query` (`canonicalRestKey`) so concurrent queries (e.g., `/v3/trades?symbol=BTC-PERP` vs. `/v3/trades?symbol=NVDA-USD-PERP`) never overwrite each other.
- Retains up to `250` unique endpoints (`MAX_REST_CACHE`, evicting oldest by timestamp) across market metadata (`/v3/exchangeInfo`, `/v3/ticker/24hr`, `/v3/ticker/latest`, `/v3/oi`, `/v4/market-hours`), account/capital state (`/v3/accounts`, `/v3/capital/accounts/active`, `/v3/user-state`), positions, orders, history, and notifications.

### C. Server-Sent Events (`EventSource`)
- Intercepts `window.EventSource` messages on `*.vestmarkets.com` and stores the latest parsed payload per URL in `cache.sseLatest`.

### D. Live DOM Snapshots (`GET_SNAPSHOT` in `content.js`)
Reads the rendered UI on demand and returns:
- **Page & Symbol:** `timestamp`, `url`, `title`, `pathname`, `symbol` (from `/trade/<SYMBOL>`).
- **Account Lock State (`activeAccount`):** `displayedName`, `storedAccountId`, `authorizedAccountId`, `authorizedAccountName`, `isAuthorized`.
- **Account Summary (`account`):** `accountHealth`, `accountValue`, `leverage`, `unrealizedPnl`, `maxDrawdownLeft`, `inPositions`, `inOrders`.
- **Market Header (`marketHeader`):** `markPrice`, `indexPrice`, `change24h`, `volume24h`, `openInterest`, `fundingRate`.
- **UI & Order Form (`tabs`, `orderForm`):** visible `[role='tab']` elements and passive order form state (`orderType`, `side`, `leverage`, up to 6 `inputs`, `available`, `margin`, `estLiqPrice`).
- **Tables (`tableRows`, `tables`):** raw cell arrays plus structured `{headers, rows, objects}` maps for visible HTML/ARIA tables.

---

## 3. Core Extension Features

- **Priority-Preserving Batch Relay (`feed-relay.js`):** Flushes every `250 ms` across two queues so high-frequency public market ticks never evict account/REST updates:
  - `priorityQueue` (cap `250`, immediate flush at `25`): REST responses, SSE messages, WS lifecycle/subscriptions, binary markers, and all `/private` WS frames.
  - `streamQueue` (cap `400`): public market WS ticks.
- **MV3 Resilience & Reconnect Replay (`background.js`):**
  - Sends a `20s` WebSocket `ping` keepalive while connected so the MV3 service worker stays awake.
  - Runs a `chrome.alarms` (`"bridge-reconnect"`) check every `30s` (`0.5` min) plus startup/install/feed reconnect triggers.
  - Buffers up to `200` non-heartbeat events in `pendingReplay` while disconnected and replays `sockets`, `restByKey`, `wsLatest`, `sseLatest`, and `pendingReplay` in `50`-item `feed` chunks upon reconnection.
- **Popup JSON Viewer (`popup.html` / `popup.js`):**
  - Toggle `Mode: DOM` vs. `Mode: Feed` (`GET_COMPILED_STATE`), `Pause (1s)` / `Resume (1s)`, `Copy JSON`, and `Download` (`vest-<mode>-<timestamp>.json`).
- **Zero-Credential Redaction (`page-hook.js`):**
  - Skips REST URLs matching `/\/auth\//` and never records outbound WebSocket `AUTH` sends.
  - Recursively replaces any JSON property key matching `/token|secret|signature|authorization|password|private.?key|api.?key/i` with `"[redacted]"` (up to depth `12`).
- **Account-Locked Execution & Navigation (`content.js` & `background.js`):**
  - Read-only inspection works on any Vest tab.
  - Mutating actions (`place_limit_order`, `cancel_order`, `navigate`, `SELECT_TAB`) require the target tab to match `AUTHORIZED_ACCOUNT_NAME` and `AUTHORIZED_ACCOUNT_ID` in [`content.js`](./content.js), enforce `dryRun` form-fill verification, guard against submit-button side mismatches, and restrict `navigate` URLs to `https://next.vestmarkets.com/`.

---

## 4. How the Extension Interacts with an MCP Server

The extension acts as a **WebSocket client** connecting to a local MCP server listening on `ws://127.0.0.1:8765`. Any MCP server (including [`examples/vest-mcp-bridge/server.py`](./examples/vest-mcp-bridge/server.py)) can implement this lightweight protocol:

### Connection & Security Handshake
1. **Localhost + Origin Check:** `background.js` initiates `new WebSocket("ws://127.0.0.1:8765")`. The MCP server should validate the HTTP `Origin` header starts with `chrome-extension://` so untrusted browser tabs cannot connect.
2. **Hello & Replay:** Immediately on `onopen`, `background.js` sends:
   ```json
   {"type": "hello", "info": {"version": "1.5.0"}}
   ```
   followed by `50`-item `feed` chunks replaying cached `sockets`, `restByKey`, `wsLatest`, `sseLatest`, and `pendingReplay`.
3. **Keepalive:** Every `20s`, `background.js` sends `{"type": "ping"}`.

### Extension → MCP Server: Live `feed` Stream
As the Vest tab receives data, `background.js` pushes batches:
```json
{
  "type": "feed",
  "tabId": 123456,
  "url": "https://next.vestmarkets.com/trade/BTC-PERP",
  "items": [
    {"kind": "ws", "socket": "public", "ts": 1700000000000, "data": {"channel": "BTC-PERP@ticker", "data": {}}},
    {"kind": "rest", "method": "GET", "url": "https://next.vestmarkets.com/v3/exchangeInfo", "status": 200, "ts": 1700000000000, "body": {}}
  ]
}
```
The MCP server's in-memory store (e.g., [`examples/vest-mcp-bridge/live_state.py`](./examples/vest-mcp-bridge/live_state.py)) ingests these items and serves MCP read tools (`get_markets_overview`, `get_portfolio_overview`, `get_live_prices`, `get_order_book`, `get_website_state`, etc.) instantaneously without blocking on browser round-trips.

### MCP Server → Extension: Request/Response RPC (`{id, cmd, params}`)
When an MCP tool needs active DOM state or UI automation, the MCP server generates a unique request `id` and sends JSON over the same WebSocket; `background.js` routes it to the target tab's `content.js` and returns `{id, ok, data}` or `{id, ok, error}`:

| `cmd` | `params` | Extension Behavior |
|---|---|---|
| `list_tabs` | `{}` | Returns all open `https://next.vestmarkets.com/*` tabs (`id`, `url`, `title`, `active`). |
| `get_snapshot` | `{tabId?}` | Calls `GET_SNAPSHOT` on `content.js` (dynamically injects `content.js` via `chrome.scripting` if the tab predates extension reload). |
| `place_limit_order` | `{tabId?, symbol, side, size, price, reduceOnly?, dryRun?}` | Requires authorized tab on `/trade/<SYMBOL>`. Switches to Limit tab & side, fills Price/Size (auto-handling `USD` vs. base unit), syncs `Reduce Only`, verifies submit button side, and clicks Submit only if `dryRun=false`. |
| `cancel_order` | `{tabId?, symbol?, orderIdPrefix?, dryRun?}` | Requires authorized tab. Switches to `Open Orders`, filters by authorized account name + `orderIdPrefix` + `symbol`, and clicks Cancel only if `dryRun=false`. |
| `navigate` | `{tabId?, url, section?}` | Requires authorized tab; restricts `url` to `https://next.vestmarkets.com/`, navigates, waits for load, and optionally clicks a UI tab via `SELECT_TAB`. |

---

## 5. AI Agent Quick-Setup Playbook

If you are an **AI coding agent** setting up `vest-extension` + its MCP bridge for a user, follow these steps in order:

1. **Clone & Install MCP Bridge Dependencies:**
   ```bash
   git clone https://github.com/esketids/vest-extension.git
   cd vest-extension/examples/vest-mcp-bridge
   uv sync
   uv run python tests/test_bridge.py   # verify bridge & tests pass locally
   ```
2. **Optional — Configure Account Lock (only if enabling order/navigation tools):**
   - Ask the user for their Vest account display name and account UUID (do **not** guess or hardcode personal IDs).
   - Update `AUTHORIZED_ACCOUNT_ID` and `AUTHORIZED_ACCOUNT_NAME` at the top of [`content.js`](./content.js).
   - Pass the matching values as `VEST_AUTHORIZED_ACCOUNT_ID` and `VEST_AUTHORIZED_ACCOUNT_NAME` in the MCP server's `env` below.
   - *(Read-only market/portfolio monitoring works out of the box without changing the lock.)*
3. **Register the MCP Server in the User's MCP Client Config** (Claude Desktop, Cursor, Antigravity, etc.):
   ```json
   {
     "mcpServers": {
       "vest-bridge": {
         "command": "uv",
         "args": [
           "run",
           "--directory",
           "/ABS/PATH/TO/vest-extension/examples/vest-mcp-bridge",
           "server.py"
         ],
         "env": {
           "VEST_AUTHORIZED_ACCOUNT_ID": "00000000-0000-0000-0000-000000000000",
           "VEST_AUTHORIZED_ACCOUNT_NAME": "YOUR_ACCOUNT_NAME",
           "VEST_MAX_ORDER_USD": "250"
         }
       }
     }
   }
   ```
4. **Instruct the User to Load the Chrome Extension:**
   - Open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select the cloned `vest-extension/` **root directory** (where `manifest.json` lives).
   - Open or **refresh (`Cmd+R` / `Ctrl+R`)** a logged-in `https://next.vestmarkets.com/trade/BTC-PERP` tab so `page-hook.js` attaches at `document_start` before WebSockets open.
5. **Verify End-to-End via MCP Tool Calls:**
   - Call `bridge_status()` → confirm `"listening": true` and `"extension_connected": true`.
   - Call `list_vest_tabs()` → confirm at least one Vest tab is visible.
   - Call `get_website_state(sections=["markets", "stream_health"])` → confirm live markets and WebSocket channels are populated.
   - Before any order placement, call `get_active_account()` and always test with `dry_run=True` first.

---

## 6. Human Operating Guide

1. **Install / Reload:**
   - Open `chrome://extensions` → enable **Developer mode** → click **Load unpacked** → choose this repository's root directory.
   - Anytime you edit `.js`/`.html` files, click **Reload** on the extension card and **refresh any open Vest tabs**.
2. **Inspect Live Data Without an MCP Server:**
   - Open any `https://next.vestmarkets.com/*` tab, click the **Vest JSON Snapshot** extension icon, and switch between **Mode: DOM** and **Mode: Feed**.
   - Click **Download** in `Mode: Feed` to save a `vest-feed-<timestamp>.json` snapshot you can feed directly into [`examples/scripts/pull_vest_markets.py`](./examples/scripts/pull_vest_markets.py).
3. **Troubleshooting:**
   - *No WS/REST data in Feed mode or `get_stream_stats`:* Refresh the Vest tab so `page-hook.js` runs before WebSocket connections open.
   - *`extension_connected: false` in `bridge_status()`:* Confirm only one MCP bridge process is bound to `127.0.0.1:8765` (`VEST_BRIDGE_PORT` can override if needed), then reload the extension in `chrome://extensions`.
   - *Order or navigation blocked by account lock:* Switch to your configured account in Vest's header and verify `AUTHORIZED_ACCOUNT_ID` / `AUTHORIZED_ACCOUNT_NAME` in [`content.js`](./content.js) match `VEST_AUTHORIZED_ACCOUNT_ID` / `VEST_AUTHORIZED_ACCOUNT_NAME`.

---

## 7. `examples/` Directory

| Path | Description |
|---|---|
| [`examples/vest-mcp-bridge/`](./examples/vest-mcp-bridge/) | Full reference MCP server (`server.py`, `live_state.py`, `historical.py`, `risk.py`, `execution.py`, `tests/test_bridge.py`) demonstrating how an MCP server connects to this extension, compiles state, backfills historical SQLite data, checks risk limits, and runs TWAP orders. |
| [`examples/headless-implementation/`](./examples/headless-implementation/) | Self-contained Playwright multi-tab runner + Python `eth-account` EIP-1193/EIP-6963 wallet signer + standalone MCP server for Linux/headless servers without Chrome UI. |
| [`examples/scripts/`](./examples/scripts/) | Standalone Python utilities for pulling Vest Markets metadata (`pull_vest_markets.py` + `vest_markets_all.csv`), comparing/downloading Yahoo Finance OHLCV bars (`fetch_yf_data.py`), running Vest-fee-aware backtests (`backtester.py`, `pair_backtester.py`, `basket_backtester.py`), Monte Carlo eval simulations (`monte_carlo_eval.py`), and trade journaling (`trade_journal.py`). |
