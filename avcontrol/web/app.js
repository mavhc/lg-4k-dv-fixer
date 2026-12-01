/* AV Control front-end: no build step, no framework. */

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const APP_COLORS = [
  "#7c5cff",
  "#e50914",
  "#ff0033",
  "#e5a00d",
  "#00a8e1",
  "#1db954",
  "#00a8ff",
  "#f5c518",
  "#ff6b35",
  "#b24bf3",
];

const APP_EMOJI = {
  jellyfin: "🍿",
  netflix: "N",
  "youtube.leanback.v4": "▶",
  "cdp-30": "P",
  "com.disney.disneyplus-prod": "D+",
  amazon: "a",
  "spotify-beehive": "♫",
  "com.apple.appletv": "tv",
  "com.wbd.stream": "H",
};

const SYSTEM_APPS = {
  "com.webos.app.home": "Home",
  "com.webos.app.livetv": "Live TV",
  "com.webos.app.hdmi1": "HDMI 1",
  "com.webos.app.hdmi2": "HDMI 2",
  "com.webos.app.hdmi3": "HDMI 3",
  "com.webos.app.hdmi4": "HDMI 4",
  "com.webos.app.browser": "Web Browser",
  "com.webos.app.settings": "Settings",
};

const LISTENING_MODES = {
  "00": "Stereo",
  "01": "Direct",
  "02": "Surround",
  "03": "Film",
  "05": "Action",
  "06": "Musical",
  "07": "Mono Movie",
  "08": "Orchestra",
  "09": "Unplugged",
  "0A": "Studio-Mix",
  "0B": "TV Logic",
  "0C": "All Ch Stereo",
  "0D": "Theater-Dimensional",
  "0E": "Enhanced 7",
  "11": "Pure Audio",
  "40": "Straight Decode",
  "41": "Dolby EX",
  "42": "THX Cinema",
  "80": "PLIIx Movie",
  "81": "PLIIx Music",
  "82": "Neo:6 Cinema",
  "83": "Neo:6 Music",
  "87": "Neural Surround",
  "8B": "PLIIx THX Music",
};

const state = {
  token: localStorage.getItem("avcontrol.token") || "",
  status: null,
  config: null,
  busy: false,
  pairing: false,
  lastError: null,
  lastMacroFinished: null,
  macroHideAt: 0,
  dragging: { tv: false, receiver: false },
  appsSignature: "",
  inputsSignature: "",
  macrosSignature: "",
  tvInputsLoaded: false,
};

let pollTimer = null;

/* ------------------------------------------------------------------ utilities */

function colorFor(value) {
  let hash = 0;
  for (const char of String(value)) {
    hash = (hash * 31 + char.charCodeAt(0)) >>> 0;
  }
  return APP_COLORS[hash % APP_COLORS.length];
}

function iconFor(label, appId) {
  if (APP_EMOJI[appId]) return APP_EMOJI[appId];
  const cleaned = String(label || appId || "?").trim();
  return cleaned ? cleaned.slice(0, 2) : "?";
}

function appLabel(appId) {
  if (SYSTEM_APPS[appId]) return SYSTEM_APPS[appId];
  const apps = state.status?.config?.tv_apps || {};
  for (const [label, id] of Object.entries(apps)) {
    if (id === appId) return label;
  }
  return appId || "—";
}

function powerLabel(device) {
  if (!device) return "—";
  if (!device.online) return "Offline";
  if (device.power === true) return "On";
  if (device.power === false) return "Standby";
  return device.power || "Online";
}

function tvIsOn(tv) {
  return Boolean(tv && tv.online && String(tv.power || "").toLowerCase() === "active");
}

function receiverIsOn(receiver) {
  return Boolean(receiver && receiver.online && receiver.power === true);
}

function setText(id, text) {
  const element = document.getElementById(id);
  if (element) element.textContent = text;
}

function setDot(id, mode) {
  const element = document.getElementById(id);
  if (element) element.className = `dot ${mode}`;
}

