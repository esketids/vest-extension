"""Unit tests for the standalone headless Vest implementation."""

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from browser_runner import build_chromium_launch_args, validate_order_request, verify_account_lock
from config import HeadlessConfig
from execution import ExecutionEngine
from historical import HistoricalStore, VestHistoricalCollector
from risk import RiskLimits, compute_account_risk, evaluate_pre_trade_risk
from state import VestState
from wallet_signer import WalletSigner


def test_redaction_and_auth_filtering() -> None:
    st = VestState()
    st.record_rest_response(
        "https://next.vestmarkets.com/v3/auth/login",
        "POST",
        200,
        {"token": "secret-jwt"},
    )
    assert len(st.rest_by_url) == 0

    st.record_ws_sent("private", json.dumps({"method": "AUTH", "params": {"signature": "0xabc"}}))
    st.record_ws_sent("public", json.dumps({"method": "SUBSCRIBE", "params": ["BTC-PERP@kline_15m"]}))
    assert len(st.subscriptions) == 1
    assert st.subscriptions[0]["method"] == "SUBSCRIBE"

    st.record_rest_response(
        "https://next.vestmarkets.com/v3/accounts",
        "GET",
        200,
        {"accounts": [{"account_id": "a1"}], "apiKey": "leaked-key"},
        tab_key="BTC-PERP",
    )
    assert st.rest_latest["/v3/accounts"]["body"]["apiKey"] == "[redacted]"
    print("PASS: redaction and auth filtering")


def test_heartbeats_filtered_and_multi_symbol_compilation() -> None:
    st = VestState()
    st.record_ws_frame("public", json.dumps({"data": "pong"}), tab_key="BTC-PERP")
    st.record_ws_frame("public", json.dumps({"result": None, "id": 42}), tab_key="BTC-PERP")
    assert st.heartbeats == 2
    assert "unknown" not in st.latest

    st.record_ws_frame(
        "public",
        json.dumps({"channel": "BTC-PERP@kline_15m", "data": {"c": "47500"}}),
        tab_key="BTC-PERP",
    )
    st.record_ws_frame(
        "public",
        json.dumps({"channel": "NVDA-USD-PERP@kline_15m", "data": {"c": "130.80"}}),
        tab_key="NVDA-USD-PERP",
    )
    st.record_ws_frame(
        "public",
        json.dumps({"channel": "BTC-PERP@ticker", "data": {"markPrice": "47500"}}),
        tab_key="BTC-PERP",
    )
    st.record_ws_frame(
        "public",
        json.dumps({"channel": "NVDA-USD-PERP@depth_0.01", "data": {"bids": [["130.79", "10"]], "asks": [["130.81", "10"]], "mid": "130.80"}}),
        tab_key="NVDA-USD-PERP",
    )
    st.record_rest_response(
        "https://next.vestmarkets.com/v3/exchangeInfo",
        "GET",
        200,
        {"symbols": [{"assetId": 0, "symbol": "BTC-PERP"}, {"assetId": 105, "symbol": "NVDA-USD-PERP"}]},
    )
    st.record_rest_response(
        "https://next.vestmarkets.com/v3/trades?symbol=BTC-PERP",
        "GET",
        200,
        [{"id": "1", "symbol": "BTC-PERP"}],
    )
    st.record_rest_response(
        "https://next.vestmarkets.com/v3/trades?symbol=NVDA-USD-PERP",
        "GET",
        200,
        [{"id": "2", "symbol": "NVDA-USD-PERP"}],
    )

    mkts = st.compile_markets(["BTC-PERP", "NVDA"])
    assert mkts["count"] == 2
    assert "live_ticker" in mkts["markets"]["BTC-PERP"]
    assert "live_depth_summary" in mkts["markets"]["NVDA-USD-PERP"]

    site = st.compile_website_state(sections=["klines", "recent_trades", "markets"])
    assert "BTC-PERP@kline_15m" in site["klines"]["ws"]
    assert "NVDA-USD-PERP@kline_15m" in site["klines"]["ws"]
    assert "/v3/trades?symbol=BTC-PERP" in site["recent_trades"]["rest"]
    assert "/v3/trades?symbol=NVDA-USD-PERP" in site["recent_trades"]["rest"]
    print("PASS: heartbeats filtered & multi-symbol compilation")


