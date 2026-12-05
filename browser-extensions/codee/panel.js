"use strict";
// Side panel: the connection to Codee and the text chat.
// The routes are in plugins/voice/src/codee_voice/api.py.

const API = "/voice/api";
// ?tab=ID uses one fixed tab, so tests can open the panel as a normal tab.
const fixedTab = Number(new URLSearchParams(location.search).get("tab")) || null;
const $ = (id) => document.getElementById(id);

let codeeUrl = "";
let link = "";
let connected = false;
let host = "";
// Kept in chrome.storage.local, so the conversation continues after the panel closes.
let chat = { sessionId: "", items: [], pending: null };
let pollTimer = null;

class ApiError extends Error {
  constructor(kind, message) {
    super(message);
    this.kind = kind; // signin, voiceoff, offline, relink or error
  }
}

async function call(path, options = {}) {
  let response;
  try {
    response = await fetch(codeeUrl + API + path,
      { credentials: "include", redirect: "manual", ...options });
  } catch {
    throw new ApiError("offline", "Codee is not reachable.");
  }
  // The sign-in proxy answers with a redirect or its own page, not with JSON.
  if (response.type === "opaqueredirect" || response.status === 401) {
    throw new ApiError("signin", "Sign in to Codee");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    // Not JSON: the answer is not from the Voice plugin.
  }
  if (body === null) {
    if (response.status === 404) throw new ApiError("voiceoff", "Voice is off in this Codee");
    if (response.status >= 500) throw new ApiError("offline", "Codee is not reachable.");
    throw new ApiError("signin", "Sign in to Codee");
  }
  if (response.ok) return body;
  if (response.status >= 500) throw new ApiError("offline", body.error || "Codee is not reachable.");
  if (response.status === 403 && /another Codee user/.test(body.error)) {
    throw new ApiError("relink", body.error);
  }
  throw new ApiError("error", body.error || "Something went wrong. Try again.");
}