function setSlider(element, value) {
  if (!element) return;
  const numeric = Math.max(0, Math.min(100, Number(value) || 0));
  element.value = String(numeric);
  element.style.setProperty("--fill", `${numeric}%`);
}

function toast(message, isError = false) {
  const element = $("#toast");
  if (!element) return;
  element.textContent = message;
  element.classList.toggle("error", isError);
  element.classList.add("show");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => element.classList.remove("show"), 4200);
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json" };
  if (state.token) headers["X-Auth-Token"] = state.token;
  let body;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  const response = await fetch(path, {
    method: options.method || (body ? "POST" : "GET"),
    headers,
    body,
  });
  if (response.status === 401) {
    showTokenModal();
    throw new Error("Access token required");
  }
  let data = {};
  try {
    data = await response.json();
  } catch {
    /* empty body */
  }
  if (!response.ok || data.ok === false) {
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  return data;
}

function post(path, body = {}) {
  return api(path, { method: "POST", body });
}

async function withBusy(button, work) {
  if (state.busy) return;
  state.busy = true;
  const wasDisabled = button ? button.disabled : false;
  if (button) button.disabled = true;
  try {
    await work();
  } catch (error) {
    if (error.message !== "Access token required") toast(error.message, true);
  } finally {
    state.busy = false;
    if (button) button.disabled = wasDisabled;
  }
}

/* ------------------------------------------------------------------ rendering */

function renderMacros(macros) {
  const container = $("#macros");
  if (!container) return;
  const signature = JSON.stringify(macros);
  if (signature === state.macrosSignature) return;
  state.macrosSignature = signature;
  container.innerHTML = "";
  for (const macro of macros) {
    const button = document.createElement("button");
    button.className = "macro-btn";
    button.dataset.macro = macro.name;
    button.title = macro.description || macro.label;
    button.innerHTML = `
      <span class="macro-icon">${macro.icon || "▶"}</span>
      <span class="macro-text">
        <span class="macro-label">${escapeHtml(macro.label)}</span>
        <span class="macro-desc">${escapeHtml(macro.description || "")}</span>
      </span>`;
    button.addEventListener("click", () => runMacro(macro.name, button));
    container.appendChild(button);
  }
}

function renderApps(apps) {
  const container = $("#app-grid");
  if (!container) return;
  const signature = JSON.stringify(apps);
  if (signature === state.appsSignature) return;
  state.appsSignature = signature;
  container.innerHTML = "";
  for (const [label, appId] of Object.entries(apps || {})) {
    const button = document.createElement("button");
    button.className = "app-tile";
    button.style.setProperty("--tile", colorFor(appId));
    button.dataset.app = appId;
    button.title = `Open ${label}`;
    button.innerHTML = `
      <span class="app-icon">${escapeHtml(iconFor(label, appId))}</span>
      <span class="app-label">${escapeHtml(label)}</span>`;
    button.addEventListener("click", () =>
      withBusy(button, async () => {
        await post("/api/tv/launch", { app: appId });
        toast(`Opening ${label}…`);
        schedulePoll(900);
      })
    );
    container.appendChild(button);
  }
}

function renderReceiverInputs(inputs, current) {
  const container = $("#receiver-inputs");
  if (!container) return;
  const signature = JSON.stringify(inputs);
  if (signature !== state.inputsSignature) {
    state.inputsSignature = signature;
    container.innerHTML = "";
    for (const [code, label] of Object.entries(inputs || {})) {
      const button = document.createElement("button");
      button.className = "input-chip";
      button.dataset.input = code;
      button.textContent = label;
      button.addEventListener("click", () =>
        withBusy(button, async () => {
          await post("/api/receiver/input", { input: code });
          toast(`Receiver input: ${label}`);
          schedulePoll(600);
        })
      );
      container.appendChild(button);
    }
  }
  for (const chip of $$(".input-chip", container)) {
    chip.classList.toggle("active", chip.dataset.input === current);
  }
}