DEMO_AUTH_ID = "11111111-1111-4111-8111-111111111111"
DEMO_OTHER_ID = "33333333-3333-4333-8333-333333333333"


def test_multi_account_portfolio_merge() -> None:
    st = VestState()
    st.record_ws_frame(
        "private",
        json.dumps({"channel": "account_state", "data": {"account_id": DEMO_AUTH_ID, "final_balance": {"amount": "9598.96"}}}),
    )
    st.record_ws_frame(
        "private",
        json.dumps({"channel": "account_state", "data": {"account_id": DEMO_OTHER_ID, "final_balance": {"amount": "4657.79"}}}),
    )
    st.record_rest_response(
        f"https://next.vestmarkets.com/v3/user-state/accounts/{DEMO_AUTH_ID}",
        "GET",
        200,
        {"accountId": DEMO_AUTH_ID, "name": "DEMO_AUTH_ACCT"},
    )
    st.record_rest_response(
        "https://next.vestmarkets.com/v3/positions/opened-orders",
        "GET",
        200,
        {"orders": None},
    )
    port = st.compile_portfolio()
    assert port["account_count"] == 2
    assert port["accounts"][DEMO_AUTH_ID]["name"] == "DEMO_AUTH_ACCT"
    assert "live_ws_state" in port["accounts"][DEMO_OTHER_ID]
    print("PASS: multi-account portfolio merge")


def test_order_and_account_lock_validators() -> None:
    cfg = HeadlessConfig()
    assert validate_order_request("hold", 1, 100, False, cfg.max_order_notional_usd) is not None
    assert validate_order_request("buy", -1, 100, False, cfg.max_order_notional_usd) is not None
    assert validate_order_request("buy", 3, 100, False, cfg.max_order_notional_usd) is not None
    assert validate_order_request("sell", 3, 100, True, cfg.max_order_notional_usd) is None
    assert validate_order_request("buy", 2, 100, False, cfg.max_order_notional_usd) is None

    bad_acct = {"displayedName": "OTHER_ACCT", "storedAccountId": DEMO_OTHER_ID, "isAuthorized": False}
    good_acct = {"displayedName": cfg.authorized_account_name, "storedAccountId": cfg.authorized_account_id, "isAuthorized": True}
    assert verify_account_lock(bad_acct, cfg.authorized_account_id, cfg.authorized_account_name) is not None
    assert verify_account_lock(good_acct, cfg.authorized_account_id, cfg.authorized_account_name) is None
    print("PASS: order and account lock validators")


def test_cachyos_linux_launch_config() -> None:
    linux_headless = build_chromium_launch_args("linux", headless=True)
    assert "--disable-dev-shm-usage" in linux_headless
    assert "--disable-gpu" in linux_headless
    assert "--no-sandbox" not in linux_headless

    linux_headed = build_chromium_launch_args("linux", headless=False, no_sandbox=True, extra_args=["--lang=en-US"])
    assert "--disable-dev-shm-usage" in linux_headed
    assert "--disable-gpu" not in linux_headed
    assert "--no-sandbox" in linux_headed
    assert "--disable-setuid-sandbox" in linux_headed
    assert "--lang=en-US" in linux_headed

    mac_args = build_chromium_launch_args("darwin", headless=True)
    assert mac_args == []

    prev = {k: os.environ.get(k) for k in ("VEST_CHROMIUM_EXECUTABLE", "VEST_NO_SANDBOX", "VEST_CHROMIUM_ARGS")}
    try:
        os.environ["VEST_CHROMIUM_EXECUTABLE"] = "/usr/bin/chromium"
        os.environ["VEST_NO_SANDBOX"] = "true"
        os.environ["VEST_CHROMIUM_ARGS"] = "--mute-audio,--disable-extensions"
        cfg = HeadlessConfig.from_env()
        assert cfg.resolve_chromium_executable("linux") == "/usr/bin/chromium"
        assert cfg.no_sandbox is True
        assert cfg.extra_args == ["--mute-audio", "--disable-extensions"]
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("PASS: CachyOS Linux launch config & env overrides")


