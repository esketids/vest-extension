# Vest Headless Implementation (`vest-headless`)

Standalone Playwright multi-tab runner, Web3 wallet signer, and MCP server for Vest Markets (`next.vestmarkets.com`).

This folder is completely self-contained and does **not** depend on the Chrome extension (`../../`) or `examples/vest-mcp-bridge`.

---

## 1. Architecture

```text
Antigravity / CLI / systemd
   └── run.sh -> cli.py
          ├── mcp_server.py (optional standalone MCP stdio server, 16 tools)
          └── browser_runner.py (Playwright Persistent Chromium Context)
                 ├── wallet_signer.py (Python eth-account <-> EIP-1193 / EIP-6963 bridge)
                 ├── Tab 1: /trade/BTC-PERP        ──┐
                 ├── Tab 2: /trade/NVDA-USD-PERP   ──┼─► state.py (WS + REST capture & compiler)
                 └── Tab N: /trade/<SYMBOL>        ──┘
```

### File Breakdown
| File | Purpose |
|---|---|
| `config.py` | `HeadlessConfig` dataclass, `.env` loader, Linux system Chromium auto-detection (`detect_system_chromium`), and symbol normalization. |
| `state.py` | In-memory `VestState` store & compiler: redacts sensitive keys, skips `/auth/`, filters WS heartbeats, keys REST responses by canonical `path?sorted_query`, separates per-account WS state, and compiles `markets`, `portfolio`, `notifications`, and unified `website_state`. |
| `wallet_signer.py` | Python `eth-account` signer (`WalletSigner`) + Playwright EIP-1193 / EIP-6963 browser provider (`attach_wallet_provider`). |
| `browser_runner.py` | `HeadlessVestRunner` managing persistent Chromium (`./profile/`), multi-tab WS/REST hooks, passive DOM snapshots, account-locked Limit order/cancel actions, and session export/import. |
| `mcp_server.py` | Standalone `vest-headless` MCP server exposing 16 tools over stdio. |
| `cli.py` | CLI entrypoint (`login`, `wallet-login`, `export-session`, `import-session`, `run`, `serve-mcp`). |
| `setup-cachyos.sh` | One-step CachyOS / Arch Linux setup script using `pacman` + `uv`. |
| `run.sh` | Wrapper script that loads `.env` and runs `cli.py` via `uv`. |
| `.env.example` | Tracked environment variable template (copy to gitignored `.env`). |
| `tests/test_state.py` | Automated unit test suite (runs without launching a live browser). |

---

## 2. How Multi-Tab Data Collection Works

1. **Direct Playwright Network Interception:** Every open tab attaches `page.on("websocket")` and `page.on("response")` listeners for `*.vestmarkets.com`.
2. **Parallel Symbol Streams:** Opening multiple tabs (e.g. `BTC-PERP` and `NVDA-USD-PERP`) lets Vest subscribe to each market's `@kline_*`, `@depth*`, `@trades_batch`, and `@ticker` feeds concurrently in a single shared persistent browser context.
3. **Zero Overwrites:**
   - REST responses are keyed by canonical `path?sorted_query` (`rest_by_url`) so `/v3/trades?symbol=BTC-PERP` and `/v3/trades?symbol=NVDA-USD-PERP` never overwrite each other.
   - Private `account_state` and `capital_account` WebSocket frames are indexed by `account_id` so multiple accounts are preserved independently.
4. **Noise & Secret Filtering:**
   - Heartbeat/ack frames (`{"data":"pong"}` and `{"result":null,"id":...}`) are counted in `heartbeats_skipped` instead of polluting `unknown`.
   - `/auth/` REST URLs and `AUTH` WebSocket sends are never recorded; any JSON key matching `token|secret|signature|authorization|password|private.?key|api.?key` is replaced with `"[redacted]"`.

---

## 3. Authentication & Wallet Login

### Configure `.env`
Copy `.env.example` to `.env` (`.env` is gitignored) and fill in your wallet credentials:

```dotenv
VEST_WALLET_ADDRESS=0xYourWalletAddress
VEST_WALLET_PRIVATE_KEY=0xYourPrivateKey
VEST_CHAIN_ID=0xa4b1
```

