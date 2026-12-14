// Connects the extension to the local MCP bridge (e.g. examples/vest-mcp-bridge/server.py) and
// routes its requests to the content script running in the Vest tab.

const BRIDGE_URL = "ws://127.0.0.1:8765";
const VEST_TABS = "https://next.vestmarkets.com/*";

let ws = null;
let keepAlive = null;

const WS_CHANNEL_FIELDS = ["channel", "stream", "topic", "e", "event", "type", "method"];
const MAX_REST_CACHE = 250;
const MAX_PENDING_REPLAY = 200;

const cache = {
  tabs: {},
  sockets: {},
  wsLatest: {},
  restByKey: {},
  sseLatest: {},
  subscriptions: [],
  heartbeats: 0,
  pendingReplay: [],
};

function wsChannelOf(data) {
  if (!data || typeof data !== "object") return "unknown";
  for (const field of WS_CHANNEL_FIELDS) {
    if (typeof data[field] === "string" && data[field]) return data[field];
  }
  if (data.data && typeof data.data === "object") {
    for (const field of WS_CHANNEL_FIELDS) {
      if (typeof data.data[field] === "string" && data.data[field]) return data.data[field];
    }
  }
  return "unknown";
}

function canonicalRestKey(rawUrl) {
  try {
    const parsed = new URL(rawUrl, "https://next.vestmarkets.com");
    const entries = Array.from(parsed.searchParams.entries()).sort((a, b) =>
      a[0] === b[0] ? a[1].localeCompare(b[1]) : a[0].localeCompare(b[0])
    );
    const query = entries.map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join("&");
    return {
      key: query ? `${parsed.pathname}?${query}` : parsed.pathname,
      path: parsed.pathname,
      query,
    };
  } catch (_err) {
    return { key: String(rawUrl), path: String(rawUrl), query: "" };
  }
}

function updateCache(tabId, tabUrl, items) {
  if (tabId != null) {
    cache.tabs[tabId] = { tabId, url: tabUrl || cache.tabs[tabId]?.url || null, lastSeen: Date.now() };
  }
  for (const item of items) {
    if (!item || typeof item !== "object") continue;
    if (item.kind === "ws_heartbeat") {
      cache.heartbeats += 1;
      continue;
    }
    if (item.kind === "ws_lifecycle") {
      const sk = `${item.socket || "public"}:${item.url || ""}`;
      cache.sockets[sk] = { socket: item.socket, url: item.url, state: item.event, code: item.code, ts: item.ts };
      continue;
    }
    if (item.kind === "ws") {
      const data = item.data;
      if (data && typeof data === "object" && (data.data === "pong" || (data.result === null && "id" in data && Object.keys(data).length <= 2))) {
        cache.heartbeats += 1;
        continue;
      }
      const channel = wsChannelOf(data);
      cache.wsLatest[channel] = { channel, socket: item.socket, ts: item.ts, data };
      continue;
    }
    if (item.kind === "ws_sub") {
      cache.subscriptions.push(item);
      if (cache.subscriptions.length > 50) cache.subscriptions = cache.subscriptions.slice(-50);
      continue;
    }
    if (item.kind === "rest") {
      const { key, path, query } = canonicalRestKey(item.url || "");
      cache.restByKey[key] = {
        key,
        path,
        query,
        method: item.method || "GET",
        url: item.url,
        status: item.status,
        ts: item.ts,
        body: item.body,
      };
      const keys = Object.keys(cache.restByKey);
      if (keys.length > MAX_REST_CACHE) {
        let oldestKey = keys[0];
        let oldestTs = cache.restByKey[oldestKey]?.ts ?? Infinity;
        for (const k of keys) {
          const ts = cache.restByKey[k]?.ts ?? 0;
          if (ts < oldestTs) {
            oldestTs = ts;
            oldestKey = k;
          }
        }
        delete cache.restByKey[oldestKey];
      }
      continue;
    }
    if (item.kind === "sse") {
      cache.sseLatest[item.url || "sse"] = { url: item.url, ts: item.ts, data: item.data };
    }
  }
}