def test_wallet_signer_and_dotenv(tmp_env: Path | None = None) -> None:
    from eth_account import Account
    from eth_account.messages import encode_defunct
    import tempfile

    acct = Account.create()
    key = acct.key.hex()
    signer = WalletSigner(key, address=acct.address, chain_id="0xa4b1")
    assert signer.handle_rpc("eth_requestAccounts") == [acct.address]
    assert signer.handle_rpc("eth_chainId") == "0xa4b1"
    assert signer.handle_rpc("net_version") == "42161"

    msg = "Sign in to Vest Markets"
    sig = signer.handle_rpc("personal_sign", [msg, acct.address])
    recovered = Account.recover_message(encode_defunct(text=msg), signature=sig)
    assert recovered.lower() == acct.address.lower()

    typed = {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}],
            "Proof": [{"name": "nonce", "type": "string"}],
        },
        "primaryType": "Proof",
        "domain": {"name": "Vest"},
        "message": {"nonce": "123"},
    }
    tsig = signer.handle_rpc("eth_signTypedData_v4", [acct.address, json.dumps(typed)])
    assert tsig.startswith("0x") and len(tsig) == 132

    raw_tx = signer.handle_rpc("eth_signTransaction", [{"to": acct.address, "value": 0, "gas": 21000, "gasPrice": 1, "nonce": 0, "chainId": 42161}])
    assert raw_tx.startswith("0x")

    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as tf:
        tf.write(f"VEST_WALLET_ADDRESS={acct.address}\nVEST_WALLET_PRIVATE_KEY={key}\n")
        env_file = Path(tf.name)
    prev_addr = os.environ.pop("VEST_WALLET_ADDRESS", None)
    prev_key = os.environ.pop("VEST_WALLET_PRIVATE_KEY", None)
    try:
        cfg = HeadlessConfig.from_env(env_path=env_file)
        assert cfg.wallet_address == acct.address
        assert cfg.wallet_private_key == key
        assert cfg.has_wallet_credentials()
    finally:
        env_file.unlink(missing_ok=True)
        os.environ.pop("VEST_WALLET_ADDRESS", None)
        os.environ.pop("VEST_WALLET_PRIVATE_KEY", None)
        if prev_addr is not None:
            os.environ["VEST_WALLET_ADDRESS"] = prev_addr
        if prev_key is not None:
            os.environ["VEST_WALLET_PRIVATE_KEY"] = prev_key
    print("PASS: wallet signer (personal_sign, EIP-712, raw tx) & .env loading")


def test_historical_sqlite_collector() -> None:
    import tempfile

    def fake_fetch(url: str):
        if "/v2/exchangeInfo" in url:
            return {"symbols": [{"symbol": "BTC-PERP", "displaySymbol": "BTC-PERP", "base": "BTC", "quote": "USDC", "asset": "crypto", "sizeDecimals": 4, "priceDecimals": 1}]}
        if "/v2/oi" in url:
            return {"ois": [{"symbol": "BTC-PERP", "longOi": "150", "shortOi": "140"}]}
        if "/v2/ticker/24hr" in url:
            return {"tickers": [{"symbol": "BTC-PERP", "openPrice": "47000", "highPrice": "48000", "lowPrice": "46500", "quoteVolume": "1000000"}]}
        if "/v2/klines/history" in url:
            return {"data": [[1796751000000, 47000, 47200, 46900, 47100, 12.5, 1796751899999, 0, 0]]}
        if "/v2/klines" in url:
            return {"data": [[1796751900000, 47100, 47300, 47050, 47250, 15.0, 1796752799999, 0, 0]]}
        if "/v2/trades" in url:
            return [{"id": "0xabc", "price": "47250", "qty": "-0.05", "quoteQty": "-2362.5", "time": 1796752000000}]
        raise AssertionError(f"Unexpected URL: {url}")

    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "test.sqlite"
        collector = VestHistoricalCollector(db_path=db, fetcher=fake_fetch)
        res = collector.collect(symbols=["BTC-PERP"], intervals=["15m"], pages=2, limit=2, delay_s=0)
        assert res["klines_inserted"] == 2 and res["trades_inserted"] == 1 and res["markets_updated"] == 1 and res["snapshots_inserted"] == 1 and not res["errors"], res

        store = HistoricalStore(db)
        klines = store.query_klines("BTC-PERP", "15m", limit=10)
        assert len(klines) == 2 and klines[0]["open_time_ms"] < klines[1]["open_time_ms"], klines
        st = store.stats()
        assert st["trades_count"] == 1 and st["markets_count"] == 1 and st["market_snapshots_count"] == 1, st
    print("PASS: on-demand SQLite historical collector (pagination, trades, metadata, stats)")


