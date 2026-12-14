#!/usr/bin/env python3
"""Pull Vest Markets symbol specs, live prices, 24h stats, and OI into vest_markets_all.csv.

Supports two data sources:
  1. --from-feed <vest-feed.json>: Parse a Feed JSON export downloaded from the
     Vest Portfolio JSON Reader Chrome extension (Mode: Feed -> Download).
  2. --api-base <URL>: Query Vest's REST API directly when reachable.
"""

import argparse
import csv
import json
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

SCRIPTS_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_CSV = SCRIPTS_DIR / "vest_markets_all.csv"
DEFAULT_API_BASE = "https://next.vestmarkets.com"

COLUMNS = [
    "symbol",
    "display_symbol",
    "display_name",
    "asset_class",
    "sector_theme",
    "base",
    "quote",
    "is_favorite",
    "trading_status",
    "capital_trading_status",
    "mark_price",
    "index_price",
    "change_24h_pct",
    "volume_24h_usd",
    "volume_24h_base",
    "long_oi",
    "short_oi",
    "funding_rate_1h",
    "taker_fee",
    "maker_fee",
    "init_margin_ratio",
    "capital_init_margin_ratio",
    "maint_margin_ratio",
    "max_leverage_standard",
    "max_leverage_capital",
    "min_tick_size",
    "price_decimals",
    "size_decimals",
    "yahoo_finance_ticker",
    "google_finance_ticker",
]


def _calc_leverage(ratio_str: Any) -> str | int | float:
    if not ratio_str:
        return ""
    try:
        val = float(ratio_str)
        if val <= 0:
            return ""
        lev = 1.0 / val
        return int(lev) if lev.is_integer() else round(lev, 2)
    except (TypeError, ValueError):
        return ""


def _load_existing_annotations(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sym = row.get("symbol", "")
            if sym:
                out[sym] = {
                    "sector_theme": row.get("sector_theme", ""),
                    "yahoo_finance_ticker": row.get("yahoo_finance_ticker", ""),
                    "google_finance_ticker": row.get("google_finance_ticker", ""),
                }
    return out


def _default_ref_tickers(sym: str, asset_class: str, base: str) -> tuple[str, str]:
    clean = base.replace("-USD", "").strip()
    if asset_class == "crypto":
        t = f"{clean}-USD"
        return t, t
    if asset_class == "forex":
        return f"{clean}USD=X", f"{clean}-USD"
    return clean, clean


def _fetch_rest(api_base: str, path: str) -> dict[str, Any]:
    url = f"{api_base.rstrip('/')}{path}"
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "vest-extension-scripts/1.0"})
    with urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_from_feed(feed_path: Path) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    data = json.loads(feed_path.read_text(encoding="utf-8"))
    rest = data.get("restByKey") or {}

    def find_body(prefix: str) -> dict[str, Any]:
        for k, entry in rest.items():
            if k == prefix or k.startswith(f"{prefix}?"):
                return (entry or {}).get("body") or {}
        return {}

    exch = (find_body("/v3/exchangeInfo") or find_body("/v2/exchangeInfo")).get("symbols") or []
    latest = (find_body("/v3/ticker/latest") or find_body("/v2/ticker/latest")).get("tickers") or []
    t24 = (find_body("/v3/ticker/24hr") or find_body("/v2/ticker/24hr")).get("tickers") or []
    oi = (find_body("/v3/oi") or find_body("/v2/oi")).get("ois") or []
    return exch, latest, t24, oi


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or refresh vest_markets_all.csv from Vest extension Feed JSON or REST.")
    parser.add_argument("--from-feed", type=Path, help="Path to vest-feed-*.json downloaded from the extension popup.")
    parser.add_argument("--api-base", default=DEFAULT_API_BASE, help="Vest API base URL (used when --from-feed is omitted).")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_CSV, help="Output CSV path.")
    args = parser.parse_args()

    if args.from_feed:
        exch_list, latest_list, t24_list, oi_list = _extract_from_feed(args.from_feed)
    else:
        exch_list = _fetch_rest(args.api_base, "/v3/exchangeInfo").get("symbols") or []
        latest_list = _fetch_rest(args.api_base, "/v3/ticker/latest").get("tickers") or []
        t24_list = _fetch_rest(args.api_base, "/v3/ticker/24hr").get("tickers") or []
        oi_list = _fetch_rest(args.api_base, "/v3/oi").get("ois") or []

    if not exch_list:
        raise SystemExit("No /exchangeInfo symbols found. Download a Feed JSON from the Vest extension popup and pass --from-feed.")

    annotations = _load_existing_annotations(args.out)
    latest_map = {item["symbol"]: item for item in latest_list if "symbol" in item}
    t24_map = {item["symbol"]: item for item in t24_list if "symbol" in item}
    oi_map = {item["symbol"]: item for item in oi_list if "symbol" in item}

    rows = []
    for ex in sorted(exch_list, key=lambda x: (x.get("asset", ""), x.get("symbol", ""))):
        sym = ex["symbol"]
        ann = annotations.get(sym, {})
        yf_def, gf_def = _default_ref_tickers(sym, ex.get("asset", ""), ex.get("base", ""))
        lat = latest_map.get(sym, {})
        t24 = t24_map.get(sym, {})
        oi = oi_map.get(sym, {})
        rows.append({
            "symbol": sym,
            "display_symbol": ex.get("displaySymbol", ""),
            "display_name": ex.get("displayName", ""),
            "asset_class": ex.get("asset", ""),
            "sector_theme": ann.get("sector_theme", ""),
            "base": ex.get("base", ""),
            "quote": ex.get("quote", ""),
            "is_favorite": False,
            "trading_status": ex.get("tradingStatus", ""),
            "capital_trading_status": ex.get("capitalTradingStatus", ""),
            "mark_price": lat.get("markPrice", ""),
            "index_price": lat.get("indexPrice", ""),
            "change_24h_pct": t24.get("priceChangePercent", ""),
            "volume_24h_usd": t24.get("quoteVolume", ""),
            "volume_24h_base": t24.get("volume", ""),
            "long_oi": oi.get("longOi", ""),
            "short_oi": oi.get("shortOi", ""),
            "funding_rate_1h": lat.get("oneHrFundingRate", ""),
            "taker_fee": ex.get("takerFee", ""),
            "maker_fee": ex.get("makerFee", ""),
            "init_margin_ratio": ex.get("initMarginRatio", ""),
            "capital_init_margin_ratio": ex.get("capitalInitMarginRatio", ""),
            "maint_margin_ratio": ex.get("maintMarginRatio", ""),
            "max_leverage_standard": _calc_leverage(ex.get("initMarginRatio")),
            "max_leverage_capital": _calc_leverage(ex.get("capitalInitMarginRatio")),
            "min_tick_size": ex.get("minTickSize", ""),
            "price_decimals": ex.get("priceDecimals", ""),
            "size_decimals": ex.get("sizeDecimals", ""),
            "yahoo_finance_ticker": ann.get("yahoo_finance_ticker") or yf_def,
            "google_finance_ticker": ann.get("google_finance_ticker") or gf_def,
        })

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} markets to {args.out}")


if __name__ == "__main__":
    main()
