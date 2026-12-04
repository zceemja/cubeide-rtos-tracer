"use strict";

const $ = (id) => document.getElementById(id);
const form = $("capture");
const mode = $("mode");
const frame = $("perfetto");
const perfettoOrigin = "https://ui.perfetto.dev";
const traceName = "rtos-trace.pftrace";
let status;
let connected = false;
let busy = false;
let poll;
let pollTimer;
let viewer;
let completedCapture;
let traceShown = false;

function message(id, text) {
  const element = $(id);
  element.textContent = text;
  element.hidden = !text;
}

async function request(path, options = {}, timeout = 8000) {
  const deadline = AbortSignal.timeout(timeout);
  const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline;
  const response = await fetch(path, { cache: "no-store", ...options, signal });
  if (!response.ok) {
    const raw = await response.text();
    let detail;
    try {
      detail = JSON.parse(raw)?.detail;
    } catch {
      // Not all HTTP errors come from the API.
    }
    if (Array.isArray(detail)) {
      detail = detail.map((item) => `${item.loc?.at(-1) ?? "Input"}: ${item.msg}`).join("; ");
    }
    throw new Error(typeof detail === "string" && detail ? detail : `HTTP ${response.status}`);
  }
  if (path === "/api/trace") return response.arrayBuffer();
  if (!options.method) return response.json();
}

function updateMode() {
  for (const name of ["manual", "timed", "triggered"]) {
    const fields = $(`${name}-fields`);
    fields.hidden = fields.disabled = mode.value !== name;
  }
}

function updateControls() {
  const recording = status?.phase === "recording";
  const active = recording || status?.phase === "armed";
  const locked = !connected || busy;
  $("settings").disabled = $("start").disabled = locked || active;
  $("stop").disabled = locked || !recording;
  $("cancel").disabled = locked || !active;
  $("download").hidden = locked || status?.phase !== "done";
  $("retry").disabled = busy;
}

function waitForPerfetto(signal) {
  return new Promise((resolve, reject) => {
    const target = frame.contentWindow;
    function finish(error) {
      clearInterval(interval);
      clearTimeout(deadline);
      window.removeEventListener("message", onMessage);
      signal.removeEventListener("abort", onAbort);
      if (error) reject(error);
      else resolve(target);
    }
    function onMessage(event) {
      if (event.source === target && event.origin === perfettoOrigin && event.data === "PONG") {
        finish();
      }
    }
    const onAbort = () => finish(signal.reason);
    const ping = () => target.postMessage("PING", perfettoOrigin);
    const interval = setInterval(ping, 200);
    const deadline = setTimeout(() => finish(new Error("Hosted Perfetto did not respond")), 15000);
    window.addEventListener("message", onMessage);
    signal.addEventListener("abort", onAbort, { once: true });
    if (signal.aborted) onAbort();
    else if (frame.hasAttribute("src")) ping();
    else frame.src = `${perfettoOrigin}/#!/?mode=embedded`;
  });
}

async function showViewer() {
  viewer?.abort();
  const controller = new AbortController();
  const capture = completedCapture;
  const viewerStatus = $("viewer-status");
  viewer = controller;
  frame.hidden = false;
  $("retry").hidden = true;
  viewerStatus.classList.remove("error");
  viewerStatus.textContent = capture === undefined ? "Loading Perfetto…" : "Opening capture in Perfetto…";
  try {
    const target = await waitForPerfetto(controller.signal);
    if (capture === undefined) {
      viewerStatus.textContent = traceShown
        ? "Showing the previous capture. The next completed capture opens here."
        : "Completed captures open here automatically.";
      return;
    }
    const buffer = await request("/api/trace", { signal: controller.signal }, 30000);
    if (controller.signal.aborted) return;
    if (buffer.byteLength === 0) throw new Error("The trace file is empty");
    target.postMessage({ perfetto: {
      buffer, title: "STM32 RTOS capture", fileName: traceName, keepApiOpen: true,
    } }, perfettoOrigin, [buffer]);
    traceShown = true;
    viewerStatus.textContent = "Trace sent to Perfetto.";
  } catch (error) {
    if (controller.signal.aborted) return;
    frame.hidden = true;
    frame.removeAttribute("src");
    traceShown = false;
    viewerStatus.classList.add("error");
    const recovery = capture === undefined
      ? "Retry Perfetto."
      : "Download the trace to open it separately, or retry Perfetto.";
    viewerStatus.textContent = `${error.message}. ${recovery}`;
    $("retry").hidden = false;
  } finally {
    if (viewer === controller) viewer = undefined;
  }
}

function render(next) {
  status = next;
  for (const key of ["project", "elf", "phase", "events", "dropped"]) {
    const value = next[key];
    if ($(key).textContent !== String(value)) $(key).textContent = value;
  }
  const detail = $("detail");
  if (detail.textContent !== next.detail) detail.textContent = next.detail;
  detail.classList.toggle("error", next.phase === "error");
  const capture = next.phase === "done" ? (next.capture_id ?? "done") : undefined;
  if (capture !== completedCapture) {
    completedCapture = capture;
    void showViewer();
  }
  updateControls();
}

async function refresh(controller) {
  try {
    const next = await request("/api/status", { signal: controller.signal });
    if (controller.signal.aborted) return;
    connected = true;
    message("connection-error", "");
    render(next);
  } catch (error) {
    if (controller.signal.aborted) return;
    connected = false;
    message("connection-error", `Cannot read capture status: ${error.message}`);
    updateControls();
  }
}

const schedulePoll = () => { pollTimer = setTimeout(pollStatus, 500); };
async function pollStatus() {
  const controller = new AbortController();
  poll = controller;
  await refresh(controller);
  if (poll === controller) {
    poll = undefined;
    schedulePoll();
  }
}

async function act(action, payload) {
  if (busy || !connected || $(action).disabled) return;
  busy = true;
  clearTimeout(pollTimer);
  poll?.abort();
  poll = undefined;
  if (action === "start" && viewer && completedCapture !== undefined) {
    viewer.abort();
    completedCapture = null;
  }
  updateControls();
  message("action-error", "");
  try {
    await request(`/api/${action}`, {
      method: "POST",
      ...(payload && {
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      }),
    });
  } catch (error) {
    message("action-error", `Could not ${action} capture: ${error.message}`);
  } finally {
    await refresh(new AbortController());
    busy = false;
    updateControls();
    schedulePoll();
  }
}

mode.addEventListener("change", updateMode);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if ($("start").disabled) return;
  const data = new FormData(form);
  const payload = { mode: mode.value };
  const duration = data.get("duration");
  if (duration) payload.duration = Number(duration);
  if (payload.mode === "triggered") {
    payload.event_kind = data.get("event_kind");
    payload.event_name = data.get("event_name").trim();
    for (const key of ["pre", "post", "timeout"]) payload[key] = Number(data.get(key));
  }
  void act("start", payload);
});
$("stop").addEventListener("click", () => void act("stop"));
$("cancel").addEventListener("click", () => void act("cancel"));
$("retry").addEventListener("click", () => void showViewer());
updateMode();
void showViewer();
void pollStatus();