function post(path, body) {
  return call(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

async function newLink() {
  link = crypto.randomUUID();
  await chrome.storage.local.set({ link });
}

function save() {
  chrome.storage.local.set({ chat });
}

// --- Connection -------------------------------------------------------------

async function connect(relinked = false) {
  try {
    await call(`/status?link=${encodeURIComponent(link)}`);
  } catch (error) {
    if (error.kind === "relink" && !relinked) {
      // The link id belongs to another user of this Codee: make a new one.
      await newLink();
      return connect(true);
    }
    showProblem(error);
    return;
  }
  connected = true;
  render();
  if (chat.pending?.id) poll();
}

const PROBLEMS = {
  signin: {
    state: "Not signed in",
    title: "Sign in to Codee",
    text: "Use the same sign-in as the Codee admin page. Then come back here: the panel connects by itself.",
    button: "Sign in",
    placeholder: "Sign in to talk to Codee",
    action: () => chrome.tabs.create({ url: codeeUrl }),
  },
  voiceoff: {
    state: "Voice is off",
    title: "Voice is off in this Codee",
    text: "A Codee admin turns on the Voice plugin on the Plugins page.",
    button: "Open Plugins",
    placeholder: "Voice is off",
    action: () => chrome.tabs.create({ url: `${codeeUrl}/plugins` }),
  },
  offline: {
    state: "Not reachable",
    title: "Codee is not reachable",
    text: "",
    button: "Try again",
    placeholder: "Codee is not reachable",
    action: () => connect(),
  },
};

let problem = null;

function showProblem(error) {
  connected = false;
  clearTimeout(pollTimer);
  problem = PROBLEMS[error.kind] || {
    ...PROBLEMS.offline, title: "Codee did not connect", text: error.message,
  };
  if (problem === PROBLEMS.offline) {
    problem = { ...problem, text: `${new URL(codeeUrl).host} does not answer. Check your network, or ask a Codee admin.` };
  }
  render();
}

// --- Target tab -------------------------------------------------------------

// The tab the commands of NIM-49453 work on: the active tab of the panel's window.
async function targetTab() {
  if (fixedTab) return chrome.tabs.get(fixedTab);
  const window = await chrome.windows.getCurrent();
  const [tab] = await chrome.tabs.query({ active: true, windowId: window.id });
  return tab;
}

async function updateHost() {
  let tab;
  try {
    tab = await targetTab();
  } catch {
    tab = null; // the fixed tab was closed
  }
  try {
    host = tab?.url ? new URL(tab.url).host || tab.url : "";
  } catch {
    host = "";
  }
  render();
}

function watchTarget() {
  chrome.tabs.onActivated.addListener(updateHost);
  chrome.tabs.onUpdated.addListener((tabId, change) => {
    if (change.url) updateHost();
  });
  updateHost();
}

// --- Chat -------------------------------------------------------------------

function send(text) {
  if (!text.trim() || chat.pending || !connected) return;
  chat.items.push({ kind: "me", text });
  submit(text);
}

async function submit(text) {
  chat.pending = { id: "", status: "queued", started: Date.now() };
  save();
  render();
  try {
    const { message_id: id } = await post("/messages", { text, link, session_id: chat.sessionId });
    chat.pending.id = id;
    save();
    poll();
  } catch (error) {
    chat.pending = null;
    if (error.kind === "relink") error.message = "This browser was linked to another Codee user. Try again.";
    failed(error.message, text);
    if (error.kind === "signin" || error.kind === "voiceoff") showProblem(error);
    if (error.kind === "relink") connect();
  }
}

function failed(message, retryText) {
  chat.items.push({ kind: "error", text: message, retry: retryText });
  save();
  render();
}

function retry(item) {
  chat.items.splice(chat.items.indexOf(item), 1);
  submit(item.retry);
}

function poll() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    const pending = chat.pending;
    if (!pending?.id) return;
    let reply;
    try {
      reply = await call(`/messages/${encodeURIComponent(pending.id)}`);
    } catch (error) {
      if (chat.pending !== pending) return;
      if (error.kind === "error") {
        chat.pending = null;
        failed(error.message);
      } else {
        // connect() starts polling again after a sign-in or when Codee is back.
        showProblem(error);
      }
      return;
    }
    if (chat.pending !== pending) return; // New chat meanwhile
    chat.sessionId = reply.session_id || chat.sessionId;
    pending.status = reply.status;
    if (reply.status === "succeeded") {
      chat.pending = null;
      chat.items.push({ kind: "bot", text: reply.answer || "Codee finished without an answer." });
    } else if (reply.status === "failed") {
      chat.pending = null;
      chat.items.push({ kind: "error", text: reply.error || "Codee could not answer." });
    } else if (reply.status === "cancelled") {
      chat.pending = null;
      chat.items.push({ kind: "note", text: "Stopped." });
    } else {
      poll();
    }
    save();
    render();
  }, 1000);
}

async function stop() {
  const pending = chat.pending;
  if (!pending?.id) return;
  $("stop").disabled = true;
  try {
    await post(`/messages/${encodeURIComponent(pending.id)}/cancel`, {});
  } catch (error) {
    $("stop").disabled = false;
    failed(error.message);
  }
}

function newChat() {
  if (chat.pending?.id) post(`/messages/${encodeURIComponent(chat.pending.id)}/cancel`, {}).catch(() => {});
  clearTimeout(pollTimer);
  chat = { sessionId: "", items: [], pending: null };
  save();
  render();
  $("text").focus();
}

// --- View -------------------------------------------------------------------