function renderTv(tv, config) {
  if (!tv) return;
  const online = Boolean(tv.online);
  const on = tvIsOn(tv);
  const paired = Boolean(tv.paired);

  setDot("tv-dot", online ? (on ? "on" : "warn") : "off");
  setText("tv-name", tv.name || "LG TV");
  const meta = [tv.ip || "—", online ? powerLabel(tv) : "Offline"];
  if (!paired) meta.push("not paired");
  setText("tv-meta", meta.join(" · "));

  const powerButton = $("#tv-power");
  if (powerButton) powerButton.classList.toggle("active", on);

  const mapped = tv.app ? appLabel(tv.app) : "";
  const app = mapped && mapped !== tv.app ? mapped : tv.app_title || mapped || "—";
  setText("tv-app", app || "—");

  const pairButton = $("#pair-btn");
  if (pairButton) pairButton.classList.toggle("hidden", paired);

  const volume = Number(tv.volume ?? 0);
  if (!state.dragging.tv) setSlider($("#tv-volume"), volume);
  setText(
    "tv-volume-label",
    tv.muted ? "Muted" : tv.volume === null || tv.volume === undefined ? "—" : `${volume}%`
  );
  const muteButton = $("#tv-mute");
  if (muteButton) muteButton.classList.toggle("active", Boolean(tv.muted));

  renderApps(config?.tv_apps || {});
}

function renderReceiver(receiver, config) {
  if (!receiver) return;
  const online = Boolean(receiver.online);
  const on = receiverIsOn(receiver);

  setDot("receiver-dot", online ? (on ? "on" : "warn") : "off");
  setText("receiver-name", receiver.name || "Receiver");
  setText(
    "receiver-meta",
    `${receiver.ip || "—"} · ${online ? powerLabel(receiver) : "Offline"}`
  );

  const powerButton = $("#receiver-power");
  if (powerButton) powerButton.classList.toggle("active", on);

  const percent = Number(receiver.volume_percent ?? 0);
  setText("receiver-volume-value", receiver.volume_percent === null ? "—" : String(percent));
  if (!state.dragging.receiver) setSlider($("#receiver-volume"), percent);
  setText("receiver-raw", receiver.volume === null || receiver.volume === undefined ? "—" : String(receiver.volume));
  setText("receiver-input-name", receiver.input_name || receiver.input || "—");
  setText("receiver-net", online ? "Online" : "Offline");
  setText(
    "receiver-mode",
    receiver.listening_mode
      ? LISTENING_MODES[receiver.listening_mode] || receiver.listening_mode
      : "—"
  );

  const muteButton = $("#receiver-mute");
  if (muteButton) muteButton.classList.toggle("active", Boolean(receiver.muted));

  renderReceiverInputs(config?.receiver_inputs || {}, receiver.input);
}

function renderMacro(macro) {
  const panel = $("#macro-panel");
  if (!panel) return;
  if (!macro) {
    panel.classList.add("hidden");
    return;
  }
  if (macro.finished && macro.finished !== state.lastMacroFinished) {
    state.lastMacroFinished = macro.finished;
    state.macroHideAt = Date.now() + 12000;
  }
  const visible = macro.running || Date.now() < state.macroHideAt;
  panel.classList.toggle("hidden", !visible);
  if (!visible) return;

  const title = macro.running
    ? `${macro.label || macro.name || "Macro"}…`
    : `${macro.label || macro.name || "Macro"} ${macro.ok ? "complete" : "finished with errors"}`;
  setText("macro-title", title);

  const spinner = $("#macro-spinner");
  if (spinner) spinner.classList.toggle("hidden", !macro.running);

  const list = $("#macro-steps");
  if (!list) return;
  list.innerHTML = "";
  for (const step of macro.steps || []) {
    const item = document.createElement("li");
    item.className = step.ok ? "ok" : "failed";
    item.innerHTML = `
      <span class="step-icon">${step.ok ? "✓" : "!"}</span>
      <span>${escapeHtml(step.step)}${
        step.error ? `<span class="step-error">${escapeHtml(step.error)}</span>` : ""
      }</span>`;
    list.appendChild(item);
  }
  if (macro.running) {
    const item = document.createElement("li");
    item.innerHTML = `<span class="step-icon">…</span><span>Working…</span>`;
    list.appendChild(item);
  }
}