function replayCacheToBridge(socket = ws) {
  if (!socket || socket.readyState !== WebSocket.OPEN) return;
  const replayItems = [];
  for (const s of Object.values(cache.sockets)) {
    replayItems.push({ kind: "ws_lifecycle", event: s.state, code: s.code, socket: s.socket, url: s.url, ts: s.ts });
  }
  for (const r of Object.values(cache.restByKey)) {
    replayItems.push({ kind: "rest", method: r.method, url: r.url, status: r.status, ts: r.ts, body: r.body });
  }
  for (const w of Object.values(cache.wsLatest)) {
    replayItems.push({ kind: "ws", socket: w.socket, ts: w.ts, data: w.data });
  }
  for (const s of Object.values(cache.sseLatest)) {
    replayItems.push({ kind: "sse", url: s.url, ts: s.ts, data: s.data });
  }
  if (cache.pendingReplay.length) {
    replayItems.push(...cache.pendingReplay);
    cache.pendingReplay = [];
  }
  if (!replayItems.length) return;

  const activeTab = Object.values(cache.tabs).sort((a, b) => (b.lastSeen || 0) - (a.lastSeen || 0))[0] || {};
  for (let i = 0; i < replayItems.length; i += 50) {
    if (socket.readyState !== WebSocket.OPEN) return;
    const chunk = replayItems.slice(i, i + 50);
    socket.send(JSON.stringify({ type: "feed", tabId: activeTab.tabId, url: activeTab.url, items: chunk }));
  }
}

function connect() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  let socket;
  try {
    socket = new WebSocket(BRIDGE_URL);
  } catch (_err) {
    return; // the alarm below retries
  }
  ws = socket;

  socket.onopen = () => {
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) return;
    socket.send(JSON.stringify({ type: "hello", info: { version: chrome.runtime.getManifest().version } }));
    replayCacheToBridge(socket);
    // Traffic every 20s keeps the MV3 service worker alive while connected.
    clearInterval(keepAlive);
    keepAlive = setInterval(() => {
      if (ws === socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ping" }));
      }
    }, 20000);
  };

  socket.onmessage = async (event) => {
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch (_err) {
      return;
    }
    if (!msg?.id) return;
    let reply;
    try {
      reply = { id: msg.id, ok: true, data: await handle(msg.cmd, msg.params || {}) };
    } catch (err) {
      reply = { id: msg.id, ok: false, error: String(err?.message || err) };
    }
    if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(reply));
  };

  socket.onclose = () => {
    if (ws !== socket) return;
    clearInterval(keepAlive);
    keepAlive = null;
    ws = null;
  };
  socket.onerror = () => socket.close();
}

async function findVestTab(tabId) {
  if (tabId) return chrome.tabs.get(tabId);
  const tabs = await chrome.tabs.query({ url: VEST_TABS });
  if (!tabs.length) throw new Error("No next.vestmarkets.com tab is open.");
  return tabs.find((t) => t.active) || tabs[0];
}

function askContentScript(tabId, message) {
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tabId, message, (res) => {
      if (chrome.runtime.lastError) return reject(new Error(chrome.runtime.lastError.message));
      if (!res?.ok) return reject(new Error(res?.error || "No response from page"));
      resolve(res.data);
    });
  });
}

async function findAuthorizedTab(tabId, symbol) {
  if (tabId) return chrome.tabs.get(tabId);
  const tabs = await chrome.tabs.query({ url: VEST_TABS });
  if (!tabs.length) throw new Error("No next.vestmarkets.com tab is open.");
  const wantPath = symbol ? `/trade/${String(symbol).toUpperCase()}` : null;
  const authorized = [];
  for (const t of tabs) {
    try {
      const snap = await askContentScript(t.id, { type: "GET_SNAPSHOT" });
      if (snap?.activeAccount?.isAuthorized) authorized.push(t);
    } catch (_err) {
      /* tab not ready */
    }
  }
  if (!authorized.length) {
    throw new Error("No open Vest tab is switched to the configured authorized account.");
  }
  if (wantPath) {
    const exact = authorized.find((t) => (t.url || "").toUpperCase().includes(wantPath));
    if (exact) return exact;
  }
  return authorized.find((t) => t.active) || authorized[0];
}

