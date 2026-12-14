"""Standalone Playwright persistent-context multi-tab runner for Vest Markets."""

import asyncio
import json
import os
from pathlib import Path
import sys
from typing import Any

from config import HeadlessConfig, normalize_symbol
from state import VestState, is_vest_url
from wallet_signer import WalletSigner, attach_wallet_provider


def build_chromium_launch_args(
    platform: str,
    headless: bool,
    no_sandbox: bool = False,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Build OS-appropriate Chromium launch flags for Linux servers and desktop hosts."""
    args: list[str] = []
    if platform.lower().startswith("linux"):
        args.append("--disable-dev-shm-usage")
        if headless:
            args.append("--disable-gpu")
    if no_sandbox:
        args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
    for flag in extra_args or []:
        f = flag.strip()
        if f and f not in args:
            args.append(f)
    return args


def validate_order_request(
    side: str,
    size: float,
    price: float,
    reduce_only: bool,
    max_notional_usd: float,
) -> str | None:
    """Validate order inputs and notional cap; return error string or None if valid."""
    side_norm = side.strip().lower()
    if side_norm not in ("buy", "sell"):
        return f"Invalid side {side!r}; must be 'buy' or 'sell'."
    if price <= 0 or size <= 0:
        return "price and size must be positive numbers."
    notional = round(price * size, 2)
    if not reduce_only and notional > max_notional_usd:
        return (
            f"Order notional ${notional} exceeds safety cap ${max_notional_usd:.2f} "
            "(override with VEST_MAX_ORDER_USD env var or use reduce_only=True)."
        )
    return None


def verify_account_lock(
    active_account: dict[str, Any] | None,
    authorized_id: str,
    authorized_name: str,
) -> str | None:
    """Ensure the active tab is locked to the authorized account; return error or None."""
    acct = active_account or {}
    tab_hash = acct.get("storedAccountId")
    displayed = acct.get("displayedName")
    is_auth = bool(acct.get("isAuthorized"))
    if (tab_hash and tab_hash != authorized_id) or not is_auth:
        return (
            f"Account hash mismatch: tab has {tab_hash or displayed!r}, "
            f"expected {authorized_id!r} ({authorized_name})."
        )
    return None


_SNAPSHOT_JS = """
({ authorizedId, authorizedName }) => {
  const textOf = (el) => (el ? el.innerText.replace(/\\s+/g, " ").trim() : null);

  function findLabelValue(root, label) {
    if (!root) return null;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      if (node.textContent.trim().toLowerCase() === label.toLowerCase()) {
        const parent = node.parentElement?.parentElement;
        if (parent) {
          const parts = parent.innerText.split(/\\n+/).map((s) => s.trim()).filter(Boolean);
          const idx = parts.findIndex((p) => p.toLowerCase() === label.toLowerCase());
          if (idx !== -1 && parts[idx + 1]) return parts[idx + 1];
        }
      }
    }
    return null;
  }

  function detectActiveAccount() {
    const header = document.querySelector("header") || document.body;
    const headerText = header?.innerText || "";
    let displayedName = null;
    if (headerText.includes(authorizedName)) {
      displayedName = authorizedName;
    } else {
      const m = headerText.match(/(EVAL\\s*\\d+|Account\\s+\\d+|Primary\\s+Account)/i);
      if (m) displayedName = m[1];
    }

    let storedAccountId = null;
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i) || "";
        const v = localStorage.getItem(k) || "";
        if (v.includes(authorizedId) && /account|selected|active/i.test(k + v)) {
          storedAccountId = authorizedId;
          break;
        }
        const uuidMatch = v.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i);
        if (uuidMatch && /active.*account|selected.*account|current.*account/i.test(k)) {
          storedAccountId = uuidMatch[0];
        }
      }
    } catch (_err) {}

    const isAuthorized =
      displayedName === authorizedName &&
      (!storedAccountId || storedAccountId === authorizedId);

    return {
      displayedName,
      storedAccountId,
      authorizedAccountId: authorizedId,
      authorizedAccountName: authorizedName,
      isAuthorized,
    };
  }

  function parseTableRows(container) {
    if (!container) return [];
    const rows = Array.from(container.querySelectorAll("tbody tr, [role='row']"));
    return rows
      .map((row) => {
        const cells = Array.from(row.querySelectorAll("td, [role='cell']"));
        if (cells.length < 2) return null;
        return cells.map((c) => textOf(c));
      })
      .filter(Boolean);
  }

  function parseStructuredTables(root) {
    if (!root) return [];
    const out = [];
    for (const tbl of Array.from(root.querySelectorAll("table, [role='table']"))) {
      if (tbl.offsetParent === null) continue;
      const headers = Array.from(tbl.querySelectorAll("thead th, [role='columnheader']"))
        .map((h) => textOf(h) || "")
        .filter(Boolean);
      const rows = parseTableRows(tbl);
      if (!rows.length) continue;
      const objects = headers.length
        ? rows.map((row) => {
            const obj = {};
            row.forEach((val, idx) => {
              obj[headers[idx] || `col_${idx}`] = val;
            });
            return obj;
          })
        : [];
      out.push({ headers, rows, objects });
    }
    return out;
  }

  const healthEl = document.querySelector("#account-health");
  const bodyText = document.body?.innerText || "";
  const pathname = window.location.pathname || "";
  const symMatch = pathname.match(/\\/trade\\/([^/?#]+)/i);

  const drawdownMatch = bodyText.match(/Max\\.\\s*Drawdown\\s*Left:\\s*(\\$[\\d,.-]+)/i);
  const leverageMatch = bodyText.match(/Leverage:\\s*([\\d.]+x)/i);
  const pnlMatch = bodyText.match(/Unr\\.\\s*PnL:\\s*([+-]?\\$[\\d,.-]+)/i);
  const inPosMatch = bodyText.match(/In\\s*Positions:\\s*(\\$[\\d,.-]+)/i);
  const inOrdMatch = bodyText.match(/In\\s*Orders:\\s*(\\$[\\d,.-]+)/i);

  const tabs = Array.from(document.querySelectorAll("[role='tab']"))
    .filter((el) => el.offsetParent !== null)
    .slice(0, 30)
    .map((el) => ({
      text: textOf(el),
      active: el.getAttribute("aria-selected") === "true" || el.getAttribute("data-state") === "active",
    }))
    .filter((t) => t.text);

  return {
    timestamp: new Date().toISOString(),
    url: window.location.href,
    title: document.title,
    pathname,
    symbol: symMatch ? symMatch[1].toUpperCase() : null,
    activeAccount: detectActiveAccount(),
    account: {
      accountHealth: findLabelValue(healthEl, "Account Health") || healthEl?.innerText.match(/(\\d+%)/)?.[1] || null,
      accountValue: findLabelValue(healthEl, "Account Value") || findLabelValue(document.body, "Account Value"),
      leverage: findLabelValue(healthEl, "Leverage") || leverageMatch?.[1] || null,
      unrealizedPnl: findLabelValue(healthEl, "Unrealized PnL") || pnlMatch?.[1] || null,
      maxDrawdownLeft: drawdownMatch?.[1] || null,
      inPositions: inPosMatch?.[1] || null,
      inOrders: inOrdMatch?.[1] || null,
    },
    marketHeader: {
      markPrice: findLabelValue(document.body, "Mark Price") || findLabelValue(document.body, "Mark"),
      indexPrice: findLabelValue(document.body, "Index Price") || findLabelValue(document.body, "Index"),
      change24h: findLabelValue(document.body, "24h Change"),
      volume24h: findLabelValue(document.body, "24h Volume"),
      openInterest: findLabelValue(document.body, "Open Interest"),
      fundingRate: findLabelValue(document.body, "Funding") || findLabelValue(document.body, "Funding / Countdown"),
    },
    tabs,
    tableRows: parseTableRows(document.body),
    tables: parseStructuredTables(document.body),
  };
}
"""


_PLACE_ORDER_JS = """
async ({ symbol, side, price, size, reduceOnly, dryRun, authorizedName }) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const textOf = (el) => (el ? el.innerText.replace(/\\s+/g, " ").trim() : null);

  function clickButtonByText(root, regex, pickLast = false) {
    const btns = Array.from((root || document).querySelectorAll("button, [role='tab']")).filter(
      (b) => b.offsetParent !== null && !b.disabled && regex.test((b.innerText || "").trim())
    );
    if (!btns.length) return null;
    const btn = pickLast ? btns[btns.length - 1] : btns[0];
    btn.click();
    return (btn.innerText || "").trim();
  }

  function setReactInput(input, value) {
    input.focus();
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
    if (setter) setter.call(input, String(value));
    else input.value = String(value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function findSubmitButton(formRoot, orderSide) {
    const scope = formRoot || document;
    const submitBtn = Array.from(scope.querySelectorAll("button[type='submit']")).find(
      (b) => b.offsetParent !== null && !b.disabled
    );
    if (submitBtn) return submitBtn;

    const sideRe =
      orderSide === "buy"
        ? /^(buy|long|place\\s*(buy|long|order)|submit)/i
        : /^(sell|short|place\\s*(sell|short|order)|submit)/i;
    for (const root of [scope, document]) {
      const candidates = Array.from(root.querySelectorAll("button")).filter(
        (b) =>
          b.offsetParent !== null &&
          !b.disabled &&
          b.getAttribute("role") !== "tab" &&
          !b.closest("table, thead, tbody, nav, header") &&
          sideRe.test((b.innerText || "").trim())
      );
      if (candidates.length) return candidates[candidates.length - 1];
    }
    return null;
  }

  clickButtonByText(document, /^limit$/i);
  await sleep(120);
  clickButtonByText(
    document,
    side === "buy" ? /^(buy|long|buy\\s*\\/\\s*long)$/i : /^(sell|short|sell\\s*\\/\\s*short)$/i
  );
  await sleep(120);

  const inputs = Array.from(document.querySelectorAll("input")).filter(
    (el) =>
      el.offsetParent !== null &&
      !["checkbox", "radio", "range", "hidden", "search"].includes(el.type) &&
      !el.closest("header, nav, table")
  );
  const ownLabel = (el) => {
    const box = el.closest("label") || el.parentElement;
    return [el.placeholder, el.name, el.id, el.ariaLabel, box?.innerText].filter(Boolean).join(" ");
  };

  let priceInput = inputs.find((i) => /\\bprice\\b/i.test(ownLabel(i)));
  let sizeInput = inputs.find((i) => i !== priceInput && /\\b(amount|size|qty|quantity)\\b/i.test(ownLabel(i)));
  if (!priceInput || !sizeInput || priceInput === sizeInput) {
    const numericInputs = inputs.filter(
      (i) => i.inputMode === "decimal" || i.type === "number" || /^[\\d.,]*$/.test(i.value || "")
    );
    if (numericInputs.length >= 2) {
      priceInput = numericInputs[0];
      sizeInput = numericInputs.find((i) => i !== priceInput);
    }
  }
  if (!priceInput || !sizeInput || priceInput === sizeInput) {
    const diag = inputs.map((i) => ({ type: i.type, name: i.name, ph: i.placeholder, val: i.value }));
    throw new Error("Could not locate distinct Price and Size inputs: " + JSON.stringify(diag));
  }

  const baseTicker = symbol.split("-")[0];
  const sizeRow = sizeInput.closest("div")?.parentElement || sizeInput.parentElement;
  const unitBtn = Array.from((sizeRow || document).querySelectorAll("button, [role='button']")).find((b) =>
    new RegExp(`^(USD|${baseTicker})$`, "i").test((b.innerText || "").trim())
  );
  if (unitBtn && /^USD$/i.test((unitBtn.innerText || "").trim())) {
    unitBtn.click();
    await sleep(100);
    clickButtonByText(document, new RegExp(`^${baseTicker}$`, "i"));
    await sleep(100);
  }

  const orderForm =
    priceInput.closest("form") ||
    sizeInput.closest("form") ||
    priceInput.parentElement?.parentElement?.parentElement?.parentElement;

  setReactInput(priceInput, price);
  setReactInput(sizeInput, size);
  await sleep(150);

  const reduceCb = Array.from(document.querySelectorAll("input[type='checkbox']")).find((cb) =>
    /reduce/i.test(cb.closest("label")?.innerText || cb.parentElement?.innerText || "")
  );
  if (reduceCb && Boolean(reduceCb.checked) !== Boolean(reduceOnly)) {
    reduceCb.click();
    await sleep(100);
  }

  const submitBtn = findSubmitButton(orderForm, side);
  const summary = {
    authorizedAccountName: authorizedName,
    symbol,
    side,
    price,
    size,
    filledPrice: priceInput.value,
    filledSize: sizeInput.value,
    notionalUsd: Number((price * size).toFixed(2)),
    reduceOnly: reduceCb ? Boolean(reduceCb.checked) : Boolean(reduceOnly),
    submitButtonText: submitBtn ? textOf(submitBtn) : null,
    dryRun: Boolean(dryRun),
  };

  if (dryRun) return { ...summary, status: "dry_run_filled_form_only" };
  if (!submitBtn) throw new Error("Could not find enabled Submit button on order form.");

  submitBtn.click();
  await sleep(250);
  const confirmClicked = clickButtonByText(document, /^confirm(\\s+order)?$/i, true);
  return {
    ...summary,
    status: "submitted",
    buttonClicked: textOf(submitBtn),
    confirmDialogClicked: confirmClicked,
  };
}
"""


_CANCEL_ORDER_JS = """
async ({ symbolFilter, orderIdPrefix, dryRun, authorizedName }) => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const textOf = (el) => (el ? el.innerText.replace(/\\s+/g, " ").trim() : null);

  const openOrdersBtn = Array.from(document.querySelectorAll("button, [role='tab']")).find(
    (b) => b.offsetParent !== null && !b.disabled && /^open\\s+orders/i.test((b.innerText || "").trim())
  );
  if (openOrdersBtn) {
    openOrdersBtn.click();
    await sleep(250);
  }

  const rows = Array.from(document.querySelectorAll("tbody tr, [role='row']")).filter((row) => {
    const cells = row.querySelectorAll("td, [role='cell']");
    return cells.length >= 2 && row.offsetParent !== null;
  });

  const hasAccountColumn = rows.some((r) =>
    /\\b(EVAL\\s*\\d+|Account\\s+\\d+|Primary\\s+Account)\\b/i.test(textOf(r) || "")
  );

  const matches = rows.filter((row) => {
    const txt = textOf(row) || "";
    if (hasAccountColumn && !txt.toUpperCase().includes(authorizedName.toUpperCase())) return false;
    if (orderIdPrefix && !txt.toLowerCase().includes(orderIdPrefix.toLowerCase())) return false;
    if (symbolFilter && !txt.toUpperCase().includes(symbolFilter.toUpperCase())) return false;
    return true;
  });

  if (!matches.length) {
    return {
      status: "no_matching_open_order",
      openOrderRowsSeen: rows.map((r) => textOf(r)),
    };
  }

  const targetRow = matches[0];
  const cancelBtn = Array.from(targetRow.querySelectorAll("button")).find(
    (b) =>
      b.offsetParent !== null &&
      !b.disabled &&
      /cancel|×|✕|close/i.test((b.innerText || b.ariaLabel || "").trim())
  );

  const result = {
    matchedRow: textOf(targetRow),
    cancelButtonText: cancelBtn ? textOf(cancelBtn) || cancelBtn.ariaLabel || "icon" : null,
    dryRun: Boolean(dryRun),
  };
  if (dryRun) return { ...result, status: "dry_run_matched_order" };
  if (!cancelBtn) throw new Error("Found matching Open Order row, but could not locate its Cancel button.");
  cancelBtn.click();
  await sleep(250);
  return { ...result, status: "cancel_clicked" };
}
"""


class HeadlessVestRunner:
    """Owns a persistent Playwright Chromium context with multi-tab Vest capture."""

    def __init__(self, config: HeadlessConfig | None = None) -> None:
        self.config = config or HeadlessConfig.from_env()
        self.state = VestState()
        self._pw: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}
        self._hooked_pages: set[int] = set()
        self._tasks: set[asyncio.Task] = set()
        self._started = False

    @property
    def is_running(self) -> bool:
        return self._started and self._context is not None

    def _spawn_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _attach_page_hooks(self, page: Any, tab_key: str) -> None:
        pid = id(page)
        if pid in self._hooked_pages:
            return
        self._hooked_pages.add(pid)

        def on_websocket(ws: Any) -> None:
            ws_url = ws.url or ""
            if not is_vest_url(ws_url):
                return
            socket = "private" if "/private" in ws_url else "public"
            self.state.record_ws_lifecycle(socket, ws_url, "open")
            ws.on("framereceived", lambda payload: self.state.record_ws_frame(socket, payload, tab_key=tab_key))
            ws.on("framesent", lambda payload: self.state.record_ws_sent(socket, payload))
            ws.on("close", lambda _ws: self.state.record_ws_lifecycle(socket, ws_url, "close"))

        async def handle_response(response: Any) -> None:
            url = response.url or ""
            if not is_vest_url(url) or "/auth/" in url:
                return
            ctype = (response.headers.get("content-type") or "").lower()
            if "json" not in ctype and "/v2/" not in url and "/v3/" not in url and "/v4/" not in url:
                return
            try:
                body = await response.json()
            except Exception:
                return
            method = response.request.method if response.request else "GET"
            self.state.record_rest_response(url, method, response.status, body, tab_key=tab_key)

        page.on("websocket", on_websocket)
        page.on("response", lambda res: self._spawn_task(handle_response(res)))
        page.on(
            "framenavigated",
            lambda frame: self.state.record_tab(tab_key, frame.url) if frame == page.main_frame else None,
        )

    def _launch_kwargs(self, use_headless: bool) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.config.profile_dir),
            "headless": use_headless,
            "viewport": {"width": 1440, "height": 900},
            "args": build_chromium_launch_args(
                sys.platform,
                use_headless,
                no_sandbox=self.config.no_sandbox,
                extra_args=self.config.extra_args,
            ),
        }
        exe = self.config.resolve_chromium_executable()
        if exe:
            kwargs["executable_path"] = exe
        return kwargs

    async def start(self, symbols: list[str] | None = None, headless: bool | None = None) -> None:
        if self.is_running:
            return
        from playwright.async_api import async_playwright

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        use_headless = self.config.headless if headless is None else headless
        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(**self._launch_kwargs(use_headless))
        if self.config.has_wallet_credentials():
            signer = WalletSigner(
                self.config.wallet_private_key or "",
                address=self.config.wallet_address,
                chain_id=self.config.chain_id,
            )
            await attach_wallet_provider(self._context, signer)
        self._started = True

        target_symbols = [normalize_symbol(s) for s in (symbols or self.config.symbols) if s.strip()]
        for sym in target_symbols:
            await self.open_symbol(sym)

    async def open_symbol(self, symbol: str) -> dict[str, Any]:
        if not self.is_running:
            raise RuntimeError("Headless browser is not started yet.")
        sym = normalize_symbol(symbol)
        url = f"{self.config.base_url}/trade/{sym}"

        page = self._pages.get(sym)
        if page is None or page.is_closed():
            existing_blank = (
                self._context.pages[0]
                if not self._pages and self._context.pages and self._context.pages[0].url in ("about:blank", "")
                else None
            )
            page = existing_blank or await self._context.new_page()
            self._pages[sym] = page
            self._attach_page_hooks(page, sym)

        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        self.state.record_tab(sym, page.url)
        return {"symbol": sym, "url": page.url, "title": await page.title()}

    async def close_symbol(self, symbol: str) -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        page = self._pages.pop(sym, None)
        if page is None:
            return {"symbol": sym, "closed": False, "reason": "not_open"}
        if not page.is_closed():
            await page.close()
        self.state.tabs.pop(sym, None)
        return {"symbol": sym, "closed": True}

    async def list_tabs(self) -> list[dict[str, Any]]:
        tabs: list[dict[str, Any]] = []
        for sym, page in list(self._pages.items()):
            closed = page.is_closed()
            tabs.append(
                {
                    "symbol": sym,
                    "url": None if closed else page.url,
                    "title": None if closed else await page.title(),
                    "closed": closed,
                }
            )
        return tabs

    def _pick_page(self, symbol: str | None = None) -> tuple[str, Any]:
        if not self.is_running:
            raise RuntimeError("Headless browser is not started yet.")
        if symbol:
            sym = normalize_symbol(symbol)
            page = self._pages.get(sym)
            if page and not page.is_closed():
                return sym, page
            raise RuntimeError(f"No open tab for symbol {sym}. Call open_symbol_tab({sym!r}) first.")
        for sym, page in self._pages.items():
            if not page.is_closed():
                return sym, page
        raise RuntimeError("No open Vest tabs in headless browser.")

    async def get_dom_snapshot(self, symbol: str | None = None) -> dict[str, Any]:
        _sym, page = self._pick_page(symbol)
        return await page.evaluate(
            _SNAPSHOT_JS,
            {
                "authorizedId": self.config.authorized_account_id,
                "authorizedName": self.config.authorized_account_name,
            },
        )

    async def place_limit_order(
        self,
        symbol: str,
        side: str,
        size: float,
        price: float,
        reduce_only: bool = False,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        err = validate_order_request(side, size, price, reduce_only, self.config.max_order_notional_usd)
        if err:
            return {"error": err}

        sym = normalize_symbol(symbol)
        if sym not in self._pages or self._pages[sym].is_closed():
            await self.open_symbol(sym)
            await asyncio.sleep(1.0)

        snap = await self.get_dom_snapshot(sym)
        lock_err = verify_account_lock(
            snap.get("activeAccount"),
            self.config.authorized_account_id,
            self.config.authorized_account_name,
        )
        if lock_err:
            return {"error": lock_err, "activeAccount": snap.get("activeAccount")}

        _sym, page = self._pick_page(sym)
        result = await page.evaluate(
            _PLACE_ORDER_JS,
            {
                "symbol": sym,
                "side": side.strip().lower(),
                "price": price,
                "size": size,
                "reduceOnly": reduce_only,
                "dryRun": dry_run,
                "authorizedName": self.config.authorized_account_name,
            },
        )
        result["account"] = snap.get("activeAccount")
        return result

    async def cancel_order(
        self,
        symbol: str | None = None,
        order_id_prefix: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        sym_arg = normalize_symbol(symbol) if symbol else None
        target_key, page = self._pick_page(sym_arg if (sym_arg and sym_arg in self._pages) else None)
        snap = await self.get_dom_snapshot(target_key)
        lock_err = verify_account_lock(
            snap.get("activeAccount"),
            self.config.authorized_account_id,
            self.config.authorized_account_name,
        )
        if lock_err:
            return {"error": lock_err, "activeAccount": snap.get("activeAccount")}

        symbol_filter = sym_arg.split("-", 1)[0] if sym_arg else None
        result = await page.evaluate(
            _CANCEL_ORDER_JS,
            {
                "symbolFilter": symbol_filter,
                "orderIdPrefix": order_id_prefix,
                "dryRun": dry_run,
                "authorizedName": self.config.authorized_account_name,
            },
        )
        result["account"] = snap.get("activeAccount")
        return result

    async def login_interactive(self) -> None:
        """Open a visible Chromium window backed by profile_dir so the user can sign in once."""
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            raise RuntimeError(
                "No DISPLAY or WAYLAND_DISPLAY found on this Linux server. Either forward X11 (`ssh -X`), "
                "or sign in on your desktop, run `cli.py export-session`, copy session.json to the server, "
                "and run `cli.py import-session`."
            )
        from playwright.async_api import async_playwright

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(**self._launch_kwargs(False))
        closed_evt = asyncio.Event()
        ctx.on("close", lambda _c: closed_evt.set())
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto(f"{self.config.base_url}/trade/{self.config.symbols[0]}", wait_until="domcontentloaded")
        print(f"Browser open using profile: {self.config.profile_dir}")
        print("Sign in to Vest Markets (and switch to your authorized account), then close the browser window to save and exit.")
        try:
            await closed_evt.wait()
        finally:
            try:
                await ctx.close()
            except Exception:
                pass
            await pw.stop()

    async def export_session(self, output_path: Path) -> dict[str, Any]:
        """Export cookies + localStorage from profile_dir into portable Playwright storage_state JSON."""
        from playwright.async_api import async_playwright

        if not self.config.profile_dir.exists():
            raise RuntimeError(f"Profile directory does not exist: {self.config.profile_dir}. Run `login` first.")

        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(**self._launch_kwargs(True))
        try:
            state = await ctx.storage_state()
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
            os.chmod(output_path, 0o600)
            return {
                "path": str(output_path),
                "cookies": len(state.get("cookies", [])),
                "origins": len(state.get("origins", [])),
            }
        finally:
            await ctx.close()
            await pw.stop()

    async def login_with_wallet(self, timeout_s: float = 45.0) -> dict[str, Any]:
        """Authenticate headlessly using VEST_WALLET_PRIVATE_KEY via injected EIP-1193/EIP-6963."""
        if not self.config.has_wallet_credentials():
            raise RuntimeError(
                "VEST_WALLET_PRIVATE_KEY is not set. Add VEST_WALLET_ADDRESS and VEST_WALLET_PRIVATE_KEY "
                "to headless-implementation/.env first."
            )
        from playwright.async_api import async_playwright

        signer = WalletSigner(
            self.config.wallet_private_key or "",
            address=self.config.wallet_address,
            chain_id=self.config.chain_id,
        )
        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(**self._launch_kwargs(self.config.headless))
        await attach_wallet_provider(ctx, signer)

        auth_ok = False
        clicked_buttons: list[str] = []

        def on_res(res: Any) -> None:
            nonlocal auth_ok
            if "/v3/accounts" in (res.url or "") and res.status == 200:
                auth_ok = True

        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.on("response", on_res)
            await page.goto(f"{self.config.base_url}/trade/{self.config.symbols[0]}", wait_until="domcontentloaded", timeout=30000)

            deadline = asyncio.get_running_loop().time() + timeout_s
            button_patterns = [
                r"^(connect(\s+wallet)?|sign\s+in|log\s+in)$",
                r"^(vest\s+headless\s+wallet|browser\s+wallet|injected|metamask)$",
                r"^(sign(\s+message)?|verify|continue|approve)$",
            ]
            while asyncio.get_running_loop().time() < deadline and not auth_ok:
                for pat in button_patterns:
                    clicked = await page.evaluate(
                        """(pattern) => {
                            const re = new RegExp(pattern, 'i');
                            const btns = Array.from(document.querySelectorAll('button, [role="button"]'))
                              .filter((b) => b.offsetParent !== null && !b.disabled && re.test((b.innerText || '').trim()));
                            if (!btns.length) return null;
                            btns[0].click();
                            return (btns[0].innerText || '').trim();
                        }""",
                        pat,
                    )
                    if clicked:
                        clicked_buttons.append(clicked)
                        await asyncio.sleep(1.0)
                        if auth_ok:
                            break
                await asyncio.sleep(1.0)

            return {
                "address": signer.address,
                "authenticated": auth_ok,
                "signatures_signed": signer.signatures_signed,
                "buttons_clicked": clicked_buttons,
                "profile_dir": str(self.config.profile_dir),
            }
        finally:
            await ctx.close()
            await pw.stop()

    async def import_session(self, input_path: Path) -> dict[str, Any]:
        """Import a portable storage_state JSON file into this host's persistent Chromium profile."""
        from playwright.async_api import async_playwright

        if not input_path.exists():
            raise RuntimeError(f"Session file not found: {input_path}")
        state = json.loads(input_path.read_text(encoding="utf-8"))
        cookies = state.get("cookies") or []
        origins = state.get("origins") or []

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(**self._launch_kwargs(True))
        imported_origins = 0
        try:
            if cookies:
                await ctx.add_cookies(cookies)
            for origin_entry in origins:
                origin_url = origin_entry.get("origin")
                items = origin_entry.get("localStorage") or []
                if not origin_url or not items:
                    continue
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(origin_url, wait_until="domcontentloaded", timeout=30000)
                await page.evaluate(
                    "(entries) => { for (const { name, value } of entries) localStorage.setItem(name, value); }",
                    items,
                )
                imported_origins += 1
            return {
                "profile_dir": str(self.config.profile_dir),
                "cookies_imported": len(cookies),
                "origins_imported": imported_origins,
            }
        finally:
            await ctx.close()
            await pw.stop()

    async def login_with_wallet(self, timeout_s: float = 45.0) -> dict[str, Any]:
        """Authenticate headlessly using VEST_WALLET_PRIVATE_KEY via injected EIP-1193/EIP-6963."""
        if not self.config.has_wallet_credentials():
            raise RuntimeError(
                "VEST_WALLET_PRIVATE_KEY is not set. Add VEST_WALLET_ADDRESS and VEST_WALLET_PRIVATE_KEY "
                "to headless-implementation/.env first."
            )
        from playwright.async_api import async_playwright

        signer = WalletSigner(
            self.config.wallet_private_key or "",
            address=self.config.wallet_address,
            chain_id=self.config.chain_id,
        )
        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        pw = await async_playwright().start()
        ctx = await pw.chromium.launch_persistent_context(**self._launch_kwargs(self.config.headless))
        await attach_wallet_provider(ctx, signer)

        auth_ok = False
        clicked_buttons: list[str] = []

        def on_res(res: Any) -> None:
            nonlocal auth_ok
            if "/v3/accounts" in (res.url or "") and res.status == 200:
                auth_ok = True

        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            page.on("response", on_res)
            await page.goto(f"{self.config.base_url}/trade/{self.config.symbols[0]}", wait_until="domcontentloaded", timeout=30000)

            deadline = asyncio.get_running_loop().time() + timeout_s
            button_patterns = [
                r"^(connect(\s+wallet)?|sign\s+in|log\s+in)$",
                r"^(vest\s+headless\s+wallet|browser\s+wallet|injected|metamask)$",
                r"^(sign(\s+message)?|verify|continue|approve)$",
            ]
            while asyncio.get_running_loop().time() < deadline and not auth_ok:
                for pat in button_patterns:
                    clicked = await page.evaluate(
                        """(pattern) => {
                            const re = new RegExp(pattern, 'i');
                            const btns = Array.from(document.querySelectorAll('button, [role="button"]'))
                              .filter((b) => b.offsetParent !== null && !b.disabled && re.test((b.innerText || '').trim()));
                            if (!btns.length) return null;
                            btns[0].click();
                            return (btns[0].innerText || '').trim();
                        }""",
                        pat,
                    )
                    if clicked:
                        clicked_buttons.append(clicked)
                        await asyncio.sleep(1.0)
                        if auth_ok:
                            break
                await asyncio.sleep(1.0)

            return {
                "address": signer.address,
                "authenticated": auth_ok,
                "signatures_signed": signer.signatures_signed,
                "buttons_clicked": clicked_buttons,
                "profile_dir": str(self.config.profile_dir),
            }
        finally:
            await ctx.close()
            await pw.stop()

    async def stop(self) -> None:
        self._started = False
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._pages.clear()
        self._hooked_pages.clear()
