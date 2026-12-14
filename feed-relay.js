// Isolated-world relay: receives copies of frames from page-hook.js and forwards them
// to the background service worker in small batches (every 250 ms), prioritizing
// REST/SSE/private/lifecycle events so public market ticks never evict them.
(() => {
  const TAG = "__vest_bridge_feed__";
  let priorityQueue = [];
  let streamQueue = [];
  let timer = null;

  function flush() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    if (!priorityQueue.length && !streamQueue.length) return;
    const batch = [...priorityQueue, ...streamQueue];
    priorityQueue = [];
    streamQueue = [];
    try {
      chrome.runtime.sendMessage({ type: "VEST_FEED", items: batch }, () => void chrome.runtime.lastError);
    } catch (_err) {
      /* extension reloaded; the tab needs a refresh */
    }
  }

  window.addEventListener("message", (event) => {
    if (event.source !== window || !event.data || event.data[TAG] !== true) return;
    const item = event.data.item;
    if (!item || typeof item !== "object") return;

    const isPriority =
      (item.kind !== "ws" && item.kind !== "ws_heartbeat") || item.socket === "private";
    if (isPriority) {
      priorityQueue.push(item);
      if (priorityQueue.length > 250) priorityQueue = priorityQueue.slice(-250);
      if (priorityQueue.length >= 25) {
        flush();
        return;
      }
    } else {
      streamQueue.push(item);
      if (streamQueue.length > 400) streamQueue = streamQueue.slice(-400);
    }

    if (!timer) timer = setTimeout(flush, 250);
  });
})();