function render(status) {
  state.status = status;
  const config = status.config || {};
  renderMacros(status.macros || []);
  renderTv(status.tv, config);
  renderReceiver(status.receiver, config);
  renderMacro(status.macro);

  const demoBadge = $("#demo-badge");
  if (demoBadge) demoBadge.classList.toggle("hidden", !config.demo);

  const connection = $("#connection-badge");
  if (connection) {
    connection.textContent = "Server online";
    connection.className = "badge";
  }

  setText(
    "footer-status",
    `TV: ${powerLabel(status.tv)} · Receiver: ${powerLabel(status.receiver)}`
  );
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

/* ------------------------------------------------------------------ polling */

function schedulePoll(delay = 4000) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    if (!state.pairing) await loadStatus();
    const next = state.status?.macro?.running ? 1200 : 4000;
    schedulePoll(next);
  }, delay);
}

async function loadStatus(force = false) {
  try {
    const data = await api(`/api/status${force ? "?force=1" : ""}`);
    state.lastError = null;
    render(data);
  } catch (error) {
    if (error.message === "Access token required") return;
    if (error.message !== state.lastError) {
      state.lastError = error.message;
      const connection = $("#connection-badge");
      if (connection) {
        connection.textContent = "Server offline";
        connection.className = "badge badge-warn";
      }
      toast(error.message, true);
    }
  }
}

/* ------------------------------------------------------------------ actions */

async function runMacro(name, button) {
  if (state.status?.macro?.running) {
    toast("A macro is already running");
    return;
  }
  const original = button.disabled;
  button.disabled = true;
  try {
    const data = await post("/api/macro", { name });
    if (state.status) state.status.macro = data.macro;
    renderMacro(data.macro);
    toast(`Running ${data.macro?.label || name}…`);
    schedulePoll(700);
  } catch (error) {
    if (error.message !== "Access token required") toast(error.message, true);
  } finally {
    setTimeout(() => {
      button.disabled = original;
    }, 600);
  }
}

async function toggleTvPower() {
  const on = tvIsOn(state.status?.tv);
  await withBusy($("#tv-power"), async () => {
    await post("/api/tv/power", { on: !on });
    toast(on ? "Turning TV off…" : "Turning TV on…");
    schedulePoll(1200);
  });
}

async function toggleReceiverPower() {
  const on = receiverIsOn(state.status?.receiver);
  await withBusy($("#receiver-power"), async () => {
    await post("/api/receiver/power", { on: !on });
    toast(on ? "Turning receiver off…" : "Turning receiver on…");
    schedulePoll(1200);
  });
}

async function toggleMute(which) {
  const device = which === "tv" ? state.status?.tv : state.status?.receiver;
  const muted = Boolean(device?.muted);
  await withBusy($(which === "tv" ? "#tv-mute" : "#receiver-mute"), async () => {
    await post(which === "tv" ? "/api/tv/volume" : "/api/receiver/mute",
      which === "tv" ? { mute: !muted } : { mute: !muted });
    toast(muted ? "Unmuted" : "Muted");
    schedulePoll(600);
  });
}

async function sendButton(name) {
  try {
    await post("/api/tv/button", { name });
  } catch (error) {
    if (error.message !== "Access token required") toast(error.message, true);
  }
}

