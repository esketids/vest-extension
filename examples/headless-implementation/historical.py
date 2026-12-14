"""On-demand SQLite historical data collector for Vest Markets public REST endpoints.

Only runs when explicitly invoked (CLI `backfill` or MCP `collect_historical_data`).
Uses Python stdlib sqlite3 (WAL mode) + urllib.request so it has zero extra dependencies.
"""

import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_API_BASE_URL = os.environ.get("VEST_API_BASE_URL", "https://server-prod.hz.vestmarkets.com").rstrip("/")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "vest_history.sqlite"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _fetch_json(url: str, timeout_s: float = 15.0) -> Any:
    req = Request(url, headers={"Accept": "application/json", "User-Agent": "vest-historical-collector/1.0"})
    with urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


class HistoricalStore:
    """SQLite (WAL mode) store for Vest OHLCV klines, trades, markets, and OI/24h snapshots."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS klines (
                    symbol TEXT NOT NULL,
                    interval TEXT NOT NULL,
                    open_time_ms INTEGER NOT NULL,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    volume REAL,
                    close_time_ms INTEGER,
                    quote_volume REAL,
                    trade_count INTEGER,
                    PRIMARY KEY (symbol, interval, open_time_ms)
                );
                CREATE INDEX IF NOT EXISTS idx_klines_sym_int_time
                    ON klines (symbol, interval, open_time_ms);

                CREATE TABLE IF NOT EXISTS trades (
                    symbol TEXT NOT NULL,
                    trade_id TEXT NOT NULL,
                    price REAL,
                    qty REAL,
                    quote_qty REAL,
                    side TEXT,
                    time_ms INTEGER,
                    PRIMARY KEY (symbol, trade_id)
                );
                CREATE INDEX IF NOT EXISTS idx_trades_sym_time
                    ON trades (symbol, time_ms);

                CREATE TABLE IF NOT EXISTS markets (
                    symbol TEXT PRIMARY KEY,
                    display_symbol TEXT,
                    base TEXT,
                    quote TEXT,
                    asset TEXT,
                    size_decimals INTEGER,
                    price_decimals INTEGER,
                    raw_json TEXT,
                    updated_at_ms INTEGER
                );

                CREATE TABLE IF NOT EXISTS market_snapshots (
                    ts_ms INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    long_oi REAL,
                    short_oi REAL,
                    open_price REAL,
                    high_price REAL,
                    low_price REAL,
                    quote_volume REAL,
                    raw_json TEXT,
                    PRIMARY KEY (ts_ms, symbol)
                );
                """
            )

    def upsert_klines(self, symbol: str, interval: str, rows: list[list[Any]]) -> int:
        sym = symbol.strip().upper()
        parsed = []
        for r in rows:
            if not isinstance(r, (list, tuple)) or len(r) < 6:
                continue
            parsed.append(
                (
                    sym,
                    interval,
                    int(r[0]),
                    float(r[1]),
                    float(r[2]),
                    float(r[3]),
                    float(r[4]),
                    float(r[5]),
                    int(r[6]) if len(r) > 6 and r[6] is not None else None,
                    float(r[7]) if len(r) > 7 and r[7] is not None else None,
                    int(r[8]) if len(r) > 8 and r[8] is not None else None,
                )
            )
        if not parsed:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO klines (
                    symbol, interval, open_time_ms, open, high, low, close,
                    volume, close_time_ms, quote_volume, trade_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                parsed,
            )
        return len(parsed)

    def upsert_trades(self, symbol: str, rows: list[dict[str, Any]]) -> int:
        sym = symbol.strip().upper()
        parsed = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            qty = float(r.get("qty") or 0)
            side = r.get("side") or ("sell" if qty < 0 else "buy")
            parsed.append(
                (
                    sym,
                    str(r["id"]),
                    float(r.get("price") or 0),
                    abs(qty),
                    abs(float(r.get("quoteQty") or 0)),
                    str(side),
                    int(r.get("time") or 0),
                )
            )
        if not parsed:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO trades (
                    symbol, trade_id, price, qty, quote_qty, side, time_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                parsed,
            )
        return len(parsed)

    def upsert_markets(self, symbols_data: list[dict[str, Any]]) -> int:
        now = _now_ms()
        parsed = []
        for s in symbols_data:
            if not isinstance(s, dict) or not s.get("symbol"):
                continue
            parsed.append(
                (
                    str(s["symbol"]).upper(),
                    s.get("displaySymbol"),
                    s.get("base"),
                    s.get("quote"),
                    s.get("asset"),
                    s.get("sizeDecimals"),
                    s.get("priceDecimals"),
                    json.dumps(s),
                    now,
                )
            )
        if not parsed:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO markets (
                    symbol, display_symbol, base, quote, asset,
                    size_decimals, price_decimals, raw_json, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                parsed,
            )
        return len(parsed)

    def insert_market_snapshots(
        self,
        ois: list[dict[str, Any]],
        tickers_24h: list[dict[str, Any]],
        symbols_filter: set[str] | None = None,
    ) -> int:
        ts = _now_ms()
        by_sym: dict[str, dict[str, Any]] = {}
        for o in ois:
            sym = str(o.get("symbol") or "").upper()
            if sym and (not symbols_filter or sym in symbols_filter):
                by_sym.setdefault(sym, {})["oi"] = o
        for t in tickers_24h:
            sym = str(t.get("symbol") or "").upper()
            if sym and (not symbols_filter or sym in symbols_filter):
                by_sym.setdefault(sym, {})["ticker"] = t

        rows = []
        for sym, bundle in by_sym.items():
            o = bundle.get("oi") or {}
            t = bundle.get("ticker") or {}
            rows.append(
                (
                    ts,
                    sym,
                    float(o["longOi"]) if o.get("longOi") is not None else None,
                    float(o["shortOi"]) if o.get("shortOi") is not None else None,
                    float(t["openPrice"]) if t.get("openPrice") is not None else None,
                    float(t["highPrice"]) if t.get("highPrice") is not None else None,
                    float(t["lowPrice"]) if t.get("lowPrice") is not None else None,
                    float(t["quoteVolume"]) if t.get("quoteVolume") is not None else None,
                    json.dumps(bundle),
                )
            )
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO market_snapshots (
                    ts_ms, symbol, long_oi, short_oi, open_price,
                    high_price, low_price, quote_volume, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def query_klines(self, symbol: str, interval: str = "15m", limit: int = 100) -> list[dict[str, Any]]:
        sym = symbol.strip().upper()
        with self._connect() as conn:
            cur = conn.execute(
                """
                SELECT symbol, interval, open_time_ms, open, high, low, close,
                       volume, close_time_ms, quote_volume, trade_count
                FROM klines
                WHERE symbol = ? AND interval = ?
                ORDER BY open_time_ms DESC
                LIMIT ?
                """,
                (sym, interval, max(1, min(limit, 5000))),
            )
            rows = [dict(r) for r in cur.fetchall()]
        rows.reverse()
        return rows

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            kline_groups = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT symbol, interval, COUNT(*) AS count,
                           MIN(open_time_ms) AS min_open_time_ms,
                           MAX(open_time_ms) AS max_open_time_ms
                    FROM klines
                    GROUP BY symbol, interval
                    ORDER BY symbol, interval
                    """
                ).fetchall()
            ]
            trade_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
            market_count = conn.execute("SELECT COUNT(*) FROM markets").fetchone()[0]
            snap_count = conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "size_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            "klines": kline_groups,
            "trades_count": trade_count,
            "markets_count": market_count,
            "market_snapshots_count": snap_count,
        }


class VestHistoricalCollector:
    """On-demand Vest REST backfill client writing directly into HistoricalStore."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        api_base_url: str | None = None,
        fetcher: Any = None,
    ) -> None:
        self.store = HistoricalStore(db_path)
        self.api_base_url = (api_base_url or DEFAULT_API_BASE_URL).rstrip("/")
        self._fetch = fetcher or _fetch_json

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        qs = f"?{urlencode(params)}" if params else ""
        return self._fetch(f"{self.api_base_url}{path}{qs}")

    def collect(
        self,
        symbols: list[str],
        intervals: list[str] | None = None,
        pages: int = 1,
        limit: int = 500,
        include_trades: bool = True,
        include_metadata: bool = True,
        delay_s: float = 0.15,
    ) -> dict[str, Any]:
        norm_symbols = [s.strip().upper() for s in symbols if s and s.strip()]
        norm_intervals = [i.strip() for i in (intervals or ["15m"]) if i and i.strip()]
        klines_inserted = 0
        trades_inserted = 0
        markets_updated = 0
        snapshots_inserted = 0
        errors: list[str] = []

        if include_metadata:
            try:
                exch = self._get("/v2/exchangeInfo")
                if isinstance(exch, dict):
                    markets_updated = self.store.upsert_markets(exch.get("symbols") or [])
            except (HTTPError, URLError, Exception) as exc:
                errors.append(f"/v2/exchangeInfo: {exc}")

            try:
                oi_resp = self._get("/v2/oi")
                t24_resp = self._get("/v2/ticker/24hr")
                ois = oi_resp.get("ois") or [] if isinstance(oi_resp, dict) else []
                t24 = t24_resp.get("tickers") or [] if isinstance(t24_resp, dict) else []
                snapshots_inserted = self.store.insert_market_snapshots(
                    ois, t24, set(norm_symbols) if norm_symbols else None
                )
            except (HTTPError, URLError, Exception) as exc:
                errors.append(f"/v2/oi|/v2/ticker/24hr: {exc}")

        for sym in norm_symbols:
            for interval in norm_intervals:
                end_time: int | None = None
                for page_idx in range(max(1, pages)):
                    try:
                        if page_idx == 0:
                            resp = self._get("/v2/klines", {"symbol": sym, "interval": interval, "limit": limit})
                        else:
                            resp = self._get(
                                "/v2/klines/history",
                                {"symbol": sym, "interval": interval, "endTime": end_time, "limit": limit},
                            )
                        rows = resp.get("data") or [] if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
                        if not rows:
                            break
                        klines_inserted += self.store.upsert_klines(sym, interval, rows)
                        earliest = min(int(r[0]) for r in rows if isinstance(r, (list, tuple)) and r)
                        if end_time is not None and earliest >= end_time:
                            break
                        end_time = earliest - 1
                        if delay_s > 0 and page_idx + 1 < pages:
                            time.sleep(delay_s)
                    except (HTTPError, URLError, Exception) as exc:
                        errors.append(f"klines {sym} {interval} p{page_idx}: {exc}")
                        break

            if include_trades:
                try:
                    t_rows = self._get("/v2/trades", {"symbol": sym, "limit": min(limit, 500)})
                    if isinstance(t_rows, list):
                        trades_inserted += self.store.upsert_trades(sym, t_rows)
                except (HTTPError, URLError, Exception) as exc:
                    errors.append(f"trades {sym}: {exc}")

        return {
            "db_path": str(self.store.db_path),
            "symbols": norm_symbols,
            "intervals": norm_intervals,
            "pages": pages,
            "klines_inserted": klines_inserted,
            "trades_inserted": trades_inserted,
            "markets_updated": markets_updated,
            "snapshots_inserted": snapshots_inserted,
            "errors": errors,
        }
