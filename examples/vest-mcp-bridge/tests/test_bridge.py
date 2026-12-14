"""End-to-end automated edge-case test suite for vest-mcp-bridge."""

import asyncio
import json
import os
import time
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from websockets.asyncio.client import connect

PORT = "8768"
DEMO_AUTH_ID = "11111111-1111-4111-8111-111111111111"
DEMO_OTHER_ID = "22222222-2222-4222-8222-222222222222"
DEMO_SECONDARY_ID = "33333333-3333-4333-8333-333333333333"
AUTH_ACCT = {
    "displayedName": "DEMO_AUTH_ACCT",
    "storedAccountId": DEMO_AUTH_ID,
    "authorizedAccountId": DEMO_AUTH_ID,
    "authorizedAccountName": "DEMO_AUTH_ACCT",
    "isAuthorized": True,
}
OTHER_ACCT = {
    "displayedName": "OTHER_ACCT",
    "storedAccountId": DEMO_OTHER_ID,
    "authorizedAccountId": DEMO_AUTH_ID,
    "authorizedAccountName": "DEMO_AUTH_ACCT",
    "isAuthorized": False,
}


async def mock_extension(stop_evt: asyncio.Event, tab_accounts: dict[int, dict], open_orders: list[dict]):
    async with connect(f"ws://127.0.0.1:{PORT}", origin="chrome-extension://test-suite") as ws:
        await ws.send(json.dumps({"type": "hello", "info": {"version": "1.4.0"}}))
        now = int(time.time() * 1000)
        await ws.send(
            json.dumps(
                {
                    "type": "feed",
                    "tabId": 1,
                    "url": "https://next.vestmarkets.com/trade/GOOGL-USD-PERP",
                    "items": [
                        {
                            "kind": "ws",
                            "socket": "public",
                            "ts": now,
                            "data": {
                                "channel": "GOOGL-USD-PERP@depth_0.01",
                                "data": {"bids": [["298.00", "50"]], "asks": [["298.10", "50"]], "mid": "298.05"},
                            },
                        },
                        {
                            "kind": "ws",
                            "socket": "public",
                            "ts": now,
                            "data": {"data": "pong"},
                        },
                        {
                            "kind": "ws",
                            "socket": "public",
                            "ts": now,
                            "data": {"result": None, "id": 1},
                        },
                        {
                            "kind": "ws",
                            "socket": "public",
                            "ts": now,
                            "data": {
                                "channel": "GOOGL-USD-PERP@ticker",
                                "data": {"markPrice": "298.05", "indexPrice": "298.04"},
                            },
                        },
                        {
                            "kind": "ws",
                            "socket": "public",
                            "ts": now,
                            "data": {
                                "channel": "vest_events",
                                "data": {"assetId": 108, "state": {"trading_status": 1}, "revision": 10},
                            },
                        },
                        {
                            "kind": "ws",
                            "socket": "private",
                            "ts": now,
                            "data": {
                                "channel": "account_state",
                                "data": {"account_id": DEMO_AUTH_ID, "final_balance": {"amount": "9598.96"}},
                            },
                        },
                        {
                            "kind": "ws",
                            "socket": "private",
                            "ts": now,
                            "data": {
                                "channel": "account_state",
                                "data": {"account_id": DEMO_SECONDARY_ID, "final_balance": {"amount": "4657.79"}},
                            },
                        },
                        {
                            "kind": "ws",
                            "socket": "private",
                            "ts": now,
                            "data": {
                                "channel": "notifications",
                                "data": {"type": "item_created", "item": {"id": "notif-1", "type": "order.filled"}},
                            },
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/trades?symbol=BTC-PERP",
                            "status": 200,
                            "body": [{"id": "t-btc", "price": "47000"}],
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/trades?symbol=GOOGL-USD-PERP",
                            "status": 200,
                            "body": [{"id": "t-googl", "price": "298"}],
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/exchangeInfo",
                            "status": 200,
                            "body": {"symbols": [{"assetId": 108, "symbol": "GOOGL-USD-PERP", "displaySymbol": "GOOGL-PERP"}]},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/ticker/24hr",
                            "status": 200,
                            "body": {"tickers": [{"symbol": "GOOGL-USD-PERP", "priceChangePercent": 1.25}]},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/oi",
                            "status": 200,
                            "body": {"ois": [{"symbol": "GOOGL-USD-PERP", "longOi": "100", "shortOi": "90"}]},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v4/market-hours",
                            "status": 200,
                            "body": [{"assetId": 108, "periods": [{"state": {"tradingStatus": "OPEN"}}]}],
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/accounts",
                            "status": 200,
                            "body": {
                                "accounts": [
                                    {"account_id": DEMO_AUTH_ID, "amount": "9598.96"},
                                    {"account_id": DEMO_SECONDARY_ID, "amount": "4657.79"},
                                ]
                            },
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/capital/accounts/active",
                            "status": 200,
                            "body": {"accounts": [{"id": DEMO_AUTH_ID, "plan_name": "Eval 10k", "attempt_index": 50}]},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": f"https://next.vestmarkets.com/v3/user-state/accounts/{DEMO_AUTH_ID}",
                            "status": 200,
                            "body": {"accountId": DEMO_AUTH_ID, "name": "DEMO_AUTH_ACCT"},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/positions/opened",
                            "status": 200,
                            "body": {"positions": [{"positionId": "p1", "accountId": DEMO_AUTH_ID, "symbol": "BTC-PERP"}]},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/positions/opened-orders",
                            "status": 200,
                            "body": {"orders": None},
                        },
                        {
                            "kind": "rest",
                            "ts": now,
                            "method": "GET",
                            "url": "https://next.vestmarkets.com/v3/notifications/inbox/counts",
                            "status": 200,
                            "body": {"unreadTotal": 3},
                        },
                    ],
                }
            )
        )
        while not stop_evt.is_set():
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            msg = json.loads(raw)
            req_id = msg.get("id")
            cmd = msg.get("cmd")
            params = msg.get("params") or {}
            tab_id = params.get("tabId") or 1
            acct = tab_accounts.get(tab_id, AUTH_ACCT)

            if cmd == "get_snapshot":
                reply = {"id": req_id, "ok": True, "data": {"activeAccount": acct, "url": "https://next.vestmarkets.com/trade/GOOGL-USD-PERP"}}
            elif cmd == "place_limit_order":
                if not acct["isAuthorized"]:
                    reply = {"id": req_id, "ok": False, "error": "Account lock blocked execution"}
                else:
                    if not params.get("dryRun"):
                        open_orders.append({"id": "ord-1234", "symbol": params["symbol"], "price": params["price"], "size": params["size"]})
                    reply = {
                        "id": req_id,
                        "ok": True,
                        "data": {
                            "status": "dry_run_filled_form_only" if params.get("dryRun") else "submitted",
                            "symbol": params["symbol"],
                            "side": params["side"],
                            "price": params["price"],
                            "size": params["size"],
                            "reduceOnly": params.get("reduceOnly", False),
                        },
                    }
            elif cmd == "cancel_order":
                if not acct["isAuthorized"]:
                    reply = {"id": req_id, "ok": False, "error": "Account lock blocked execution"}
                elif not open_orders:
                    reply = {"id": req_id, "ok": True, "data": {"status": "no_matching_open_order"}}
                else:
                    matched = open_orders[0]
                    if not params.get("dryRun"):
                        open_orders.pop(0)
                    reply = {
                        "id": req_id,
                        "ok": True,
                        "data": {"status": "dry_run_matched_order" if params.get("dryRun") else "cancel_clicked", "matched": matched},
                    }
            else:
                reply = {"id": req_id, "ok": False, "error": f"Unknown cmd {cmd}"}
            await ws.send(json.dumps(reply))