function waitForTabComplete(tabId, timeoutMs = 15000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(onUpdated);
      reject(new Error("Timed out waiting for Vest tab to finish loading."));
    }, timeoutMs);
    function onUpdated(id, info) {
      if (id === tabId && info.status === "complete") {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

async function handle(cmd, params) {
  switch (cmd) {
    case "list_tabs": {
      const tabs = await chrome.tabs.query({ url: VEST_TABS });
      return tabs.map((t) => ({ id: t.id, url: t.url, title: t.title, active: t.active }));
    }
    case "get_snapshot": {
      const tab = await findVestTab(params.tabId);
      try {
        return await askContentScript(tab.id, { type: "GET_SNAPSHOT" });
      } catch (_err) {
        // Tabs opened before the extension was (re)loaded have no content script yet.
        await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["content.js"] });
        return await askContentScript(tab.id, { type: "GET_SNAPSHOT" });
      }
    }
    case "place_limit_order": {
      const tab = await findAuthorizedTab(params.tabId, params.symbol);
      return await askContentScript(tab.id, { type: "PLACE_LIMIT_ORDER", params });
    }
    case "cancel_order": {
      const tab = await findAuthorizedTab(params.tabId, params.symbol);
      return await askContentScript(tab.id, { type: "CANCEL_ORDER", params });
    }
    case "navigate": {
      const tab = await findAuthorizedTab(params.tabId);
      const targetUrl = String(params.url || "");
      if (!targetUrl.startsWith("https://next.vestmarkets.com/")) {
        throw new Error("Navigation is restricted to https://next.vestmarkets.com/ URLs.");
      }
      if (tab.url !== targetUrl) {
        const done = waitForTabComplete(tab.id);
        await chrome.tabs.update(tab.id, { url: targetUrl });
        await done;
        await new Promise((r) => setTimeout(r, 400));
      }
      let tabResult = null;
      if (params.section) {
        tabResult = await askContentScript(tab.id, { type: "SELECT_TAB", name: params.section });
      }
      const updated = await chrome.tabs.get(tab.id);
      return { id: updated.id, url: updated.url, title: updated.title, section: tabResult };
    }
    default:
      throw new Error(`Unknown command: ${cmd}`);
  }
}

// Live feed: update in-extension compiled cache and forward batches to the bridge.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg?.type === "GET_COMPILED_STATE") {
    sendResponse({
      ok: true,
      data: {
        generatedAt: new Date().toISOString(),
        bridgeConnected: ws?.readyState === WebSocket.OPEN,
        tabs: cache.tabs,
        sockets: cache.sockets,
        heartbeats: cache.heartbeats,
        wsChannelCount: Object.keys(cache.wsLatest).length,
        restEndpointCount: Object.keys(cache.restByKey).length,
        wsLatest: cache.wsLatest,
        restByKey: cache.restByKey,
        sseLatest: cache.sseLatest,
        subscriptions: cache.subscriptions,
      },
    });
    return true;
  }
  if (msg?.type !== "VEST_FEED" || !Array.isArray(msg.items)) return;
  updateCache(sender.tab?.id, sender.tab?.url, msg.items);
  if (ws?.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "feed", tabId: sender.tab?.id, url: sender.tab?.url, items: msg.items }));
  } else {
    for (const item of msg.items) {
      if (item?.kind !== "ws_heartbeat") cache.pendingReplay.push(item);
    }
    if (cache.pendingReplay.length > MAX_PENDING_REPLAY) {
      cache.pendingReplay = cache.pendingReplay.slice(-MAX_PENDING_REPLAY);
    }
    connect();
  }
});

// Reconnect whenever the worker starts, and every 30s in case the bridge restarts.
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.alarms.create("bridge-reconnect", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "bridge-reconnect") connect();
});
connect();