async function loadTvInputs() {
  const select = $("#tv-input");
  if (!select || state.tvInputsLoaded) return;
  let inputs = [];
  try {
    const data = await api("/api/tv/inputs");
    inputs = data.inputs || [];
  } catch {
    inputs = [];
  }
  if (!inputs.length) {
    inputs = [1, 2, 3, 4].map((number) => ({
      id: `HDMI_${number}`,
      label: `HDMI ${number}`,
    }));
  }
  select.innerHTML = `<option value="">Switch input…</option>`;
  for (const input of inputs) {
    const option = document.createElement("option");
    option.value = input.id;
    option.textContent = input.label || input.id;
    select.appendChild(option);
  }
  state.tvInputsLoaded = true;
}

/* ------------------------------------------------------------------ pairing */

function showPairModal() {
  const modal = $("#pair-modal");
  if (!modal) return;
  $("#pair-status").textContent = "";
  $("#pair-confirm").disabled = false;
  modal.classList.remove("hidden");
}

async function pairTv() {
  if (state.pairing) return;
  state.pairing = true;
  const button = $("#pair-confirm");
  const status = $("#pair-status");
  button.disabled = true;
  status.textContent = "Waiting for you to accept the prompt on the TV…";
  try {
    await post("/api/tv/pair", { timeout: 90 });
    status.textContent = "Paired.";
    toast("TV paired");
    closeModal("pair");
    state.tvInputsLoaded = false;
    await loadStatus(true);
    await loadTvInputs();
  } catch (error) {
    status.textContent = error.message;
    if (error.message !== "Access token required") toast(error.message, true);
  } finally {
    state.pairing = false;
    button.disabled = false;
  }
}

/* ------------------------------------------------------------------ settings */

async function openSettings() {
  try {
    const data = await api("/api/config");
    const config = data.config;
    state.config = config;
    const form = $("#settings-form");
    form.elements.tv_ip.value = config.tv.ip || "";
    form.elements.tv_mac.value = config.tv.mac || "";
    form.elements.receiver_ip.value = config.receiver.ip || "";
    form.elements.receiver_mac.value = config.receiver.mac || "";
    form.elements.default_volume.value = config.receiver.default_volume ?? 35;
    form.elements.max_volume.value = config.receiver.max_volume ?? 80;
    form.elements.apps.value = Object.entries(config.tv.apps || {})
      .map(([label, id]) => `${label} = ${id}`)
      .join("\n");

    const inputSelect = $("#settings-default-input");
    inputSelect.innerHTML = "";
    for (const [code, label] of Object.entries(config.receiver.inputs || {})) {
      const option = document.createElement("option");
      option.value = code;
      option.textContent = label;
      inputSelect.appendChild(option);
    }
    inputSelect.value = config.receiver.default_input || "";
    openModal("settings");
  } catch (error) {
    if (error.message !== "Access token required") toast(error.message, true);
  }
}

async function saveSettings(event) {
  event.preventDefault();
  const form = $("#settings-form");
  const apps = {};
  for (const line of String(form.elements.apps.value || "").split("\n")) {
    const index = line.indexOf("=");
    if (index <= 0) continue;
    const label = line.slice(0, index).trim();
    const appId = line.slice(index + 1).trim();
    if (label && appId) apps[label] = appId;
  }
  const payload = {
    tv: {
      ip: form.elements.tv_ip.value.trim(),
      mac: form.elements.tv_mac.value.trim(),
    },
    receiver: {
      ip: form.elements.receiver_ip.value.trim(),
      mac: form.elements.receiver_mac.value.trim(),
      default_input: form.elements.default_input.value,
      default_volume: Number(form.elements.default_volume.value || 0),
      max_volume: Number(form.elements.max_volume.value || 80),
    },
    apps,
  };
  const button = form.querySelector('button[type="submit"]');
  await withBusy(button, async () => {
    await post("/api/settings", payload);
    toast("Settings saved");
    closeModal("settings");
    state.tvInputsLoaded = false;
    await loadStatus(true);
    await loadTvInputs();
  });
}

/* ------------------------------------------------------------------ modals */

