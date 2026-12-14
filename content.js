(() => {
  const AUTHORIZED_ACCOUNT_ID = "00000000-0000-0000-0000-000000000000";
  const AUTHORIZED_ACCOUNT_NAME = "YOUR_ACCOUNT_NAME";

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function textOf(el) {
    return el ? el.innerText.replace(/\s+/g, " ").trim() : null;
  }

  function findLabelValue(root, label) {
    if (!root) return null;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      if (node.textContent.trim().toLowerCase() === label.toLowerCase()) {
        const parent = node.parentElement?.parentElement;
        if (parent) {
          const parts = parent.innerText.split(/\n+/).map((s) => s.trim()).filter(Boolean);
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
    if (headerText.includes(AUTHORIZED_ACCOUNT_NAME)) {
      displayedName = AUTHORIZED_ACCOUNT_NAME;
    } else {
      const m = headerText.match(/(EVAL\s*\d+|Account\s+\d+|Primary\s+Account)/i);
      if (m) displayedName = m[1];
    }

    let storedAccountId = null;
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i) || "";
        const v = localStorage.getItem(k) || "";
        if (v.includes(AUTHORIZED_ACCOUNT_ID) && /account|selected|active/i.test(k + v)) {
          storedAccountId = AUTHORIZED_ACCOUNT_ID;
          break;
        }
        const uuidMatch = v.match(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i);
        if (uuidMatch && /active.*account|selected.*account|current.*account/i.test(k)) {
          storedAccountId = uuidMatch[0];
        }
      }
    } catch (_err) {
      /* ignore storage errors */
    }

    const authorized =
      displayedName === AUTHORIZED_ACCOUNT_NAME &&
      (!storedAccountId || storedAccountId === AUTHORIZED_ACCOUNT_ID);

    return {
      displayedName,
      storedAccountId,
      authorizedAccountId: AUTHORIZED_ACCOUNT_ID,
      authorizedAccountName: AUTHORIZED_ACCOUNT_NAME,
      isAuthorized: authorized,
    };
  }

  function assertAuthorized() {
    const acct = detectActiveAccount();
    if (!acct.isAuthorized) {
      throw new Error(
        `Account lock blocked execution: displayed=${acct.displayedName}, expected=${AUTHORIZED_ACCOUNT_NAME} (${AUTHORIZED_ACCOUNT_ID}).`
      );
    }
    return acct;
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
    const tables = Array.from(root.querySelectorAll("table, [role='table']"));
    const out = [];
    for (const tbl of tables) {
      if (tbl.offsetParent === null) continue;
      const headerEls = Array.from(tbl.querySelectorAll("thead th, [role='columnheader']"));
      const headers = headerEls.map((h) => textOf(h) || "").filter(Boolean);
      const rows = parseTableRows(tbl);
      if (!rows.length) continue;
      const objects =
        headers.length > 0
          ? rows.map((row) => {
              const obj = {};
              if (row.length === headers.length) {
                headers.forEach((h, idx) => {
                  obj[h] = row[idx];
                });
              } else {
                row.forEach((val, idx) => {
                  obj[headers[idx] || `col_${idx}`] = val;
                });
              }
              return obj;
            })
          : [];
      out.push({ headers, rows, objects });
    }
    return out;
  }

  function readPassiveOrderForm(pathname) {
    if (!/\/trade\//i.test(pathname || "")) return null;
    const inputs = Array.from(document.querySelectorAll("input")).filter(
      (el) =>
        el.offsetParent !== null &&
        !["checkbox", "radio", "range", "hidden", "search"].includes(el.type) &&
        !el.closest("header, nav, table")
    );
    const ownLabel = (el) => {
      const box = el.closest("label") || el.parentElement;
      return [el.placeholder, el.name, el.id, el.ariaLabel, box?.innerText]
        .filter(Boolean)
        .join(" ")
        .replace(/\s+/g, " ")
        .trim();
    };
    const isActiveBtn = (b) =>
      b.getAttribute("aria-selected") === "true" ||
      b.getAttribute("data-state") === "active" ||
      b.getAttribute("aria-pressed") === "true";

    const visibleBtns = Array.from(document.querySelectorAll("button, [role='tab']")).filter(
      (b) => b.offsetParent !== null && !b.closest("header, nav, table")
    );
    const activeOrderType =
      visibleBtns.find((b) => isActiveBtn(b) && /^(limit|market|stop|trigger|twap)/i.test((b.innerText || "").trim()))?.innerText?.trim() || null;
    const activeSide =
      visibleBtns.find((b) => isActiveBtn(b) && /^(buy|sell|long|short|buy\s*\/\s*long|sell\s*\/\s*short)$/i.test((b.innerText || "").trim()))?.innerText?.trim() || null;
    const leverageText =
      visibleBtns.find((b) => /^\d+(?:\.\d+)?x$/i.test((b.innerText || "").trim()))?.innerText?.trim() || null;

    return {
      orderType: activeOrderType,
      side: activeSide,
      leverage: leverageText,
      inputs: inputs.slice(0, 6).map((i) => ({
        label: ownLabel(i).slice(0, 60),
        value: i.value,
      })),
      available: findLabelValue(document.body, "Available"),
      margin: findLabelValue(document.body, "Margin"),
      estLiqPrice: findLabelValue(document.body, "Est. Liq. Price"),
    };
  }

  function getSnapshot() {
    const healthEl = document.querySelector("#account-health");
    const bodyText = document.body?.innerText || "";
    const pathname = window.location.pathname || "";
    const symMatch = pathname.match(/\/trade\/([^/?#]+)/i);

    const drawdownMatch = bodyText.match(/Max\.\s*Drawdown\s*Left:\s*(\$[\d,.-]+)/i);
    const leverageMatch = bodyText.match(/Leverage:\s*([\d.]+x)/i);
    const pnlMatch = bodyText.match(/Unr\.\s*PnL:\s*([+-]?\$[\d,.-]+)/i);
    const inPosMatch = bodyText.match(/In\s*Positions:\s*(\$[\d,.-]+)/i);
    const inOrdMatch = bodyText.match(/In\s*Orders:\s*(\$[\d,.-]+)/i);

    const tabs = Array.from(document.querySelectorAll("[role='tab']"))
      .filter((el) => el.offsetParent !== null)
      .slice(0, 30)
      .map((el) => ({
        text: textOf(el),
        active:
          el.getAttribute("aria-selected") === "true" ||
          el.getAttribute("data-state") === "active",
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
        accountHealth: findLabelValue(healthEl, "Account Health") || healthEl?.innerText.match(/(\d+%)/)?.[1] || null,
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
      orderForm: readPassiveOrderForm(pathname),
      tableRows: parseTableRows(document.body),
      tables: parseStructuredTables(document.body),
    };
  }

  function setReactInput(input, value) {
    input.focus();
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
    if (setter) setter.call(input, String(value));
    else input.value = String(value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function clickButtonByText(root, regex, pickLast = false) {
    const btns = Array.from((root || document).querySelectorAll("button, [role='tab']")).filter(
      (b) => b.offsetParent !== null && !b.disabled && regex.test((b.innerText || "").trim())
    );
    if (!btns.length) return null;
    const btn = pickLast ? btns[btns.length - 1] : btns[0];
    const evOpts = { bubbles: true, cancelable: true, view: window, button: 0 };
    btn.dispatchEvent(new PointerEvent("pointerdown", evOpts));
    btn.dispatchEvent(new MouseEvent("mousedown", evOpts));
    btn.dispatchEvent(new PointerEvent("pointerup", evOpts));
    btn.dispatchEvent(new MouseEvent("mouseup", evOpts));
    btn.click();
    return (btn.innerText || "").trim();
  }

  function findSubmitButton(formRoot, side) {
    const scope = formRoot || document;
    const oppositeRe = side === "buy" ? /\b(sell|short)\b/i : /\b(buy|long)\b/i;
    const sideRe = side === "buy"
      ? /^(buy|long|place\s*(buy|long|order)|submit)/i
      : /^(sell|short|place\s*(sell|short|order)|submit)/i;
    const isUsableSubmit = (b) =>
      b.offsetParent !== null &&
      !b.disabled &&
      b.getAttribute("role") !== "tab" &&
      !b.closest("table, thead, tbody, nav, header") &&
      !oppositeRe.test((b.innerText || "").trim());

    const submitBtns = Array.from(scope.querySelectorAll("button[type='submit']")).filter(isUsableSubmit);
    const matchingSubmitBtns = submitBtns.filter((b) => sideRe.test((b.innerText || "").trim()));
    if (matchingSubmitBtns.length) return matchingSubmitBtns[matchingSubmitBtns.length - 1];
    if (submitBtns.length) return submitBtns[submitBtns.length - 1];

    // Search inside formRoot first, then fall back to document (excluding table rows & nav)
    for (const root of [scope, document]) {
      const candidates = Array.from(root.querySelectorAll("button")).filter(
        (b) => isUsableSubmit(b) && sideRe.test((b.innerText || "").trim())
      );
      if (candidates.length) return candidates[candidates.length - 1];
    }
    return null;
  }

  async function placeLimitOrder(params) {
    const acct = assertAuthorized();

    const symbol = String(params.symbol || "").toUpperCase();
    const baseTicker = symbol.split("-")[0];
    const upperHref = window.location.href.toUpperCase();
    const matchesSymbolUrl =
      symbol &&
      (upperHref.includes(`/TRADE/${symbol}`) ||
        (baseTicker && upperHref.includes(`/TRADE/${baseTicker}-PERP`)));
    if (!matchesSymbolUrl) {
      throw new Error(`Open https://next.vestmarkets.com/trade/${symbol} first (current URL: ${window.location.href}).`);
    }

    const side = String(params.side || "").toLowerCase();
    if (side !== "buy" && side !== "sell") throw new Error("side must be 'buy' or 'sell'.");
    const price = Number(params.price);
    const size = Number(params.size);
    if (!(price > 0) || !(size > 0)) throw new Error("price and size must be positive numbers.");

    // Select Limit tab and side toggle
    clickButtonByText(document, /^limit$/i);
    await sleep(120);
    clickButtonByText(document, side === "buy" ? /^(buy|long|buy\s*\/\s*long)$/i : /^(sell|short|sell\s*\/\s*short)$/i);

    const ownLabel = (el) => {
      const box = el.closest("label") || el.parentElement;
      return [el.placeholder, el.name, el.id, el.ariaLabel, box?.innerText]
        .filter(Boolean)
        .join(" ")
        .replace(/\s+/g, " ")
        .trim();
    };

    const getVisibleInputs = () =>
      Array.from(document.querySelectorAll("input")).filter(
        (el) =>
          el.offsetParent !== null &&
          !["checkbox", "radio", "range", "hidden", "search"].includes(el.type) &&
          !el.closest("header, nav, table")
      );

    // Poll up to 1500ms for Limit tab's Price and Amount/Size inputs to mount
    let inputs = [];
    let priceInput = null;
    let sizeInput = null;
    let lastLimitClick = Date.now();
    const deadline = Date.now() + 1500;
    while (Date.now() < deadline) {
      inputs = getVisibleInputs();
      priceInput = inputs.find((i) => i.name === "price" || /\bprice\b/i.test(ownLabel(i)));
      sizeInput = inputs.find(
        (i) =>
          i !== priceInput &&
          /\b(amount|size|qty|quantity)\b/i.test(ownLabel(i)) &&
          !/^\s*%\s*$/.test(ownLabel(i))
      );
      if (priceInput && sizeInput && priceInput !== sizeInput) break;
      if (!priceInput && Date.now() - lastLimitClick >= 250) {
        clickButtonByText(document, /^limit$/i);
        lastLimitClick = Date.now();
      }
      await sleep(50);
    }

    if (!priceInput || !sizeInput || priceInput === sizeInput) {
      const diag = inputs.map((i) => ({ type: i.type, name: i.name, ph: i.placeholder, val: i.value, lbl: ownLabel(i).slice(0, 60) }));
      throw new Error("Could not locate distinct Price and Amount/Size inputs. Seen inputs: " + JSON.stringify(diag));
    }

    // Attempt to switch size unit mode from USD to base ticker (e.g. NBIS), then verify actual unit
    const sizeRow = sizeInput.closest("div")?.parentElement || sizeInput.parentElement;
    const unitBtn = Array.from((sizeRow || document).querySelectorAll("button, [role='button']")).find((b) =>
      new RegExp(`^(USD|${baseTicker})$`, "i").test((b.innerText || "").trim())
    );
    if (unitBtn && /^USD$/i.test((unitBtn.innerText || "").trim())) {
      unitBtn.click();
      await sleep(120);
      clickButtonByText(document, new RegExp(`^${baseTicker}$`, "i"));
      await sleep(120);
    }

    const isUsdMode = /\bUSD\b/i.test(ownLabel(sizeInput));
    const sizeUnit = isUsdMode ? "USD" : baseTicker;
    const sizeValueToFill = isUsdMode ? Number((price * size).toFixed(2)) : size;

    const orderForm = priceInput.closest("form") || sizeInput.closest("form") || priceInput.parentElement?.parentElement?.parentElement?.parentElement;

    // Click side toggle again after Limit inputs finish mounting so Radix tabs/toggles stay synced
    const sideToggleRe = side === "buy" ? /^(buy|long|buy\s*\/\s*long)$/i : /^(sell|short|sell\s*\/\s*short)$/i;
    if (!clickButtonByText(orderForm || document, sideToggleRe) && orderForm) {
      clickButtonByText(document, sideToggleRe);
    }
    await sleep(120);

    setReactInput(priceInput, price);
    setReactInput(sizeInput, sizeValueToFill);
    await sleep(150);

    // Toggle Reduce Only checkbox if present
    const reduceCb = Array.from(document.querySelectorAll("input[type='checkbox']")).find((cb) =>
      /reduce/i.test(cb.closest("label")?.innerText || cb.parentElement?.innerText || "")
    );
    if (reduceCb && Boolean(reduceCb.checked) !== Boolean(params.reduceOnly)) {
      reduceCb.click();
      await sleep(100);
    }

    const submitBtn = findSubmitButton(orderForm, side);

    const summary = {
      account: acct,
      symbol,
      side,
      price,
      size,
      sizeUnit,
      filledPrice: priceInput.value,
      filledSize: sizeInput.value,
      notionalUsd: Number((price * size).toFixed(2)),
      reduceOnly: reduceCb ? Boolean(reduceCb.checked) : Boolean(params.reduceOnly),
      submitButtonText: submitBtn ? textOf(submitBtn) : null,
      dryRun: Boolean(params.dryRun),
    };

    const oppositeRe = side === "buy" ? /\b(sell|short)\b/i : /\b(buy|long)\b/i;
    const submitBtnText = submitBtn ? textOf(submitBtn) : "";
    if (!submitBtn || oppositeRe.test(submitBtnText)) {
      throw new Error(`Submit button side mismatch: expected ${side}, found "${submitBtnText || "none"}".`);
    }

    if (params.dryRun) {
      return { ...summary, status: "dry_run_filled_form_only" };
    }

    submitBtn.click();
    await sleep(250);

    // Handle optional confirmation dialog if Vest displays one
    const confirmClicked = clickButtonByText(document, /^confirm(\s+order)?$/i, true);
    return {
      ...summary,
      status: "submitted",
      buttonClicked: textOf(submitBtn),
      confirmDialogClicked: confirmClicked,
    };
  }

  async function cancelOrder(params) {
    const acct = assertAuthorized();
    const orderIdPrefix = params.orderIdPrefix ? String(params.orderIdPrefix).toLowerCase() : null;
    const symbolFilter = params.symbol ? String(params.symbol).toUpperCase().split("-")[0] : null;

    // Switch to Open Orders tab
    clickButtonByText(document, /^open\s+orders/i);
    await sleep(250);

    const rows = Array.from(document.querySelectorAll("tbody tr, [role='row']")).filter((row) => {
      const cells = row.querySelectorAll("td, [role='cell']");
      return cells.length >= 2 && row.offsetParent !== null;
    });

    const hasAccountColumn = rows.some((r) => /\b(EVAL\s*\d+|Account\s+\d+|Primary\s+Account)\b/i.test(textOf(r) || ""));
    const matches = rows.filter((row) => {
      const txt = textOf(row) || "";
      if (hasAccountColumn && !txt.toUpperCase().includes(AUTHORIZED_ACCOUNT_NAME.toUpperCase())) return false;
      if (orderIdPrefix && !txt.toLowerCase().includes(orderIdPrefix)) return false;
      if (symbolFilter && !txt.toUpperCase().includes(symbolFilter)) return false;
      return true;
    });

    if (!matches.length) {
      return {
        account: acct,
        status: "no_matching_open_order",
        openOrderRowsSeen: rows.map((r) => textOf(r)),
      };
    }

    const targetRow = matches[0];
    const cancelBtn = Array.from(targetRow.querySelectorAll("button")).find(
      (b) => b.offsetParent !== null && !b.disabled && /cancel|×|✕|close/i.test((b.innerText || b.ariaLabel || "").trim())
    );

    const result = {
      account: acct,
      matchedRow: textOf(targetRow),
      cancelButtonText: cancelBtn ? textOf(cancelBtn) || cancelBtn.ariaLabel || "icon" : null,
      dryRun: Boolean(params.dryRun),
    };

    if (params.dryRun) {
      return { ...result, status: "dry_run_matched_order" };
    }
    if (!cancelBtn) {
      throw new Error("Found matching Open Order row, but could not locate its Cancel button.");
    }
    cancelBtn.click();
    await sleep(250);
    return { ...result, status: "cancel_clicked" };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === "GET_SNAPSHOT") {
      try {
        sendResponse({ ok: true, data: getSnapshot() });
      } catch (err) {
        sendResponse({ ok: false, error: String(err) });
      }
      return true;
    }
    if (msg?.type === "PLACE_LIMIT_ORDER") {
      placeLimitOrder(msg.params || {})
        .then((data) => sendResponse({ ok: true, data }))
        .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
      return true;
    }
    if (msg?.type === "CANCEL_ORDER") {
      cancelOrder(msg.params || {})
        .then((data) => sendResponse({ ok: true, data }))
        .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
      return true;
    }
    if (msg?.type === "SELECT_TAB") {
      try {
        const acct = assertAuthorized();
        const name = String(msg.name || "").trim();
        const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        const clicked = clickButtonByText(document, new RegExp(`^${escaped}(\\s*\\(\\d+\\))?$`, "i"));
        sendResponse({ ok: true, data: { account: acct, clicked, url: window.location.href } });
      } catch (err) {
        sendResponse({ ok: false, error: String(err?.message || err) });
      }
      return true;
    }
    return false;
  });
})();
