"""Independent in-memory state store and compiler for headless Vest Markets tabs."""

from collections import deque
import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

FRAMES_PER_CHANNEL = 200
REST_HISTORY = 100
MAX_REST_URLS = 500

_CHANNEL_FIELDS = ("channel", "stream", "topic", "e", "event", "type", "method")
_SENSITIVE_KEY_RE = re.compile(
    r"token|secret|signature|authorization|password|private.?key|api.?key",
    re.I,
)
_ACCOUNT_PATH_RE = re.compile(
    r"/accounts/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|$)",
    re.I,
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def is_vest_url(url: str) -> bool:
    """Return True if the URL host belongs to vestmarkets.com."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "vestmarkets.com" or host.endswith(".vestmarkets.com")


def redact(value: Any, depth: int = 0) -> Any:
    """Recursively redact sensitive credential/token fields from JSON-like structures."""
    if depth > 12 or value is None or not isinstance(value, (dict, list)):
        return value
    if isinstance(value, list):
        return [redact(v, depth + 1) for v in value]
    return {
        k: "[redacted]" if _SENSITIVE_KEY_RE.search(str(k)) else redact(v, depth + 1)
        for k, v in value.items()
    }


def canonical_rest_key(url: str) -> tuple[str, str, str]:
    """Return (canonical_key, path, sorted_query) for a REST URL."""
    parts = urlsplit(url or "")
    path = parts.path or "/"
    pairs = sorted(parse_qsl(parts.query, keep_blank_values=True))
    query = urlencode(pairs)
    key = f"{path}?{query}" if query else path
    return key, path, query


def _is_heartbeat(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("data") == "pong":
        return True
    return set(data.keys()) <= {"result", "id"} and data.get("result") is None


def _symbol_matches(symbol: str, wanted: set[str] | None) -> bool:
    if not wanted:
        return True
    up = symbol.upper()
    return up in wanted or up.split("-", 1)[0] in wanted


def channel_of(frame: Any) -> str:
    """Best-effort channel name, e.g. 'BTC-PERP@kline_15m' or 'account_state'."""
    if isinstance(frame, dict):
        for field in _CHANNEL_FIELDS:
            value = frame.get(field)
            if isinstance(value, str) and value:
                return value
        data = frame.get("data")
        if isinstance(data, dict):
            for field in _CHANNEL_FIELDS:
                value = data.get(field)
                if isinstance(value, str) and value:
                    return value
    return "unknown"


class VestState:
    """Aggregates network feeds and REST captures across all headless Playwright tabs."""

    def __init__(self) -> None:
        self.latest: dict[str, dict[str, Any]] = {}
        self.frames: dict[str, deque] = {}
        self.counts: dict[str, int] = {}
        self.subscriptions: deque = deque(maxlen=200)
        self.rest_latest: dict[str, dict[str, Any]] = {}
        self.rest_by_url: dict[str, dict[str, Any]] = {}
        self.rest_log: deque = deque(maxlen=REST_HISTORY)
        self.tabs: dict[str, dict[str, Any]] = {}
        self.sockets: dict[str, dict[str, Any]] = {}
        self.heartbeats = 0
        self.binary_frames = 0
        self.account_state_by_id: dict[str, dict[str, Any]] = {}
        self.capital_account_by_id: dict[str, dict[str, Any]] = {}
        self.vest_events_by_asset: dict[int, dict[str, Any]] = {}
        self.notifications_ws: deque = deque(maxlen=100)

    def record_tab(self, tab_key: str, url: str) -> None:
        self.tabs[tab_key] = {"tabKey": tab_key, "url": url, "updatedAt": _now_ms()}

    def record_ws_lifecycle(self, socket: str, url: str, event: str) -> None:
        self.sockets[f"{socket}:{url}"] = {
            "socket": socket,
            "url": url,
            "state": event,
            "ts": _now_ms(),
        }

    def record_ws_sent(self, socket: str, payload: str | bytes) -> None:
        if not isinstance(payload, str):
            return
        try:
            msg = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        method = str(msg.get("method") or "")
        if re.search(r"SUBSCRIBE", method, re.I):
            self.subscriptions.append(
                {
                    "socket": socket,
                    "ts": _now_ms(),
                    "method": method,
                    "params": msg.get("params"),
                }
            )

    def record_ws_frame(self, socket: str, raw: str | bytes, tab_key: str | None = None) -> None:
        if isinstance(raw, bytes):
            self.binary_frames += 1
            return
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return
        if _is_heartbeat(parsed):
            self.heartbeats += 1
            return

        data = redact(parsed)
        key = channel_of(data)
        ts = _now_ms()
        entry = {
            "channel": key,
            "socket": socket,
            "tabKey": tab_key,
            "ts": ts,
            "data": data,
        }
        self.latest[key] = entry
        self.frames.setdefault(key, deque(maxlen=FRAMES_PER_CHANNEL)).append(entry)
        self.counts[key] = self.counts.get(key, 0) + 1

        payload = data.get("data") if isinstance(data, dict) else None
        if not isinstance(payload, dict):
            return
        if key == "account_state":
            acct_id = payload.get("account_id")
            if isinstance(acct_id, str) and acct_id:
                self.account_state_by_id[acct_id] = entry
        elif key == "capital_account":
            acct_id = payload.get("account_id")
            if isinstance(acct_id, str) and acct_id:
                self.capital_account_by_id[acct_id] = entry
        elif key == "vest_events":
            asset_id = payload.get("assetId")
            if isinstance(asset_id, int):
                self.vest_events_by_asset[asset_id] = entry
        elif key == "notifications":
            self.notifications_ws.append(entry)

    def record_rest_response(
        self,
        url: str,
        method: str,
        status: int,
        body: Any,
        tab_key: str | None = None,
    ) -> None:
        if not is_vest_url(url) or "/auth/" in url:
            return
        key, path, query = canonical_rest_key(url)
        ts = _now_ms()
        entry = {
            "key": key,
            "path": path,
            "query": query,
            "method": method.upper(),
            "url": url,
            "status": status,
            "tabKey": tab_key,
            "ts": ts,
            "body": redact(body),
        }
        self.rest_latest[path] = entry
        self.rest_by_url[key] = entry
        if len(self.rest_by_url) > MAX_REST_URLS:
            oldest_key = min(self.rest_by_url, key=lambda k: self.rest_by_url[k].get("ts") or 0)
            del self.rest_by_url[oldest_key]
        self.rest_log.append({k: entry[k] for k in ("key", "path", "method", "status", "ts")})

    # ---- queries ----
    def _age(self, ts: Any) -> float | None:
        return round((_now_ms() - ts) / 1000, 1) if isinstance(ts, (int, float)) else None

    def _rest_body(self, path: str) -> Any:
        entry = self.rest_latest.get(path)
        return entry.get("body") if entry else None

    def channels(self, contains: str = "") -> list[dict[str, Any]]:
        needle = contains.lower()
        return sorted(
            (
                {
                    "channel": k,
                    "socket": v.get("socket"),
                    "tabKey": v.get("tabKey"),
                    "count": self.counts.get(k, 0),
                    "age_s": self._age(v.get("ts")),
                }
                for k, v in self.latest.items()
                if needle in k.lower()
            ),
            key=lambda c: c["channel"],
        )

    def latest_for(self, suffix: str, symbols: list[str] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        wanted = {s.upper() for s in symbols} if symbols else None
        tag = suffix.lstrip("@")
        for key, entry in self.latest.items():
            if "@" not in key:
                continue
            symbol, chan = key.split("@", 1)
            if not (chan == tag or chan.startswith(tag + "_")):
                continue
            if not _symbol_matches(symbol, wanted):
                continue
            out[symbol] = {"channel": key, "age_s": self._age(entry.get("ts")), "data": entry.get("data")}
        return out

    def recent(self, channel: str, limit: int = 20) -> list[dict[str, Any]]:
        frames = list(self.frames.get(channel, []))[-limit:]
        return [{"age_s": self._age(f.get("ts")), "data": f.get("data")} for f in frames]

    def matching(self, words: tuple[str, ...]) -> dict[str, Any]:
        return {
            k: {"age_s": self._age(v.get("ts")), "data": v.get("data")}
            for k, v in self.latest.items()
            if any(w in k.lower() for w in words)
        }

    def rest(self, contains: tuple[str, ...]) -> dict[str, Any]:
        return {
            k: {
                "age_s": self._age(v.get("ts")),
                "method": v.get("method"),
                "status": v.get("status"),
                "url": v.get("url"),
                "body": v.get("body"),
            }
            for k, v in self.rest_by_url.items()
            if any(c in k.lower() for c in contains)
        }

    def active_account_ids_from_rest(self) -> list[str]:
        found: list[str] = []
        for entry in self.rest_by_url.values():
            parts = urlsplit(entry.get("url", ""))
            for aid in parse_qs(parts.query).get("account_id", []):
                if aid not in found:
                    found.append(aid)
            m = _ACCOUNT_PATH_RE.search(parts.path)
            if m and m.group(1) not in found:
                found.append(m.group(1))
        return found

    def stream_stats(self, channel_contains: str = "") -> dict[str, Any]:
        return {
            "tabs": self.tabs,
            "sockets": self.sockets,
            "channels": self.channels(channel_contains),
            "recent_subscriptions": list(self.subscriptions)[-20:],
            "heartbeats_skipped": self.heartbeats,
            "binary_frames_skipped": self.binary_frames,
            "rest_paths": sorted(self.rest_latest),
            "rest_urls": sorted(self.rest_by_url),
        }

    # ---- compiled views ----
    def compile_markets(self, symbols: list[str] | None = None) -> dict[str, Any]:
        wanted = {s.upper() for s in symbols} if symbols else None
        markets: dict[str, dict[str, Any]] = {}

        def bucket(sym: str) -> dict[str, Any]:
            return markets.setdefault(sym, {"symbol": sym})

        exch = self._rest_body("/v3/exchangeInfo")
        if isinstance(exch, dict):
            for s in exch.get("symbols") or []:
                if s.get("symbol"):
                    bucket(s["symbol"])["exchange_info"] = s

        latest_tickers = self._rest_body("/v3/ticker/latest")
        if isinstance(latest_tickers, dict):
            for t in latest_tickers.get("tickers") or []:
                if t.get("symbol"):
                    bucket(t["symbol"])["ticker_rest"] = t

        stats_24h = self._rest_body("/v3/ticker/24hr")
        if isinstance(stats_24h, dict):
            for t in stats_24h.get("tickers") or []:
                if t.get("symbol"):
                    bucket(t["symbol"])["stats_24h"] = t

        oi_body = self._rest_body("/v3/oi")
        if isinstance(oi_body, dict):
            for o in oi_body.get("ois") or []:
                if o.get("symbol"):
                    bucket(o["symbol"])["open_interest"] = o

        hours_by_asset: dict[int, Any] = {}
        mh_body = self._rest_body("/v4/market-hours")
        if isinstance(mh_body, list):
            for item in mh_body:
                aid = item.get("assetId")
                if isinstance(aid, int):
                    hours_by_asset[aid] = item

        for sym, frame in self.latest_for("@ticker").items():
            bucket(sym)["live_ticker"] = frame

        for sym, frame in self.latest_for("@depth").items():
            d = (frame.get("data") or {}).get("data") if isinstance(frame.get("data"), dict) else None
            bids = d.get("bids") if isinstance(d, dict) else None
            asks = d.get("asks") if isinstance(d, dict) else None
            bucket(sym)["live_depth_summary"] = {
                "channel": frame.get("channel"),
                "age_s": frame.get("age_s"),
                "mid": d.get("mid") if isinstance(d, dict) else None,
                "best_bid": bids[0] if isinstance(bids, list) and bids else None,
                "best_ask": asks[0] if isinstance(asks, list) and asks else None,
            }

        for sym, m in markets.items():
            aid = (m.get("exchange_info") or {}).get("assetId")
            if isinstance(aid, int):
                if aid in hours_by_asset:
                    m["market_hours"] = hours_by_asset[aid]
                if aid in self.vest_events_by_asset:
                    ev = self.vest_events_by_asset[aid]
                    m["trading_state_ws"] = {"age_s": self._age(ev.get("ts")), "data": ev.get("data")}

        filtered = {sym: data for sym, data in sorted(markets.items()) if _symbol_matches(sym, wanted)}
        return {
            "count": len(filtered),
            "leverage_limits": self._rest_body("/v3/exchangeInfo/leverageLimits"),
            "markets": filtered,
        }

    def compile_portfolio(self, account_id: str | None = None) -> dict[str, Any]:
        accounts: dict[str, dict[str, Any]] = {}

        def acct(aid: str) -> dict[str, Any]:
            return accounts.setdefault(aid, {"account_id": aid})

        rest_accts = self._rest_body("/v3/accounts")
        if isinstance(rest_accts, dict):
            for a in rest_accts.get("accounts") or []:
                if a.get("account_id"):
                    acct(a["account_id"])["account_balance"] = a

        cap_active = self._rest_body("/v3/capital/accounts/active")
        if isinstance(cap_active, dict):
            for a in cap_active.get("accounts") or []:
                if a.get("id"):
                    acct(a["id"])["capital_plan"] = a

        user_state = self._rest_body("/v3/user-state")
        if isinstance(user_state, dict):
            acct_map = user_state.get("accounts")
            if isinstance(acct_map, dict):
                for aid, info in acct_map.items():
                    if isinstance(info, dict):
                        acct(aid)["user_state"] = info
                        if info.get("name"):
                            acct(aid)["name"] = info["name"]
            elif isinstance(acct_map, list):
                for info in acct_map:
                    if isinstance(info, dict) and info.get("accountId"):
                        aid = info["accountId"]
                        acct(aid)["user_state"] = info
                        if info.get("name"):
                            acct(aid)["name"] = info["name"]

        for entry in self.rest_by_url.values():
            path = entry.get("path", "")
            if path.startswith("/v3/user-state/accounts/") and isinstance(entry.get("body"), dict):
                body = entry["body"]
                aid = body.get("accountId") or path.rsplit("/", 1)[-1]
                if aid:
                    acct(aid)["user_state"] = body
                    if body.get("name"):
                        acct(aid)["name"] = body["name"]

        for aid, entry in self.account_state_by_id.items():
            acct(aid)["live_ws_state"] = {"age_s": self._age(entry.get("ts")), "data": entry.get("data")}

        for aid, entry in self.capital_account_by_id.items():
            acct(aid)["live_capital_ws"] = {"age_s": self._age(entry.get("ts")), "data": entry.get("data")}

        opened_pos = self._rest_body("/v3/positions/opened")
        for pos in (opened_pos.get("positions") or []) if isinstance(opened_pos, dict) else []:
            aid = pos.get("accountId") or pos.get("account_id")
            if aid:
                acct(aid).setdefault("open_positions", []).append(pos)

        opened_ord = self._rest_body("/v3/positions/opened-orders")
        for ord_item in (opened_ord.get("orders") or []) if isinstance(opened_ord, dict) else []:
            aid = ord_item.get("accountId") or ord_item.get("account_id")
            if aid:
                acct(aid).setdefault("open_orders", []).append(ord_item)

        filtered = (
            {aid: data for aid, data in accounts.items() if aid == account_id}
            if account_id
            else dict(sorted(accounts.items()))
        )

        perf = self._rest_body("/v3/trading-performance/series")
        latest_perf: dict[str, Any] = {}
        if isinstance(perf, dict):
            for item in perf.get("items") or []:
                aid = item.get("account_id")
                if not aid or (account_id and aid != account_id):
                    continue
                prev = latest_perf.get(aid)
                if not prev or (item.get("ts") or 0) >= (prev.get("ts") or 0):
                    latest_perf[aid] = item

        return {
            "account_count": len(filtered),
            "accounts": filtered,
            "capital_limits": self._rest_body("/v3/capital/limits"),
            "active_capital_limits": cap_active.get("limits") if isinstance(cap_active, dict) else None,
            "latest_performance_by_account": latest_perf,
            "payouts": self._rest_body("/v3/history/payouts"),
            "last_used_account_id": (
                (user_state.get("preferences") or {}).get("lastUsedAccountId")
                if isinstance(user_state, dict)
                else None
            ),
        }

    def compile_notifications(self, limit: int = 20) -> dict[str, Any]:
        inbox = self._rest_body("/v3/notifications/inbox")
        counts = self._rest_body("/v3/notifications/inbox/counts")
        ws_items = [
            {"age_s": self._age(e.get("ts")), "data": e.get("data")}
            for e in list(self.notifications_ws)[-limit:]
        ]
        inbox_items = (inbox.get("items") or [])[:limit] if isinstance(inbox, dict) else []
        return {
            "counts": counts,
            "inbox_items": inbox_items,
            "ws_notifications": ws_items,
        }

    def compile_website_state(
        self,
        sections: list[str] | None = None,
        symbols: list[str] | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        all_sections = [
            "markets",
            "accounts",
            "positions",
            "open_orders",
            "order_books",
            "recent_trades",
            "klines",
            "history",
            "performance",
            "notifications",
            "user_state",
            "payments",
            "stream_health",
        ]
        chosen = (
            [s.strip().lower() for s in sections if s and s.strip().lower() != "dom"]
            if sections
            else all_sections
        )
        wanted = {s.upper() for s in symbols} if symbols else None
        out: dict[str, Any] = {"generated_at_ms": _now_ms(), "sections_included": chosen}

        if "markets" in chosen:
            out["markets"] = self.compile_markets(symbols)

        if any(s in chosen for s in ("accounts", "positions", "open_orders", "performance")):
            portfolio = self.compile_portfolio(account_id)
            if "accounts" in chosen:
                out["accounts"] = portfolio["accounts"]
                out["capital_limits"] = portfolio["capital_limits"]
                out["active_capital_limits"] = portfolio["active_capital_limits"]
                out["last_used_account_id"] = portfolio["last_used_account_id"]
            if "positions" in chosen:
                opened_pos = self._rest_body("/v3/positions/opened")
                positions = (opened_pos.get("positions") or []) if isinstance(opened_pos, dict) else []
                if account_id:
                    positions = [p for p in positions if (p.get("accountId") or p.get("account_id")) == account_id]
                out["positions"] = positions
            if "open_orders" in chosen:
                opened_ord = self._rest_body("/v3/positions/opened-orders")
                orders = (opened_ord.get("orders") or []) if isinstance(opened_ord, dict) else []
                if account_id:
                    orders = [o for o in orders if (o.get("accountId") or o.get("account_id")) == account_id]
                out["open_orders"] = orders
            if "performance" in chosen:
                out["performance"] = {
                    "latest_by_account": portfolio["latest_performance_by_account"],
                    "payouts": portfolio["payouts"],
                    "series": self._rest_body("/v3/trading-performance/series"),
                }

        if "order_books" in chosen:
            books = {}
            for sym, frame in self.latest_for("@depth", symbols).items():
                d = (frame.get("data") or {}).get("data") if isinstance(frame.get("data"), dict) else None
                books[sym] = {
                    "channel": frame.get("channel"),
                    "age_s": frame.get("age_s"),
                    "mid": d.get("mid") if isinstance(d, dict) else None,
                    "bids": (d.get("bids") or [])[:5] if isinstance(d, dict) else [],
                    "asks": (d.get("asks") or [])[:5] if isinstance(d, dict) else [],
                }
            out["order_books"] = books

        if "recent_trades" in chosen:
            trades_ws = {
                sym: self.recent(info["channel"], 5)
                for sym, info in self.latest_for("@trades_batch", symbols).items()
            }
            out["recent_trades"] = {"ws": trades_ws, "rest": self.rest(("/v3/trades",))}

        if "klines" in chosen:
            kline_frames = {
                k: {"age_s": self._age(v.get("ts")), "data": v.get("data")}
                for k, v in self.latest.items()
                if "@kline" in k.lower() and _symbol_matches(k.split("@", 1)[0], wanted)
            }
            out["klines"] = {"ws": kline_frames, "rest": self.rest(("/v2/klines",))}

        if "history" in chosen:
            out["history"] = self.rest(("history", "trades", "fills", "payouts", "positions/close"))

        if "notifications" in chosen:
            out["notifications"] = self.compile_notifications(20)

        if "user_state" in chosen:
            out["user_state"] = self.rest(("/v3/user-state", "/v3/kyc", "/v3/affiliate", "/api/v2/referrals"))

        if "payments" in chosen:
            out["payments"] = self.rest(("/v3/payments",))

        if "stream_health" in chosen:
            out["stream_health"] = {
                "tabs": self.tabs,
                "sockets": self.sockets,
                "ws_channel_count": len(self.latest),
                "rest_url_count": len(self.rest_by_url),
                "heartbeats_skipped": self.heartbeats,
                "binary_frames_skipped": self.binary_frames,
            }

        return out