def test_risk_and_twap_execution() -> None:
    import asyncio

    bundle = {
        "account_id": DEMO_AUTH_ID,
        "name": "DEMO_AUTH_ACCT",
        "account_balance": {"amount": "9598.965673"},
        "capital_plan": {"initial_capital": "10000.00", "max_drawdown_limit": "9400.00"},
        "open_positions": [
            {
                "symbol": "BTC-PERP",
                "side": "short",
                "quantity": "0.212",
                "openPrice": "47153.5",
                "collateral": "400.034672",
            }
        ],
    }
    live_prices = {"BTC-PERP": {"data": {"data": {"markPrice": "47528.90", "oneHrFundingRate": "-0.0000138794335797118"}}}}
    live_books = {"BTC-PERP": {"data": {"data": {"mid": "47528.90"}}}}
    risk = compute_account_risk(bundle, live_prices, live_books)
    assert risk["unrealized_pnl_usd"] == -79.58, risk
    assert risk["account_value_usd"] == 9919.42, risk
    assert risk["max_drawdown_left_usd"] == 519.42, risk
    assert risk["account_health_pct"] == 86.6, risk

    limits = RiskLimits(max_order_notional_usd=250.0, min_drawdown_buffer_usd=600.0, kill_switch_active=False)
    blocked = evaluate_pre_trade_risk(limits, risk, "BTC-PERP", "buy", 0.001, 47500.0, reduce_only=False)
    assert not blocked["allowed"] and any("Drawdown buffer" in r for r in blocked["reasons"]), blocked
    allowed_ro = evaluate_pre_trade_risk(limits, risk, "BTC-PERP", "buy", 0.001, 47500.0, reduce_only=True)
    assert allowed_ro["allowed"], allowed_ro

    async def _run_exec() -> None:
        eng = ExecutionEngine(RiskLimits(max_order_notional_usd=250.0, min_drawdown_buffer_usd=100.0, max_symbol_exposure_usd=50000.0))
        placed: list[dict] = []

        async def fake_place(**kw):
            placed.append(kw)
            return {"status": "dry_run_filled_form_only", **kw}

        # Idempotent client_order_id
        r1 = await eng.submit_order(symbol="GOOGL-USD-PERP", side="buy", size=0.5, price=300.0, place_fn=fake_place, client_order_id="cid-1")
        r2 = await eng.submit_order(symbol="GOOGL-USD-PERP", side="buy", size=0.5, price=300.0, place_fn=fake_place, client_order_id="cid-1")
        assert not r1.get("error") and r2.get("deduplicated") is True and len(placed) == 1

        # TWAP Limit (2 slices, 0s interval)
        twap = eng.start_twap(
            symbol="GOOGL-USD-PERP",
            side="buy",
            total_size=1.0,
            slices=2,
            interval_seconds=0.0,
            mode="twap_limit",
            price_fn=lambda _s: 300.0,
            place_fn=fake_place,
            risk_fn=lambda: risk,
            limit_price=299.0,
            dry_run=True,
        )
        await asyncio.sleep(0.05)
        st = eng.get_twap_status(twap["twap_id"])
        assert st["status"] == "completed" and st["slices_executed"] == 2 and placed[-1]["price"] == 299.0, st

        # TWAP Market with kill switch armed
        eng.update_limits(kill_switch_active=True)
        twap_m = eng.start_twap(
            symbol="GOOGL-USD-PERP",
            side="sell",
            total_size=0.5,
            slices=2,
            interval_seconds=0.0,
            mode="twap_market",
            price_fn=lambda _s: 300.0,
            place_fn=fake_place,
            risk_fn=lambda: risk,
            dry_run=True,
        )
        await asyncio.sleep(0.05)
        stm = eng.get_twap_status(twap_m["twap_id"])
        assert stm["status"] == "stopped_risk", stm

    asyncio.run(_run_exec())
    print("PASS: risk calculations, pre-trade guards, idempotency, and TWAP Limit/Market")


if __name__ == "__main__":
    test_redaction_and_auth_filtering()
    test_heartbeats_filtered_and_multi_symbol_compilation()
    test_multi_account_portfolio_merge()
    test_order_and_account_lock_validators()
    test_cachyos_linux_launch_config()
    test_wallet_signer_and_dotenv()
    test_historical_sqlite_collector()
    test_risk_and_twap_execution()