function openModal(name) {
  const modal = $(`#${name}-modal`);
  if (modal) modal.classList.remove("hidden");
}

function closeModal(name) {
  const modal = $(`#${name}-modal`);
  if (modal) modal.classList.add("hidden");
}

function showTokenModal() {
  const modal = $("#token-modal");
  if (!modal || !modal.classList.contains("hidden")) return;
  modal.classList.remove("hidden");
}

/* ------------------------------------------------------------------ events */

function bindEvents() {
  $("#tv-power")?.addEventListener("click", toggleTvPower);
  $("#receiver-power")?.addEventListener("click", toggleReceiverPower);
  $("#tv-mute")?.addEventListener("click", () => toggleMute("tv"));
  $("#receiver-mute")?.addEventListener("click", () => toggleMute("receiver"));

  $("#pair-btn")?.addEventListener("click", showPairModal);
  $("#pair-confirm")?.addEventListener("click", pairTv);
  $("#settings-btn")?.addEventListener("click", openSettings);
  $("#settings-form")?.addEventListener("submit", saveSettings);

  for (const button of $$("[data-button]")) {
    button.addEventListener("click", () => sendButton(button.dataset.button));
  }

  $("#tv-volume")?.addEventListener("input", (event) => {
    state.dragging.tv = true;
    const value = Number(event.target.value);
    event.target.style.setProperty("--fill", `${value}%`);
    setText("tv-volume-label", `${value}%`);
  });
  $("#tv-volume")?.addEventListener("change", async (event) => {
    const value = Number(event.target.value);
    state.dragging.tv = false;
    await withBusy(null, async () => {
      await post("/api/tv/volume", { volume: value });
      toast(`TV volume ${value}%`);
      schedulePoll(600);
    });
  });

  $("#receiver-volume")?.addEventListener("input", (event) => {
    state.dragging.receiver = true;
    const value = Number(event.target.value);
    event.target.style.setProperty("--fill", `${value}%`);
    setText("receiver-volume-value", String(value));
  });
  $("#receiver-volume")?.addEventListener("change", async (event) => {
    const value = Number(event.target.value);
    state.dragging.receiver = false;
    await withBusy(null, async () => {
      await post("/api/receiver/volume", { percent: value });
      toast(`Receiver volume ${value}%`);
      schedulePoll(600);
    });
  });

  $("#tv-input")?.addEventListener("change", async (event) => {
    const value = event.target.value;
    event.target.value = "";
    if (!value) return;
    await withBusy(null, async () => {
      await post("/api/tv/input", { input: value });
      toast(`TV input: ${value}`);
      schedulePoll(600);
    });
  });

  for (const closer of $$("[data-close]")) {
    closer.addEventListener("click", () => closeModal(closer.dataset.close));
  }

  $("#token-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    state.token = event.target.elements.token.value.trim();
    localStorage.setItem("avcontrol.token", state.token);
    closeModal("token");
    await loadStatus(true);
    schedulePoll(1000);
  });

  document.addEventListener("keydown", (event) => {
    const tag = (event.target?.tagName || "").toLowerCase();
    if (["input", "textarea", "select", "button"].includes(tag)) return;
    if (!$("#settings-modal").classList.contains("hidden")) return;
    if (!$("#pair-modal").classList.contains("hidden")) return;

    const map = {
      ArrowUp: "UP",
      ArrowDown: "DOWN",
      ArrowLeft: "LEFT",
      ArrowRight: "RIGHT",
      Enter: "ENTER",
      Backspace: "BACK",
      Escape: "BACK",
      h: "HOME",
      H: "HOME",
    };
    const name = map[event.key];
    if (!name) return;
    event.preventDefault();
    sendButton(name);
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) loadStatus();
  });
}

/* ------------------------------------------------------------------ start */

async function init() {
  bindEvents();
  await loadStatus();
  await loadTvInputs();
  schedulePoll(1000);
}

document.addEventListener("DOMContentLoaded", init);