### How Headless Wallet Signing Works
- `wallet_signer.py` injects an EIP-1193 (`window.ethereum`) and EIP-6963 (`eip6963:announceProvider`, `"Vest Headless Wallet"`) provider into the Playwright context via `add_init_script`.
- **The private key never enters browser JavaScript.** Only the public address and chain ID are injected; signing calls (`personal_sign`, `eth_sign`, `eth_signTypedData_v4`, `eth_signTransaction`) are forwarded to Python via Playwright's `expose_function` and signed locally with `eth-account`.
- Supported RPC methods: `eth_requestAccounts`, `eth_accounts`, `eth_chainId`, `net_version`, `wallet_switchEthereumChain`, `wallet_addEthereumChain`, `wallet_requestPermissions`, `wallet_getPermissions`, `personal_sign`, `eth_sign`, `eth_signTypedData_v4`, `eth_signTransaction`.

### Three Ways to Authenticate
1. **Headless Wallet Login (recommended on servers when wallet sign-in is supported):**
   ```bash
   ./run.sh wallet-login
   ```
   *(Pass `--headed` to watch the login flow on a desktop.)*
2. **Interactive Headed Login (desktop or X11/Wayland-forwarded SSH):**
   ```bash
   ./run.sh login
   ```
3. **Portable Session Transfer (macOS / desktop → headless CachyOS server):**
   Because Chromium encrypts `./profile/` cookies with the host OS keychain, use Playwright's portable `storage_state` JSON when moving a session between machines:
   ```bash
   # On desktop (after logging in):
   ./run.sh export-session --output session.json
   scp session.json user@cachyos-server:/path/to/VEST/headless-implementation/
   rm session.json

   # On CachyOS server:
   ./run.sh import-session --input session.json
   rm session.json
   ```

*(Caveat: if Vest gates initial login behind an anti-bot CAPTCHA or email/Privy OTP, complete login once on desktop and transfer the session via `export-session` / `import-session`.)*

---

## 4. CachyOS (Arch Linux) Server Setup

On CachyOS / Arch Linux, `playwright install-deps` does not support `pacman`. `setup-cachyos.sh` handles everything natively:

```bash
cd headless-implementation
./setup-cachyos.sh
```

What `setup-cachyos.sh` does:
- Installs `python`, `uv`, system `chromium`, and required Arch Chromium shared libraries (`nss`, `nspr`, `at-spi2-core`, `libdrm`, `mesa`, `libxkbcommon`, `libxcomposite`, `libxdamage`, `libxfixes`, `libxrandr`, `pango`, `cairo`, `alsa-lib`) via `pacman`.
- Runs `uv sync` and executes `tests/test_state.py` to verify the install.
- Pass `--bundled` if you prefer Playwright's downloaded Chromium instead of `/usr/bin/chromium`.

On Linux, `browser_runner.py` automatically detects `/usr/bin/chromium` and adds `--disable-dev-shm-usage` (and `--disable-gpu` in headless mode). Pass `--no-sandbox` (or `VEST_NO_SANDBOX=true`) only if running inside a restricted container without user namespaces.

### Running as a `systemd --user` Service

Save to `~/.config/systemd/user/vest-headless.service`:

```ini
[Unit]
Description=Vest Headless Multi-Tab Collector
After=network-online.target

[Service]
WorkingDirectory=/path/to/VEST/headless-implementation
ExecStart=/path/to/VEST/headless-implementation/run.sh run --symbols BTC-PERP NVDA-USD-PERP --dump-path dumps/state.json
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

Enable and monitor:
```bash
systemctl --user daemon-reload
systemctl --user enable --now vest-headless
journalctl --user -u vest-headless -f
```

---

## 5. CLI Reference

All commands can be invoked via `./run.sh <command>` (which auto-loads `.env`):

| Command | Description |
|---|---|
| `./run.sh login` | Open a visible Chromium window to log in manually and save `./profile/`. |
| `./run.sh wallet-login [--headed] [--timeout 45]` | Log in headlessly using `VEST_WALLET_PRIVATE_KEY` from `.env`. |
| `./run.sh export-session --output session.json` | Export cookies & localStorage from `./profile/` to `0600` JSON. |
| `./run.sh import-session --input session.json` | Import a `session.json` file into this host's `./profile/`. |
| `./run.sh run --symbols BTC-PERP NVDA-USD-PERP [--dump-path dumps/state.json] [--dump-interval 10]` | Run headless multi-tab collector until `Ctrl+C`. |
| `./run.sh serve-mcp [--symbols BTC-PERP NVDA-USD-PERP] [--lazy]` | Start the standalone `vest-headless` MCP server over stdio. |

Common flags supported across commands: `--profile-dir <path>`, `--executable-path <path>`, `--no-sandbox`.

---

## 6. Standalone MCP Server (16 Tools)

### Tabs & Lifecycle
- `headless_status()` — Running state, profile path, open tabs, account lock, and stream counts.
- `open_symbol_tab(symbol)` — Open a new headless tab for a symbol (e.g. `"GOOGL-USD-PERP"`).
- `close_symbol_tab(symbol)` — Close a symbol tab.
- `list_tabs()` — List all open headless tabs.

### Compiled Website State & Feeds
- `get_website_state(sections?, symbols?, account_id?, include_dom=False, symbol?)` — Unified compilation across `markets`, `accounts`, `positions`, `open_orders`, `order_books`, `recent_trades`, `klines`, `history`, `performance`, `notifications`, `user_state`, `payments`, `stream_health`, and optional `dom`.
- `get_markets_overview(symbols?)` — Merges `/v3/exchangeInfo`, `/v3/ticker/24hr`, `/v3/oi`, `/v4/market-hours`, WS `vest_events`, and live `@ticker`/`@depth` top-of-book.
- `get_portfolio_overview(account_id?)` — Merges `/v3/accounts`, `/v3/capital/accounts/active`, `/v3/user-state`, per-account WS `account_state`/`capital_account`, open positions, open orders, performance series, and payouts.
- `get_notifications(limit=20)` — Inbox counts, inbox items, and live WS notifications.
- `get_stream_stats(channel_contains="")` — Tabs, sockets, channels, heartbeats skipped, and REST paths/URLs.
- `get_dom_snapshot(symbol?)` — Live DOM snapshot from a headless tab.
- `get_live_prices(symbols?)` — Latest `@ticker` WS frames.
- `get_order_book(symbol, recent=0)` — Latest `@depth*` frame (plus optional recent frames).
- `get_live_klines(symbol, limit=20)` — Recent `@kline_*` frames.
- `get_api_response(path_contains)` — Captured REST responses matching a path/query substring.

### Execution (Account-Locked)
- `place_limit_order(symbol, side, size, price, reduce_only=False, dry_run=True)` — Account-locked to `VEST_AUTHORIZED_ACCOUNT_NAME`, capped at `VEST_MAX_ORDER_USD` (`$250`), `dry_run=True` by default.
- `cancel_order(symbol=None, order_id_prefix=None, dry_run=True)` — Account-locked to `VEST_AUTHORIZED_ACCOUNT_NAME`, filters multi-account tables by authorized account name, `dry_run=True` by default.

---

## 7. Environment Variables

| Variable | Default | Description |
|---|---|---|
| `VEST_BASE_URL` | `https://next.vestmarkets.com` | Vest Markets base URL. |
| `VEST_SYMBOLS` | `BTC-PERP,NVDA-USD-PERP` | Comma-separated symbols to open on startup. |
| `VEST_HEADLESS` | `true` | Run Chromium headless (`false` for visible window). |
| `VEST_HEADLESS_PROFILE_DIR` | `./profile` | Persistent Chromium user data directory (gitignored). |
| `VEST_CHROMIUM_EXECUTABLE` | *(auto)* | Explicit Chromium/Chrome binary path. |
| `VEST_USE_SYSTEM_CHROMIUM` | `true` | Auto-detect `/usr/bin/chromium` on Linux. |
| `VEST_NO_SANDBOX` | `false` | Add `--no-sandbox` for restricted containers. |
| `VEST_CHROMIUM_ARGS` | *(empty)* | Comma-separated extra Chromium CLI flags. |
| `VEST_WALLET_ADDRESS` | *(empty)* | Public EVM wallet address (verified against private key). |
| `VEST_WALLET_PRIVATE_KEY` | *(empty)* | Private key used by `wallet_signer.py` (stays in Python). |
| `VEST_CHAIN_ID` | `0xa4b1` | Default EVM chain ID (`0xa4b1` = Arbitrum One). |
| `VEST_AUTHORIZED_ACCOUNT_ID` | `00000000-0000-0000-0000-000000000000` | Hard-locked Vest account UUID for order actions. |
| `VEST_AUTHORIZED_ACCOUNT_NAME` | `YOUR_ACCOUNT_NAME` | Hard-locked Vest account display name. |
| `VEST_MAX_ORDER_USD` | `250` | Max non-`reduce_only` order notional in USD. |

---

## 8. Testing

```bash
cd headless-implementation
uv run python tests/test_state.py
```