const URL_PATTERN = /(https?:\/\/[^\s<>"'`]+[^\s<>"'`.,;:!?)\]])/;

// Text with clickable links, without HTML from the answer.
function linked(text) {
  const fragment = document.createDocumentFragment();
  text.split(URL_PATTERN).forEach((part, index) => {
    if (index % 2 === 0) {
      fragment.append(part);
      return;
    }
    const anchor = document.createElement("a");
    anchor.href = part;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    anchor.textContent = part;
    fragment.append(anchor);
  });
  return fragment;
}

function itemNode(item) {
  const node = document.createElement("div");
  if (item.kind === "error") {
    node.className = "bar";
    node.setAttribute("role", "alert");
    const text = document.createElement("span");
    text.textContent = item.text;
    node.append(text);
    if (item.retry) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "small";
      button.textContent = "Try again";
      button.disabled = !connected || Boolean(chat.pending);
      button.addEventListener("click", () => retry(item));
      node.append(button);
    }
    return node;
  }
  node.className = { me: "msg me", bot: "msg bot", note: "note" }[item.kind];
  node.append(item.kind === "bot" ? linked(item.text) : item.text);
  return node;
}

function clock(started) {
  const seconds = Math.max(0, Math.floor((Date.now() - started) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function renderLive() {
  const pending = chat.pending;
  let text = "";
  if (pending && connected) {
    text = pending.status === "running"
      ? `Codee is working ${clock(pending.started)}`
      : `Waiting for a free agent ${clock(pending.started)}`;
  } else if (connected) {
    text = host ? `Codee sees ${host}` : "";
  }
  if ($("live").textContent !== text) $("live").textContent = text;
  $("stop").hidden = !(connected && pending?.id);
  if (!pending) $("stop").disabled = false;
}

function render() {
  $("dot").className = connected ? "dot" : "dot off";
  $("state").textContent = connected ? "Connected" : problem?.state || "Connecting";
  $("newChat").hidden = !connected;

  const showProblemScreen = !connected && problem;
  $("screen").hidden = !showProblemScreen;
  if (showProblemScreen) {
    $("screenTitle").textContent = problem.title;
    $("screenText").textContent = problem.text;
    $("screenButton").textContent = problem.button;
  }
  $("empty").hidden = !connected || chat.items.length > 0 || Boolean(chat.pending);
  $("emptyHost").textContent = host ? `: ${host}` : "";

  const log = $("log");
  log.hidden = !connected;
  log.replaceChildren(...chat.items.map(itemNode));
  log.lastElementChild?.scrollIntoView({ block: "end" });

  const text = $("text");
  const ready = connected && !chat.pending;
  text.disabled = !ready;
  text.placeholder = connected ? (chat.pending ? "Wait for the answer" : "Type a message")
    : problem?.placeholder || "Connecting";
  $("send").disabled = !ready;
  renderLive();
}

function grow() {
  const text = $("text");
  text.style.height = "auto";
  text.style.height = `${text.scrollHeight + 2}px`;
}

function bind() {
  $("screenButton").addEventListener("click", () => problem?.action());
  $("newChat").addEventListener("click", newChat);
  $("stop").addEventListener("click", stop);
  $("form").addEventListener("submit", (event) => {
    event.preventDefault();
    const text = $("text");
    const value = text.value;
    if (!value.trim() || !connected || chat.pending) return;
    text.value = "";
    grow();
    send(value);
  });
  $("text").addEventListener("keydown", (event) => {
    // Enter sends; Shift and Enter make a new line.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $("form").requestSubmit();
    }
  });
  $("text").addEventListener("input", grow);
  // After a sign-in in another tab, the panel connects when it gets focus.
  window.addEventListener("focus", () => connect());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) connect();
  });
  setInterval(renderLive, 1000);
}

async function start() {
  bind();
  const config = await (await fetch("config.json")).json();
  codeeUrl = config.codeeUrl.replace(/\/+$/, "");
  const saved = await chrome.storage.local.get(["link", "chat"]);
  if (saved.link) link = saved.link;
  else await newLink();
  if (saved.chat) chat = saved.chat;
  if (chat.pending && !chat.pending.id) {
    // The panel closed before Codee took the message.
    chat.pending = null;
    chat.items.push({ kind: "error", text: "The last message was not sent.", retry: chat.items.at(-1)?.text });
    save();
  }
  watchTarget();
  render();
  await connect();
}

start();