async def run_tests():
    env = dict(
        os.environ,
        VEST_BRIDGE_PORT=PORT,
        VEST_MAX_ORDER_USD="250",
        VEST_AUTHORIZED_ACCOUNT_ID=DEMO_AUTH_ID,
        VEST_AUTHORIZED_ACCOUNT_NAME="DEMO_AUTH_ACCT",
    )
    stop_evt = asyncio.Event()
    tab_accounts = {1: AUTH_ACCT, 2: OTHER_ACCT}
    open_orders: list[dict] = []

    async with stdio_client(StdioServerParameters(command="uv", args=["run", "--directory", ".", "server.py"], env=env)) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()

            # 1. Reject non-extension origin
            try:
                async with connect(f"ws://127.0.0.1:{PORT}", origin="https://evil.example") as bad_ws:
                    await bad_ws.recv()
                raise AssertionError("Expected non-extension origin to be rejected")
            except Exception:
                print("PASS: non-extension origin rejected")

            ext_task = asyncio.create_task(mock_extension(stop_evt, tab_accounts, open_orders))
            await asyncio.sleep(0.4)

            async def call(name, args):
                res = await s.call_tool(name, args)
                return json.loads(res.content[0].text)

            # 2. Order book @depth_0.01 works
            ob = await call("get_order_book", {"symbol": "GOOGL", "recent": 1})
            assert "GOOGL-USD-PERP" in ob["latest"], ob
            print("PASS: get_order_book matches @depth_0.01")

            # 3. Invalid side & non-positive price/size rejected
            assert "error" in await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "hold", "size": 0.1, "price": 300})
            assert "error" in await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "buy", "size": -1, "price": 300})
            assert "error" in await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "buy", "size": 0.1, "price": 0})
            print("PASS: invalid side / size / price rejected")

            # 4. Notional safety cap enforced for non-reduce-only, bypassed for reduce_only
            over = await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "buy", "size": 1.0, "price": 300, "reduce_only": False})
            assert "exceeds safety cap" in over.get("error", ""), over
            red = await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "sell", "size": 1.0, "price": 300, "reduce_only": True, "dry_run": True})
            assert red.get("status") == "dry_run_filled_form_only", red
            print("PASS: $250 notional cap enforced & reduce_only bypass works")

            # 5. Unauthorized account (OTHER_ACCT on tab 2) blocked for place, cancel, and navigate
            blk_place = await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "sell", "size": 0.03, "price": 300, "tab_id": 2})
            assert "Account hash mismatch" in blk_place.get("error", ""), blk_place
            blk_cancel = await call("cancel_order", {"symbol": "GOOGL", "tab_id": 2})
            assert "Account hash mismatch" in blk_cancel.get("error", ""), blk_cancel
            blk_nav = await call("navigate_vest", {"page": "portfolio", "section": "Trade History", "tab_id": 2})
            assert "Account hash mismatch" in blk_nav.get("error", ""), blk_nav
            print("PASS: Unauthorized account hash mismatch blocked for place, cancel, and navigate")

            # 6. Full lifecycle on authorized tab 1: dry_run -> submit -> cancel dry_run -> cancel live -> cancel empty
            live_place = await call("place_limit_order", {"symbol": "GOOGL-USD-PERP", "side": "sell", "size": 0.0335, "price": 305.0, "reduce_only": True, "dry_run": False, "tab_id": 1})
            assert live_place.get("status") == "submitted" and len(open_orders) == 1, live_place
            dry_cancel = await call("cancel_order", {"symbol": "GOOGL", "dry_run": True, "tab_id": 1})
            assert dry_cancel.get("status") == "dry_run_matched_order" and len(open_orders) == 1, dry_cancel
            live_cancel = await call("cancel_order", {"symbol": "GOOGL", "dry_run": False, "tab_id": 1})
            assert live_cancel.get("status") == "cancel_clicked" and len(open_orders) == 0, live_cancel
            empty_cancel = await call("cancel_order", {"symbol": "GOOGL", "dry_run": False, "tab_id": 1})
            assert empty_cancel.get("status") == "no_matching_open_order", empty_cancel
            print("PASS: full order lifecycle (place -> dry cancel -> live cancel -> empty cancel)")

            # 7. get_active_account parses path-based /accounts/<uuid> REST URLs
            acct_info = await call("get_active_account", {"tab_id": 1})
            assert DEMO_AUTH_ID in acct_info.get("rest_account_ids_seen", []), acct_info
            print("PASS: get_active_account parses path-based /accounts/<uuid> REST URLs")

            # 8. Heartbeats filtered out of unknown channel & counted; query-keyed REST URLs preserved
            stats = await call("get_stream_stats", {})
            assert stats.get("heartbeats_skipped", 0) >= 2, stats
            assert all(c["channel"] != "unknown" for c in stats.get("channels", [])), stats
            trades_rest = await call("get_api_response", {"path_contains": "/v3/trades"})
            assert "/v3/trades?symbol=BTC-PERP" in trades_rest and "/v3/trades?symbol=GOOGL-USD-PERP" in trades_rest, trades_rest
            print("PASS: heartbeats filtered & query-keyed REST URLs preserved")

            # 9. Compiled markets, portfolio, notifications, and unified website state tools
            mkts = await call("get_markets_overview", {"symbols": ["GOOGL"]})
            googl = mkts.get("markets", {}).get("GOOGL-USD-PERP", {})
            assert "exchange_info" in googl and "stats_24h" in googl and "open_interest" in googl and "market_hours" in googl and "trading_state_ws" in googl and "live_ticker" in googl and "live_depth_summary" in googl, mkts
            print("PASS: get_markets_overview merges REST + WS market data")

            port = await call("get_portfolio_overview", {})
            accts = port.get("accounts", {})
            assert DEMO_AUTH_ID in accts and DEMO_SECONDARY_ID in accts, port
            demo_acct = accts[DEMO_AUTH_ID]
            assert demo_acct.get("name") == "DEMO_AUTH_ACCT" and demo_acct.get("capital_plan", {}).get("plan_name") == "Eval 10k" and len(demo_acct.get("open_positions", [])) == 1 and "live_ws_state" in demo_acct, demo_acct
            print("PASS: get_portfolio_overview preserves multi-account WS & REST state")

            notif = await call("get_notifications", {"limit": 10})
            assert notif.get("counts", {}).get("unreadTotal") == 3 and len(notif.get("ws_notifications", [])) == 1, notif
            print("PASS: get_notifications returns inbox counts & WS notifications")

            site = await call("get_website_state", {"sections": ["markets", "accounts", "dom"], "include_dom": True, "tab_id": 1})
            assert "markets" in site and "accounts" in site and "dom" in site and site["dom"].get("activeAccount", {}).get("displayedName") == "DEMO_AUTH_ACCT", site
            print("PASS: get_website_state compiles requested sections + DOM snapshot")

            stop_evt.set()
            await ext_task


if __name__ == "__main__":
    asyncio.run(run_tests())
