// Runs in the page's own JavaScript world (MAIN) at document_start, before Vest's app
// opens its sockets. It passively copies what the page already receives:
//   - WebSocket frames from *.vestmarkets.com (ticker, depth, trades, account_state, capital_account...)
//   - JSON responses from Vest's REST API (positions, orders, trade history...)
// Nothing is sent to Vest. Auth frames and token-like fields are never forwarded.
(() => {
  if (window.__vestBridgeHooked) return;
  window.__vestBridgeHooked = true;

  const TAG = "__vest_bridge_feed__";
  const SENSITIVE_KEY = /token|secret|signature|authorization|password|private.?key|api.?key/i;

  function redact(value, depth = 0) {
    if (depth > 12 || value === null || typeof value !== "object") return value;
    if (Array.isArray(value)) return value.map((v) => redact(v, depth + 1));
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      out[k] = SENSITIVE_KEY.test(k) ? "[redacted]" : redact(v, depth + 1);
    }
    return out;
  }

  function post(item) {
    try {
      window.postMessage({ [TAG]: true, item }, window.location.origin);
    } catch (_err) {
      /* ignore non-cloneable payloads */
    }
  }

  function isVest(url) {
    try {
      return new URL(url, window.location.href).hostname.endsWith("vestmarkets.com");
    } catch (_err) {
      return false;
    }
  }

  // ---- WebSocket ----
  const NativeWS = window.WebSocket;
  function HookedWebSocket(url, protocols) {
    const ws = protocols === undefined ? new NativeWS(url) : new NativeWS(url, protocols);
    const wsUrl = String(url);
    if (!isVest(wsUrl)) return ws;
    const socket = wsUrl.includes("/private") ? "private" : "public";

    ws.addEventListener("open", () => {
      post({ kind: "ws_lifecycle", event: "open", socket, url: wsUrl, ts: Date.now() });
    });

    ws.addEventListener("close", (event) => {
      post({ kind: "ws_lifecycle", event: "close", code: event.code, socket, url: wsUrl, ts: Date.now() });
    });

    ws.addEventListener("message", (event) => {
      if (typeof event.data !== "string") {
        post({ kind: "ws_binary", socket, ts: Date.now() });
        return;
      }
      let data;
      try {
        data = JSON.parse(event.data);
      } catch (_err) {
        return;
      }
      if (
        data &&
        typeof data === "object" &&
        (data.data === "pong" || (data.result === null && "id" in data && Object.keys(data).length <= 2))
      ) {
        post({ kind: "ws_heartbeat", socket, ts: Date.now() });
        return;
      }
      post({ kind: "ws", socket, ts: Date.now(), data: redact(data) });
    });

    // Record which channels the page subscribes to (never the AUTH frame).
    const nativeSend = ws.send.bind(ws);
    ws.send = (payload) => {
      try {
        const msg = typeof payload === "string" ? JSON.parse(payload) : null;
        if (msg && /SUBSCRIBE/i.test(String(msg.method || ""))) {
          post({ kind: "ws_sub", socket, ts: Date.now(), method: msg.method, params: msg.params });
        }
      } catch (_err) {
        /* not JSON */
      }
      return nativeSend(payload);
    };
    return ws;
  }
  HookedWebSocket.prototype = NativeWS.prototype;
  for (const k of ["CONNECTING", "OPEN", "CLOSING", "CLOSED"]) HookedWebSocket[k] = NativeWS[k];
  window.WebSocket = HookedWebSocket;

  // ---- REST (fetch + XHR) ----
  function captureRest(url, method, status, bodyText) {
    if (!isVest(url) || /\/auth\//.test(url)) return;
    let body;
    try {
      body = JSON.parse(bodyText);
    } catch (_err) {
      return;
    }
    post({ kind: "rest", ts: Date.now(), method, url, status, body: redact(body) });
  }

  const nativeFetch = window.fetch;
  window.fetch = async function (...args) {
    const res = await nativeFetch.apply(this, args);
    try {
      const url = typeof args[0] === "string" ? args[0] : args[0]?.url || String(args[0]);
      const method = String(args[1]?.method || (typeof args[0] === "object" && args[0]?.method) || "GET").toUpperCase();
      if (isVest(url)) res.clone().text().then((t) => captureRest(url, method, res.status, t)).catch(() => {});
    } catch (_err) {
      /* ignore */
    }
    return res;
  };

  const nativeOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__vestMethod = String(method || "GET").toUpperCase();
    this.__vestUrl = String(url);
    this.addEventListener("load", () => {
      if (this.responseType === "" || this.responseType === "text") {
        captureRest(this.__vestUrl, this.__vestMethod, this.status, this.responseText);
      } else if (this.responseType === "json") {
        captureRest(this.__vestUrl, this.__vestMethod, this.status, JSON.stringify(this.response));
      }
    });
    return nativeOpen.call(this, method, url, ...rest);
  };

  // ---- Server-Sent Events (EventSource) ----
  if (typeof window.EventSource === "function") {
    const NativeES = window.EventSource;
    function HookedEventSource(url, config) {
      const es = config === undefined ? new NativeES(url) : new NativeES(url, config);
      const sseUrl = String(url);
      if (!isVest(sseUrl)) return es;
      es.addEventListener("message", (event) => {
        let parsed = event.data;
        if (typeof event.data === "string") {
          try {
            parsed = JSON.parse(event.data);
          } catch (_err) {
            parsed = event.data;
          }
        }
        post({
          kind: "sse",
          ts: Date.now(),
          url: sseUrl,
          data: parsed && typeof parsed === "object" ? redact(parsed) : parsed,
        });
      });
      return es;
    }
    HookedEventSource.prototype = NativeES.prototype;
    for (const k of ["CONNECTING", "OPEN", "CLOSED"]) HookedEventSource[k] = NativeES[k];
    window.EventSource = HookedEventSource;
  }
})();
