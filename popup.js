const outputEl = document.getElementById("output");
const statusEl = document.getElementById("status");
const toggleBtn = document.getElementById("toggle");
const modeBtn = document.getElementById("mode");

let latestJson = "";
let running = true;
let mode = "dom"; // "dom" | "feed"
let inFlight = false;
let timer = null;

async function loadSnapshot() {
  if (inFlight) return;
  inFlight = true;
  try {
    if (mode === "feed") {
      await new Promise((resolve) => {
        chrome.runtime.sendMessage({ type: "GET_COMPILED_STATE" }, (res) => {
          if (chrome.runtime.lastError || !res?.ok) {
            statusEl.textContent = "Extension cache unavailable.";
            outputEl.textContent = JSON.stringify(
              { error: chrome.runtime.lastError?.message || res?.error },
              null,
              2
            );
          } else {
            latestJson = JSON.stringify(res.data, null, 2);
            if (outputEl.textContent !== latestJson) outputEl.textContent = latestJson;
            const d = res.data;
            statusEl.textContent =
              `${running ? "Feed (1s)" : "Paused"} · ${d.wsChannelCount} WS · ${d.restEndpointCount} REST · ` +
              new Date().toLocaleTimeString();
          }
          resolve();
        });
      });
      return;
    }

    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.id || !tab.url?.startsWith("https://next.vestmarkets.com/")) {
      statusEl.textContent = "Open https://next.vestmarkets.com/ first (or switch to Feed mode).";
      outputEl.textContent = "{}";
      return;
    }

    await new Promise((resolve) => {
      chrome.tabs.sendMessage(tab.id, { type: "GET_SNAPSHOT" }, (res) => {
        if (chrome.runtime.lastError || !res?.ok) {
          statusEl.textContent = "Reload the Vest tab and try again.";
          outputEl.textContent = JSON.stringify(
            { error: chrome.runtime.lastError?.message || res?.error },
            null,
            2
          );
        } else {
          latestJson = JSON.stringify(res.data, null, 2);
          if (outputEl.textContent !== latestJson) outputEl.textContent = latestJson;
          statusEl.textContent = (running ? "DOM (1s) · " : "Paused · ") + new Date().toLocaleTimeString();
        }
        resolve();
      });
    });
  } finally {
    inFlight = false;
  }
}

function startPolling() {
  if (timer) clearInterval(timer);
  timer = setInterval(() => {
    if (running) loadSnapshot();
  }, 1000);
}

modeBtn.addEventListener("click", () => {
  mode = mode === "dom" ? "feed" : "dom";
  modeBtn.textContent = mode === "dom" ? "Mode: DOM" : "Mode: Feed";
  loadSnapshot();
});

toggleBtn.addEventListener("click", () => {
  running = !running;
  toggleBtn.textContent = running ? "Pause (1s)" : "Resume (1s)";
  if (running) loadSnapshot();
  else statusEl.textContent = "Paused · " + new Date().toLocaleTimeString();
});

document.getElementById("copy").addEventListener("click", async () => {
  if (!latestJson) return;
  await navigator.clipboard.writeText(latestJson);
  statusEl.textContent = "Copied JSON to clipboard.";
});

document.getElementById("download").addEventListener("click", () => {
  if (!latestJson) return;
  const blob = new Blob([latestJson], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `vest-${mode}-${Date.now()}.json`;
  a.click();
  URL.revokeObjectURL(url);
  statusEl.textContent = "Downloaded JSON file.";
});

loadSnapshot();
startPolling();
