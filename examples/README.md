# Examples (`examples/`)

Companion reference implementations and utility scripts showing how to consume data from **VEST Extension** (`../`).

## Contents

1. **[`vest-mcp-bridge/`](./vest-mcp-bridge/)** — Reference MCP server (`ws://127.0.0.1:8765` ↔ MCP stdio) demonstrating how AI agents connect to the Chrome extension, compile live market/portfolio/notification state, backfill Vest REST klines/trades into SQLite, enforce pre-trade risk guards, and run TWAP Limit/Market orders.
2. **[`headless-implementation/`](./headless-implementation/)** — Standalone Playwright multi-tab runner, local Python `eth-account` EIP-1193/EIP-6963 wallet signer, CachyOS/Arch Linux setup script, and standalone MCP server for running headlessly without the Chrome extension.
3. **[`scripts/`](./scripts/)** — Standalone Python scripts (stdlib-only) for pulling/refreshing the Vest market catalog from an extension `Mode: Feed` export or REST (`pull_vest_markets.py`), querying Yahoo Finance live comparisons and intraday/daily OHLCV bars (`fetch_yf_data.py`), running single-symbol/pair/basket backtests (`backtester.py`, `pair_backtester.py`, `basket_backtester.py`), running Monte Carlo simulations (`monte_carlo_eval.py`), and tracking a local trade journal (`trade_journal.py`).
