"use strict";
// Side panel: the connection to Codee, the text chat, the tab recording and reading aloud.
// The routes are in src/codee_voice/api.py.

const API = "/voice/api";
// ?tab=ID uses one fixed tab, so tests can open the panel as a normal tab.
const fixedTab = Number(new URLSearchParams(location.search).get("tab")) || null;
const $ = (id) => document.getElementById(id);

let codeeUrl = "";
let link = "";
let connected = false;
let host = "";
let targetId = null;
// Kept in chrome.storage.local, so the conversation continues after the panel closes.
let chat = { id: crypto.randomUUID(), sessionId: "", items: [], pending: null };
// Earlier chats (NIM-50057), newest first, in chrome.storage.local "history": New chat keeps the open one here.
// ponytail: kept in this browser only; a server list is needed when one user works from more browsers.
const HISTORY_SIZE = 50;
let history = [];
let pollTimer = null;

class ApiError extends Error {
  constructor(kind, message, status = 0) {
    super(message);
    this.kind = kind; // signin, voiceoff, offline, relink or error
    this.status = status;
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
  if (options.audio && response.ok && response.headers.get("content-type")?.startsWith("audio/")) {
    return response.blob();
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
  throw new ApiError("error", body.error || "Something went wrong. Try again.", response.status);
}

function post(path, body, extra = {}) {
  return call(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    ...extra,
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
  syncDebugger();
  runCommandLoop();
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
  targetId = tab?.id ?? null;
  render();
  syncDebugger();
  syncHighlights(tab);
}

function watchTarget() {
  chrome.tabs.onActivated.addListener(({ tabId, windowId }) => {
    // A tab recording stays on its tab; a window or screen recording follows the user.
    if (recording?.windowId === windowId && recording.mode !== "tab") followTab(recording, tabId);
    updateHost();
  });
  chrome.tabs.onUpdated.addListener((tabId, change) => {
    if (change.status === "loading" && tabId === highlights.tabId) setHighlights(tabId, 0);
    if (change.status === "complete" && tabId === recording?.tabId) addOverlay(recording); // a new document
    if (change.url) updateHost();
  });
  updateHost();
}

// --- Chat -------------------------------------------------------------------

// Files the user attached to the next message (NIM-49837). Only in memory: the storage keeps
// the chat, not the files. The limits are the ones of the plugin (api.py).
const MAX_FILES = 5;
const MAX_FILE = 20 * 1024 * 1024;
let attachments = [];
const failedFiles = new WeakMap(); // error item -> the files Try again sends again

function attach(files) {
  for (const file of files) {
    if (attachments.length === MAX_FILES) {
      note(`Attach up to ${MAX_FILES} files to one message.`);
      break;
    }
    if (file.size > MAX_FILE) {
      note(`${file.name} is larger than 20 MB. Attach a smaller file.`);
      continue;
    }
    attachments.push(file);
  }
  render();
  $("text").focus();
}

function renderAttachments() {
  const box = $("attachments");
  for (const image of box.querySelectorAll("img")) URL.revokeObjectURL(image.src);
  box.hidden = !attachments.length;
  box.replaceChildren(...attachments.map((file) => {
    const chip = document.createElement("div");
    chip.className = "chip";
    if (file.type.startsWith("image/")) {
      const image = document.createElement("img");
      image.src = URL.createObjectURL(file);
      image.alt = "";
      chip.append(image);
    }
    const name = document.createElement("span");
    name.textContent = file.name;
    name.title = file.name;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "\u00d7";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.addEventListener("click", () => {
      attachments = attachments.filter((other) => other !== file);
      render();
      $("text").focus();
    });
    chip.append(name, remove);
    return chip;
  }));
}

function send(text, files = []) {
  if ((!text.trim() && !files.length) || chat.pending || !connected) return;
  chat.items.push({ kind: "me", text, files: files.map((file) => file.name) });
  submit(text, files);
}

async function submit(text, files = []) {
  chat.pending = { id: "", status: "queued", started: Date.now() };
  save();
  render();
  try {
    let id;
    if (files.length) {
      const form = new FormData();
      form.append("text", text);
      form.append("link", link);
      form.append("session_id", chat.sessionId);
      for (const file of files) form.append("files", file, file.name);
      ({ message_id: id } = await call("/messages", { method: "POST", body: form }));
    } else {
      ({ message_id: id } = await post("/messages", { text, link, session_id: chat.sessionId }));
    }
    chat.pending.id = id;
    save();
    poll();
  } catch (error) {
    chat.pending = null;
    if (error.kind === "relink") error.message = "This browser was linked to another Codee user. Try again.";
    failed(error.message, text, files);
    if (error.kind === "signin" || error.kind === "voiceoff") showProblem(error);
    if (error.kind === "relink") connect();
  }
}

function failed(message, retryText, files = []) {
  const item = { kind: "error", text: message, retry: retryText };
  if (files.length) failedFiles.set(item, files);
  chat.items.push(item);
  save();
  render();
}

function retry(item) {
  chat.items.splice(chat.items.indexOf(item), 1);
  if (item.retryRecording) upload(unsent.recordingFiles);
  else submit(item.retry, failedFiles.get(item));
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
      const answer = reply.answer || "Codee finished without an answer.";
      chat.items.push({ kind: "bot", text: answer });
      if (speakerOn) readAloud(answer);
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
  if (recording) {
    finishRecording("user");
    return;
  }
  if (reading) {
    stopReading();
    return;
  }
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
  finishRecording("user", false);
  unsent = null;
  stopReading();
  if (chat.pending?.id) {
    post(`/messages/${encodeURIComponent(chat.pending.id)}/cancel`, {}).catch(() => {});
    chat.items.push({ kind: "note", text: "Stopped." });
  }
  clearTimeout(pollTimer);
  archive();
  chat = { id: crypto.randomUUID(), sessionId: "", items: [], pending: null };
  save();
  render();
  $("text").focus();
}

// --- History ----------------------------------------------------------------

function archive() {
  if (!chat.items.length) return;
  history = history.filter((old) => old.id !== chat.id);
  history.unshift({ id: chat.id, sessionId: chat.sessionId, items: chat.items, updated: Date.now() });
  history.length = Math.min(history.length, HISTORY_SIZE);
  chrome.storage.local.set({ history });
}

function chatTitle(items) {
  const first = items.find((item) => item.kind === "me");
  const text = (first?.text || first?.files?.join(", ") || "Conversation").replace(/\s+/g, " ").trim();
  return text.length > 80 ? `${text.slice(0, 79)}…` : text;
}

function openHistory() {
  const ready = canTalk();
  $("historyHint").textContent = !history.length
    ? "No earlier conversations yet. When you click New chat, the current conversation goes here."
    : ready ? "Open a conversation to see its messages and continue it."
      : "Wait until Codee answers, then open a conversation.";
  $("historyList").replaceChildren(...history.map((entry) => {
    const button = document.createElement("button");
    button.type = "button";
    button.disabled = !ready;
    const title = document.createElement("b");
    title.textContent = chatTitle(entry.items);
    const when = document.createElement("small");
    when.textContent = new Date(entry.updated).toLocaleString();
    button.append(title, when);
    button.addEventListener("click", () => openChat(entry));
    const row = document.createElement("li");
    row.append(button);
    return row;
  }));
  showPage("history", true);
  $("historyBack").focus();
}

function openChat(entry) {
  if (!canTalk()) return;
  stopReading();
  archive();
  history = history.filter((old) => old.id !== entry.id);
  chrome.storage.local.set({ history });
  chat = { id: entry.id, sessionId: entry.sessionId, items: entry.items, pending: null };
  save();
  showPage("history", false);
  render();
  $("text").focus();
}

// --- Recording --------------------------------------------------------------

// ?maxSeconds=N shortens the limit for tests.
const MAX_RECORDING_MS = (Number(new URLSearchParams(location.search).get("maxSeconds")) || 600) * 1000;
const PICKER_CANCELLED = "The recording did not start: you closed the Chrome picker. Click Record again and select the Chrome window. To record only this tab, select Tab in the menu next to Record.";
const PICKED_TAB = "The recording did not start: you selected one tab in the picker. To record a tab, select Tab in the menu next to Record. To record all your tabs, click Record again and select the Chrome window.";
const NOT_GRANTED = "Chrome lets Codee record a tab only after you click the Codee icon on it or press its shortcut.";
const CANNOT_RECORD = "Codee cannot record this kind of page (chrome:// pages, the Chrome Web Store and other extensions). Open a website tab.";
// What Record captures (NIM-49837), kept in chrome.storage.local "recordMode":
// "tab" records the target tab with no picker, "choose" opens the Chrome picker.
const RECORD_MODES = ["tab", "choose"];
const SYSTEM_DENIED = "The recording did not start: the system does not let Chrome record the screen. Give Chrome the Screen Recording permission in the system settings, then click Record again.";
const MIME_TYPES = ["video/webm;codecs=vp9,opus", "video/webm;codecs=vp8,opus"];
// The note for each stop reason; "user" has none.
const STOP_NOTES = {
  limit: `The recording reached ${MAX_RECORDING_MS % 60000 ? `${MAX_RECORDING_MS / 1000} seconds` : `${MAX_RECORDING_MS / 60000} minutes`} and was sent.`,
  capture_ended: "The recording stopped because Chrome stopped sharing. Codee got the part before that.",
};
// chrome.storage.local "lostRecording" is set while a recording runs or goes up: a closed panel loses it.
const LOST_NOTES = {
  recording: "The last recording was not sent: the panel was closed during it.",
  sending: "The last recording was not sent: the panel was closed while it was sent.",
};

let speakerOn = true;
let opening = false; // the capture is not ready yet
let recording = null;
let sending = null; // { started } while the upload runs
let unsent = null; // { upload, item }: the recording that Try again sends again
let reading = null;
let needMic = false;
let shortcut = ""; // the Chrome shortcut of the record command, empty when there is none
let recordMode = "tab";
let recordBar = ""; // grant or unreadable: why the last Tab recording did not start
let lastCommand = 0; // the last shortcut press this panel did

async function recordClick(tabId = null) {
  if (recording) {
    finishRecording("user");
    return;
  }
  stopReading();
  if (!connected || chat.pending || sending || opening) return;
  opening = true;
  recordBar = "";
  const mode = recordMode;
  render();
  try {
    let tab = tabId ? await chrome.tabs.get(tabId) : await targetTab();
    if (mode === "tab" && cannotRead(tab?.url)) {
      recordBar = "unreadable";
      return;
    }
    const streams = await capture(mode, tab.id);
    if (!streams) return;
    if (mode === "choose") {
      // The active tab after the picker: the user can switch tabs while it is open.
      [tab] = await chrome.tabs.query({ active: true, windowId: tab.windowId });
    }
    startRecording(tab, streams, mode);
  } catch (error) {
    failed(`Codee could not start the recording. ${error.message}`);
  } finally {
    opening = false;
    render();
  }
}

// The microphone and the picture: of one tab ("tab"), or of the window or the screen the user selects
// in the Chrome picker ("choose", NIM-49767), which shows every tab the user opens.
// Null when Chrome refuses one or the user closes the picker: a bar or a note says why.
async function capture(mode, tabId) {
  let mic;
  try {
    mic = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (error) {
    // A side panel cannot show the Chrome prompt: getUserMedia fails at once.
    if (error.name === "NotAllowedError") needMic = true;
    else failed("Chrome found no microphone. Connect one and try again.");
    return null;
  }
  needMic = false;
  const stopMic = () => mic.getTracks().forEach((track) => track.stop());
  if (mode === "tab") return captureTab(tabId, mic, stopMic);
  try {
    // ponytail: no window sound; Chrome gives sound only for a tab or a screen.
    const screen = await navigator.mediaDevices.getDisplayMedia({
      video: { displaySurface: "window", width: { max: 1920 }, height: { max: 1080 }, frameRate: { max: 15 } },
      audio: false,
    });
    // A tab ("browser") gives a video with no tab switches; a window or the entire screen shows them.
    if (screen.getVideoTracks()[0]?.getSettings().displaySurface === "browser") {
      screen.getTracks().forEach((track) => track.stop());
      stopMic();
      note(PICKED_TAB);
      return null;
    }
    return { mic, screen };
  } catch (error) {
    stopMic();
    // Cancel in the picker, or macOS with no Screen Recording permission ("Permission denied by system").
    if (error.name === "NotAllowedError") {
      note(/system/i.test(error.message) ? SYSTEM_DENIED : PICKER_CANCELLED);
      return null;
    }
    throw error;
  }
}

// The tab picture and sound with no picker. Chrome allows it only after an icon click or a
// shortcut press on that tab.
async function captureTab(tabId, mic, stopMic) {
  let streamId;
  try {
    streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
  } catch (error) {
    stopMic();
    // "Extension has not been invoked for the current page": no icon click or shortcut on this tab.
    if (!/invoked/i.test(error.message)) throw error;
    await readShortcut();
    recordBar = "grant";
    return null;
  }
  const source = { chromeMediaSource: "tab", chromeMediaSourceId: streamId };
  try {
    const screen = await navigator.mediaDevices.getUserMedia({
      audio: { mandatory: source },
      // Min and max of different shapes: the video follows the page size up to 1920x1080, with no black bars.
      video: { mandatory: { ...source, minWidth: 320, minHeight: 240, maxWidth: 1920, maxHeight: 1080, maxFrameRate: 15 } },
    });
    return { mic, screen };
  } catch (error) {
    stopMic();
    throw error;
  }
}

function note(text) {
  chat.items.push({ kind: "note", text });
  save();
}

function startRecording(tab, streams, mode) {
  const audio = new AudioContext();
  const mix = audio.createMediaStreamDestination();
  if (streams.screen.getAudioTracks().length) {
    const tabSound = audio.createMediaStreamSource(streams.screen);
    tabSound.connect(mix);
    tabSound.connect(audio.destination); // tab capture mutes the tab: the user still hears it
  }
  audio.createMediaStreamSource(streams.mic).connect(mix);
  const [video] = streams.screen.getVideoTracks();
  const recorder = new MediaRecorder(
    new MediaStream([video, ...mix.stream.getAudioTracks()]),
    { mimeType: MIME_TYPES.find((type) => MediaRecorder.isTypeSupported(type)), videoBitsPerSecond: 1500000, audioBitsPerSecond: 96000 },
  );
  const rec = {
    mode, tabId: tab.id, windowId: tab.windowId, url: tab.url, recorder, audio, chunks: [], events: [], ports: new Set(), overlaid: false,
    tabs: new Map([[tab.id, { url: tab.url, title: tab.title }]]), collected: new Map(),
    started: Date.now(), ended: 0, reason: "", send: false, timer: 0,
  };
  // "Stop sharing" on the Chrome bar, or the window closed.
  video.onended = () => {
    if (recording === rec) finishRecording("capture_ended");
  };
  recorder.ondataavailable = (event) => {
    if (event.data.size) rec.chunks.push(event.data);
  };
  recorder.onstart = () => {
    rec.started = Date.now(); // time zero of every event
    rec.timer = setTimeout(() => finishRecording("limit"), MAX_RECORDING_MS);
    rec.events.push({ t: 0, type: "start", url: rec.url }); // the overlay adds the viewport
    addOverlay(rec);
  };
  recorder.onstop = () => {
    [...streams.mic.getTracks(), ...streams.screen.getTracks()].forEach((track) => track.stop());
    audio.close();
    if (rec.send) sendRecording(rec);
  };
  recording = rec;
  syncDebugger();
  chrome.storage.local.set({ lostRecording: "recording" });
  recorder.start(1000);
}

// send = false drops the recording (Discard, New chat).
function finishRecording(reason, send = true) {
  const rec = recording;
  if (!rec) return;
  recording = null;
  clearTimeout(rec.timer);
  rec.ended = Date.now();
  rec.reason = reason;
  rec.send = send;
  rec.ports.forEach((port) => port.disconnect()); // the overlay removes itself
  if (send) {
    collectPageData(rec);
    logEvent(rec, { type: "stop", reason });
    sending = { started: Date.now() }; // the upload starts when the recorder gives the last chunk
    chrome.storage.local.set({ lostRecording: "sending" });
  } else {
    chrome.storage.local.remove("lostRecording");
  }
  rec.recorder.stop();
  syncDebugger(); // back to the active tab
  render();
}

// The user opened another tab of the recorded window: the overlay, the events and the debugger
// go to that tab. The overlay of the old tab removes itself when its port disconnects.
async function followTab(rec, tabId) {
  if (rec.tabId === tabId) return;
  rec.ports.forEach((port) => port.disconnect());
  rec.ports.clear();
  rec.tabId = tabId;
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (!tab || recording !== rec || rec.tabId !== tabId) return;
  rec.url = tab.url;
  rec.tabs.set(tabId, { url: tab.url, title: tab.title });
  logEvent(rec, { type: "tab", url: short(tab.url || ""), title: short(tab.title || "") });
  syncDebugger();
  addOverlay(rec);
}

// All events of a recording join its log here: the panel's and the page overlay's (NIM-49492).
function logEvent(rec, event, time = Date.now()) {
  rec.events.push({ t: Math.max(0, Math.round(time - rec.started)), ...event });
}

// The page overlay (record.js) of the recorded tab, on a "record" port. The panel opens the
// port, so the panel is its only other end: a closed panel removes the overlay.
async function addOverlay(rec) {
  try {
    await chrome.scripting.executeScript({ target: { tabId: rec.tabId }, files: ["page.js", "record.js"] });
  } catch {
    return; // the page is not readable or is loading: the next "complete" tries again
  }
  const port = chrome.tabs.connect(rec.tabId, { name: "record", frameId: 0 });
  if (recording !== rec) {
    port.disconnect(); // the recording ended during the injection: the overlay removes itself
    return;
  }
  rec.ports.add(port);
  port.postMessage({ started: rec.started });
  port.onDisconnect.addListener(() => rec.ports.delete(port));
  port.onMessage.addListener((message) => {
    if (message.stop && recording === rec) finishRecording("user");
    for (const { at, ...event } of message.events || []) {
      // The first start of the overlay gives the viewport of the start at time zero.
      if (event.type === "start" && !rec.overlaid) Object.assign(rec.events[0], event);
      else logEvent(rec, event, at);
      if (event.type === "start") rec.overlaid = true;
    }
  });
}

function short(text) {
  return text.length > 300 ? `${text.slice(0, 300)}…` : text;
}

// The console errors and the failed or slow requests of the recorded tab since the start.
// Called before resetPageData clears the lists, at a tab switch and at Stop. On a return to a tab,
// the debugger replays its old console messages: "collected" keeps them out of the log twice.
function collectPageData(rec) {
  if (!rec || debugState !== "attached") return;
  const since = Math.max(rec.started, rec.collected.get(debugTabId) || 0);
  rec.collected.set(debugTabId, Date.now());
  for (const entry of pageData.console) {
    if (entry.level !== "error" || entry.time < since) continue;
    logEvent(rec, { type: "console", level: "error", text: short(entry.text), url: short(entry.url), line: entry.line }, entry.time);
  }
  for (const request of pageData.requests) {
    const time = request.wall * 1000;
    if (time < since || !(request.error || request.status >= 400 || request.ms >= 2000)) continue;
    const { method, status, ms, error } = request;
    logEvent(rec, { type: "request", method, url: short(request.url), status, ms, error }, time);
  }
}

// From the debugger Page events: tabs.onUpdated gives "loading" for pushState too, so it cannot
// tell a new document from a new URL of the same document.
function navigated(url, kind) {
  const rec = recording;
  if (!rec || rec.tabId !== debugTabId) return;
  rec.url = url;
  const tab = rec.tabs.get(rec.tabId); // followTab adds the entry after an await
  if (tab) tab.url = url;
  logEvent(rec, { type: "navigate", url: short(url), kind });
}

async function sendRecording(rec) {
  const tab = await chrome.tabs.get(rec.tabId).catch(() => null); // the tab was closed
  const { speechLanguage: language = "" } = await chrome.storage.local.get("speechLanguage");
  const duration = rec.ended - rec.started;
  const log = {
    version: 1,
    started: new Date(rec.started).toISOString(),
    duration_ms: duration,
    stop_reason: rec.reason,
    speech_language: language,
    page: { url: tab?.url || rec.url, title: tab?.title || "", user_agent: navigator.userAgent, language: navigator.language },
    capture: rec.mode, // tab, or "choose": the window or the screen from the Chrome picker
    // The tabs that were on the screen, in the order of the first switch to each.
    tabs: [...rec.tabs.values()],
    events: rec.events.sort((a, b) => a.t - b.t),
  };
  unsent = null;
  chat.items.push({ kind: "me", text: `Screen recording, ${clock(Date.now() - duration)}`, video: true });
  if (STOP_NOTES[rec.reason]) chat.items.push({ kind: "note", text: STOP_NOTES[rec.reason] });
  save();
  upload({ video: new Blob(rec.chunks, { type: rec.recorder.mimeType }), events: JSON.stringify(log), language });
}

async function upload(recordingFiles) {
  const startChat = chat; // New chat makes a new object
  sending = { started: Date.now() };
  render();
  const form = new FormData();
  form.append("video", recordingFiles.video, "recording.webm");
  form.append("events", new Blob([recordingFiles.events], { type: "application/json" }), "events.json");
  form.append("link", link);
  form.append("session_id", chat.sessionId);
  form.append("language", recordingFiles.language);
  let id;
  try {
    ({ message_id: id } = await call("/recordings", { method: "POST", body: form }));
  } catch (error) {
    sending = null;
    chrome.storage.local.remove("lostRecording");
    if (chat !== startChat) return render();
    if (error.kind === "relink") error.message = "This browser was linked to another Codee user. Try again.";
    const tooLarge = error.status === 413; // sending it again does not help
    const item = { kind: "error", text: tooLarge ? error.message : `The recording was not sent. ${error.message}`, retryRecording: !tooLarge };
    unsent = tooLarge ? null : { recordingFiles, item };
    chat.items.push(item);
    save();
    render();
    if (error.kind === "signin" || error.kind === "voiceoff") showProblem(error);
    if (error.kind === "relink") connect();
    return;
  }
  sending = null;
  chrome.storage.local.remove("lostRecording");
  if (chat !== startChat) {
    post(`/messages/${encodeURIComponent(id)}/cancel`, {}).catch(() => {});
    return render();
  }
  chat.pending = { id, status: "queued", started: Date.now() };
  save();
  render();
  poll();
}

async function readShortcut() {
  const commands = await chrome.commands.getAll();
  shortcut = commands.find((command) => command.name === "record")?.shortcut || "";
}

// The record shortcut (background.js): start or stop the recording of that tab, in the selected mode.
function shortcutPressed(command) {
  if (!command || command.at === lastCommand) return;
  lastCommand = command.at;
  chrome.storage.session.remove("recordCommand");
  recordClick(command.tabId);
}

// --- Settings ---------------------------------------------------------------

// Speech language goes with every recording (sendRecording), so the agent does not guess it.
async function openSettings() {
  const { speechLanguage = "" } = await chrome.storage.local.get("speechLanguage");
  const select = $("language");
  const listed = [...select.options].some((option) => option.value === speechLanguage);
  select.value = listed ? speechLanguage : "other";
  $("languageCode").value = listed ? "" : speechLanguage;
  showCode(false);
  await readShortcut();
  const key = $("shortcutKey");
  key.textContent = shortcut || "No shortcut yet";
  key.classList.toggle("none", !shortcut);
  $("shortcutChange").textContent = shortcut ? "Change" : "Set a shortcut";
  showPage("settings", true);
  select.focus();
}

// Settings and History cover the chat.
function showPage(id, open) {
  $(id).hidden = !open;
  for (const node of document.querySelectorAll("body > header, body > main, body > footer")) node.hidden = open;
  if (!open) $(`${id}Open`).focus();
}

function showCode(error) {
  $("codeRow").hidden = $("language").value !== "other";
  const hint = $("codeHint");
  hint.textContent = error ? "Type a 2-letter language code, for example it" : "Two letters (ISO 639-1).";
  hint.classList.toggle("error", error);
  $("languageCode").setAttribute("aria-invalid", String(error));
}

function languageChanged() {
  const value = $("language").value;
  showCode(false);
  if (value !== "other") chrome.storage.local.set({ speechLanguage: value });
  else if (/^[a-z]{2}$/i.test($("languageCode").value)) codeChanged();
  else $("languageCode").focus();
}

// A bad code is not saved: the last good value stays.
function codeChanged() {
  const code = $("languageCode").value.trim().toLowerCase();
  const good = /^[a-z]{2}$/.test(code);
  showCode(!good && code.length > 0);
  if (good) chrome.storage.local.set({ speechLanguage: code });
}

// --- Voice ------------------------------------------------------------------

// The first part is short, so the first sound comes in about 4 seconds. Each next
// part downloads while the current one plays (1500 characters take about 12 seconds).
function speechParts(text) {
  const parts = [];
  let part = "";
  const limit = () => (parts.length ? 1500 : 400);
  const close = () => {
    if (part.trim()) parts.push(part.trim());
    part = "";
  };
  // Each piece is a sentence or a line with its end space.
  for (let piece of text.split(/(?<=[.!?]\s|\n)/)) {
    if (part.length + piece.length > limit()) close();
    while (piece.length > limit()) {
      // One sentence longer than a part: cut it at a space.
      const space = piece.lastIndexOf(" ", limit());
      const cut = space > 0 ? space : limit();
      part = piece.slice(0, cut);
      close();
      piece = piece.slice(cut);
    }
    part += piece;
  }
  close();
  // The server removes code fences too: a part of only fence lines gets 400.
  return parts.filter((item) => /[\p{L}\p{N}]/u.test(item.replace(/^\s*(```|~~~).*$/gm, "")));
}

async function readAloud(text) {
  stopReading();
  const parts = speechParts(text);
  if (!parts.length) return;
  const run = { audio: new Audio(), stopped: false, stop: () => {} };
  reading = run;
  render();
  const download = (part) => {
    const request = post("/speech", { text: part }, { audio: true });
    request.catch(() => {}); // the loop handles the error when it waits for this part
    return request;
  };
  let next = download(parts[0]);
  try {
    for (let index = 0; index < parts.length && !run.stopped; index++) {
      const audio = await next;
      next = index + 1 < parts.length ? download(parts[index + 1]) : null;
      if (!run.stopped) await play(run, audio);
    }
  } catch (error) {
    // NotAllowedError: Chrome blocks sound before the first click in the panel.
    if (!run.stopped && error.name !== "NotAllowedError") {
      failed(`Codee could not read the answer aloud. ${error.message}`);
    }
  } finally {
    if (reading === run) {
      reading = null;
      render();
    }
  }
}

function play(run, audio) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(audio);
    const done = (error) => {
      URL.revokeObjectURL(url);
      run.stop = () => {};
      if (error) reject(error);
      else resolve();
    };
    run.stop = () => {
      run.audio.pause();
      done();
    };
    run.audio.onended = () => done();
    run.audio.onerror = () => done(new Error("The sound did not play."));
    run.audio.src = url;
    run.audio.play().catch(done);
  });
}

function stopReading() {
  if (!reading) return;
  reading.stopped = true;
  reading.stop();
  reading = null;
  render();
}

function toggleSpeaker() {
  speakerOn = !speakerOn;
  chrome.storage.local.set({ speakerOn });
  if (!speakerOn) stopReading();
  render();
}

function allowMic() {
  // mic.html goes back to this tab when it closes; Chrome would show the last tab.
  chrome.tabs.create({ url: chrome.runtime.getURL(`mic.html?back=${targetId ?? ""}`) });
}

// --- Page data (debugger) ---------------------------------------------------

const DEBUG_STOPPED = "Debugging was stopped, so Codee cannot read the console and network.";
const CANNOT_READ = "Codee cannot read this kind of page (chrome:// pages, the Chrome Web Store and other extensions).";
const NO_FILE_ACCESS = "Codee cannot read files on this computer. In the extension details, turn on \"Allow access to file URLs\".";
// ponytail: fixed cap per list, the oldest go first; the CLI shows only the newest anyway.
const MAX_KEPT = 1000;
// The CLI shows 500 characters; the cap keeps a result far below the 20 MB limit of the plugin.
const MAX_TEXT_KEPT = 2000;

function cut(text) {
  return text.length > MAX_TEXT_KEPT ? `${text.slice(0, MAX_TEXT_KEPT)}…` : text;
}

let debugTabId = null;
let debugState = "off"; // off, attached or stopped (Cancel on the Chrome bar)
let debugError = "";
let debugPort = null;
let debugChain = Promise.resolve();
let mainFrameId = "";
let targetUnreadable = false;
// Since the last main-frame navigation, or since the attach.
let pageData = { requests: [], console: [], captureStart: "" };
let requestById = new Map();

function cannotRead(url) {
  return !/^(https?|file):/.test(url || "")
    || /^https:\/\/(chromewebstore\.google\.com|chrome\.google\.com\/webstore)/.test(url);
}

// background.js detaches when this port disconnects, that is when the panel closes.
function openDebugPort() {
  debugPort = chrome.runtime.connect({ name: "debugger" });
  if (debugState === "attached") debugPort.postMessage({ tabId: debugTabId });
  // The service worker stopped: connect again, so it can still detach.
  debugPort.onDisconnect.addListener(openDebugPort);
}

function resetPageData() {
  collectPageData(recording); // a reload of the recorded tab must not lose its events
  pageData = { requests: [], console: [], captureStart: new Date().toISOString() };
  requestById = new Map();
}

function keep(list, item) {
  list.push(item);
  if (list.length > MAX_KEPT) requestById.delete(list.shift().id);
}

// One attach at a time, in call order.
function syncDebugger() {
  debugChain = debugChain.then(attachTarget).catch((error) => {
    debugError = error.message;
    render();
  });
}

async function attachTarget() {
  if (!connected) return;
  let tab = null;
  try {
    tab = await targetTab();
  } catch {
    // the fixed tab was closed
  }
  targetUnreadable = Boolean(tab) && cannotRead(tab.url);
  // During a recording the debugger stays on the recorded tab (the active tab of the recorded
  // window), so the log agrees with the video.
  if (recording) tab = await chrome.tabs.get(recording.tabId).catch(() => null);
  const tabId = tab?.id ?? null;
  const unreadable = Boolean(tab) && cannotRead(tab.url);
  if (debugState === "stopped" || (debugState === "attached" && tabId === debugTabId && !unreadable)) {
    render();
    return;
  }
  if (debugState === "attached") {
    collectPageData(recording); // the panel moves to another tab
    debugState = "off";
    await chrome.debugger.detach({ tabId: debugTabId }).catch(() => {});
  }
  debugTabId = tabId;
  debugError = "";
  resetPageData();
  debugPort.postMessage({ tabId: null });
  if (tabId === null || unreadable) {
    render();
    return;
  }
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
  } catch (error) {
    // "Already attached": the panel opened again before background.js detached.
    if (!/already attached/i.test(error.message)) throw error;
  }
  debugState = "attached";
  debugPort.postMessage({ tabId });
  try {
    // Runtime and Log also send the messages that the page wrote before the attach.
    for (const domain of ["Page", "Network", "Runtime", "Log"]) {
      await chrome.debugger.sendCommand({ tabId }, `${domain}.enable`);
    }
    const { frameTree } = await chrome.debugger.sendCommand({ tabId }, "Page.getFrameTree");
    mainFrameId = frameTree.frame.id;
  } catch (error) {
    // Info and console must not answer empty lists for a tab that sends no events.
    debugState = "off";
    await chrome.debugger.detach({ tabId }).catch(() => {});
    throw error;
  }
  render();
}

function reconnectDebugger() {
  debugState = "off";
  syncDebugger();
}

function debuggerDetached(source, reason) {
  if (source.tabId !== debugTabId || debugState !== "attached") return;
  debugState = reason === "canceled_by_user" ? "stopped" : "off";
  if (debugState === "off") syncDebugger(); // for example, the page went to chrome://
  render();
}

chrome.debugger.onDetach.addListener(debuggerDetached);

function remoteText(value) {
  if (value.value !== undefined) return typeof value.value === "string" ? value.value : JSON.stringify(value.value);
  if (value.unserializableValue) return value.unserializableValue;
  const properties = value.preview?.properties;
  if (properties && value.subtype !== "error") {
    const inner = properties.map((property) => `${property.name}: ${property.value}`).join(", ");
    return value.subtype === "array" ? `[${inner}]` : `{${inner}}`;
  }
  return value.description ?? value.type;
}

const LEVELS = { warning: "warn", verbose: "debug", assert: "error" };

const DEBUGGER_EVENTS = {
  "Network.requestWillBeSent"(params) {
    if (params.redirectResponse) {
      const hop = requestById.get(params.requestId);
      if (hop) {
        hop.status = params.redirectResponse.status;
        hop.mime = params.redirectResponse.mimeType;
        hop.ms = Math.round((params.timestamp - hop.start) * 1000);
      }
    } else if (params.type === "Document" && params.frameId === mainFrameId
      && params.requestId === params.loaderId) {
      resetPageData(); // a new page in the tab
    }
    const request = {
      id: params.requestId, start: params.timestamp, wall: params.wallTime, method: params.request.method, url: cut(params.request.url),
      type: params.type || "", status: 0, mime: "", size: 0, ms: 0, error: "",
    };
    requestById.set(request.id, request);
    keep(pageData.requests, request);
  },
  "Network.responseReceived"(params) {
    const request = requestById.get(params.requestId);
    if (!request) return;
    request.status = params.response.status;
    request.mime = params.response.mimeType;
  },
  "Network.loadingFinished"(params) {
    const request = requestById.get(params.requestId);
    if (!request) return;
    request.size = params.encodedDataLength;
    request.ms = Math.round((params.timestamp - request.start) * 1000);
  },
  "Network.loadingFailed"(params) {
    const request = requestById.get(params.requestId);
    if (!request) return;
    request.ms = Math.round((params.timestamp - request.start) * 1000);
    request.error = [
      params.errorText,
      params.blockedReason && `blocked: ${params.blockedReason}`,
      params.corsErrorStatus && `CORS: ${params.corsErrorStatus.corsError}`,
    ].filter(Boolean).join(", ");
  },
  "Page.frameNavigated"(params) {
    if (params.frame.parentId) return;
    mainFrameId = params.frame.id;
    navigated(params.frame.url, "load");
  },
  "Page.navigatedWithinDocument"(params) {
    if (params.frameId === mainFrameId) navigated(params.url, "url");
  },
  "Runtime.consoleAPICalled"(params) {
    const frame = params.stackTrace?.callFrames?.[0];
    keep(pageData.console, {
      time: params.timestamp, level: LEVELS[params.type] || params.type, source: "console",
      text: cut(params.args.map(remoteText).join(" ")), url: cut(frame?.url || ""), line: frame ? frame.lineNumber + 1 : "",
    });
  },
  "Runtime.exceptionThrown"(params) {
    const details = params.exceptionDetails;
    keep(pageData.console, {
      time: params.timestamp, level: "error", source: "exception",
      text: cut(details.exception?.description || details.text), url: cut(details.url || ""),
      line: details.url ? details.lineNumber + 1 : "",
    });
  },
  "Log.entryAdded"(params) {
    const entry = params.entry;
    keep(pageData.console, {
      time: entry.timestamp, level: LEVELS[entry.level] || entry.level, source: "browser",
      text: cut(entry.text), url: cut(entry.url || ""), line: entry.lineNumber === undefined ? "" : entry.lineNumber + 1,
    });
  },
};

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (source.tabId === debugTabId && debugState === "attached") DEBUGGER_EVENTS[method]?.(params);
});

// --- Browser commands -------------------------------------------------------

async function readableTab() {
  const tab = await targetTab().catch(() => null);
  if (!tab) throw new Error("No tab is open in the window of the Codee panel.");
  if (cannotRead(tab.url)) throw new Error(CANNOT_READ);
  if (tab.url.startsWith("file:") && !(await chrome.extension.isAllowedFileSchemeAccess())) {
    throw new Error(NO_FILE_ACCESS);
  }
  return tab;
}

function debuggerReady(tab) {
  if (debugState === "stopped") throw new Error(DEBUG_STOPPED);
  if (debugState !== "attached" || debugTabId !== tab.id) {
    throw new Error(`Codee could not connect to this tab${debugError ? `: ${debugError}` : ""}. Try again.`);
  }
}

async function inTab(tabId, func) {
  const [frame] = await chrome.scripting.executeScript({ target: { tabId }, func });
  return frame.result;
}

// Runs a command of page.js in the top frame of the tab.
async function inPage(tabId, name, args = {}) {
  await chrome.scripting.executeScript({ target: { tabId }, files: ["page.js"] });
  const [frame] = await chrome.scripting.executeScript({
    target: { tabId },
    func: (commandName, commandArgs) => globalThis.codeePage[commandName](commandArgs),
    args: [name, args],
  });
  if (frame.result?.error) throw new Error(frame.result.error);
  return frame.result;
}

async function pageCommand(name, args) {
  const tab = await readableTab();
  const result = await inPage(tab.id, name, args);
  if ("total" in result) setHighlights(tab.id, result.total);
  return result;
}

async function screenshot() {
  const tab = await readableTab();
  // Chrome captures the active tab of the window: the PNG and the URL must be of one tab.
  if (!tab.active) throw new Error("Codee can take a screenshot only of the tab that is open on the screen.");
  const image = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
  const view = await inTab(tab.id, () => ({ width: innerWidth, height: innerHeight, dpr: devicePixelRatio }));
  return { url: tab.url, title: tab.title, ...view, png: image.slice(image.indexOf(",") + 1) };
}

async function info() {
  const tab = await readableTab();
  debuggerReady(tab);
  const page = await inTab(tab.id, () => ({
    userAgent: navigator.userAgent,
    language: navigator.language,
    platform: navigator.userAgentData?.platform || navigator.platform,
    width: innerWidth,
    height: innerHeight,
  }));
  const requests = pageData.requests.map(({ id, start, wall, ...request }) => request);
  return { url: tab.url, title: tab.title, ...page, captureStart: pageData.captureStart, requests };
}

async function readConsole() {
  debuggerReady(await readableTab());
  return { entries: [...pageData.console] };
}

function counted(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

// Each command shows as a grey line in the chat, so the user knows what Codee read.
const COMMANDS = {
  query: {
    icon: "🔎",
    what: "read the page elements",
    run: (args) => pageCommand("query", args),
    line: (result, args) => `Looked for ${args.selector}: ${counted(result.count, "element")}`,
  },
  structure: {
    icon: "🧭",
    what: "read the page outline",
    run: () => pageCommand("structure"),
    line: () => "Read the page outline",
  },
  highlight: {
    icon: "🖍",
    what: "mark the page",
    run: (args) => pageCommand("highlight", args),
    line: (result) => `Marked ${counted(result.drawn.length, "part")} of the page`,
  },
  clear: {
    icon: "🧹",
    what: "remove the highlights",
    run: () => pageCommand("clear"),
    line: (result) => `Removed ${counted(result.removed, "highlight")}`,
  },
  screenshot: { icon: "📷", what: "take a screenshot", run: screenshot, line: () => "Took a screenshot of this tab" },
  info: {
    icon: "🌐",
    what: "read the page data",
    run: info,
    line: (result) => {
      const failedCount = result.requests.filter((request) => request.error || request.status >= 400).length;
      return `Read the page data: ${counted(result.requests.length, "request")}`
        + (failedCount ? `, ${failedCount} failed` : "");
    },
  },
  console: {
    icon: "⌨",
    what: "read the console",
    run: readConsole,
    line: (result) => {
      const errors = result.entries.filter((entry) => entry.level === "error").length;
      const warnings = result.entries.filter((entry) => entry.level === "warn").length;
      if (!errors && !warnings) return "Read the console: no errors or warnings";
      return `Read the console: ${[errors && counted(errors, "error"), warnings && counted(warnings, "warning")]
        .filter(Boolean).join(", ")}`;
    },
  },
};

let commandLoop = false;

// Long poll: the plugin answers when the agent sends a command, or after 25 seconds.
async function runCommandLoop() {
  if (commandLoop) return;
  commandLoop = true;
  while (connected) {
    let command = null;
    try {
      ({ command } = await call(`/commands?link=${encodeURIComponent(link)}`));
    } catch (error) {
      if (error.kind === "signin" || error.kind === "voiceoff") showProblem(error);
      else if (error.kind === "relink") await connect();
      else await new Promise((resolve) => setTimeout(resolve, 3000));
      continue;
    }
    if (command) await runCommand(command);
  }
  commandLoop = false;
}

async function runCommand({ id, name, args = {} }) {
  const command = COMMANDS[name];
  let result = null;
  let error = "";
  try {
    if (!command) throw new Error(`The Codee extension does not know the command "${name}". Update the extension.`);
    result = await command.run(args);
  } catch (failure) {
    error = failure.message || String(failure);
  }
  try {
    await post(`/commands/${id}/result`, error ? { error } : { result });
  } catch (failure) {
    // 409: the agent stopped waiting for this command, the line stays as it is.
    if (!error && failure.status !== 409) error = `Codee did not get the result: ${failure.message}`;
  }
  chat.items.push({
    kind: "act",
    icon: command?.icon || "⚠",
    text: error ? `Could not ${command?.what || `run ${name}`}: ${error}` : command.line(result, args),
  });
  save();
  render();
}

// --- Highlights -------------------------------------------------------------

// The boxes that page.js drew on one tab. A reload of the tab removes them.
let highlights = { tabId: null, count: 0 };

function setHighlights(tabId, count) {
  highlights = { tabId, count };
  render();
}

// The panel can open again while boxes are on the page: ask the page.
async function syncHighlights(tab) {
  if (!tab || cannotRead(tab.url)) return;
  try {
    const [frame] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => globalThis.codeePage?.count().total || 0,
    });
    if (frame.result || highlights.tabId === tab.id) setHighlights(tab.id, frame.result);
  } catch {
    // The page is loading or Chrome does not let the extension in.
  }
}

async function clearHighlights() {
  try {
    await inPage(highlights.tabId, "clear");
  } catch {
    // The tab is closed or loading, so the boxes are gone.
  }
  setHighlights(highlights.tabId, 0);
}

// --- View -------------------------------------------------------------------

// Code blocks, code spans, markdown links and bare links: kept as they are, out of the mark rules.
const KEEP_PATTERN = /^[ \t]*```[^\n]*\n([\s\S]*?)^[ \t]*```[ \t]*$|`([^`\n]+)`|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>"'`]+[^\s<>"'`.,;:!?)\]*_])/gm;
const SLOT = /\u0000(\d+)\u0000/;
// Same marks as plain_text in speech.py, but lists keep a bullet.
const MARKS = [
  [/^[ \t]{0,3}#{1,6}\s+/gm, ""],
  [/^[ \t]{0,3}> ?/gm, ""],
  [/^([ \t]*)[-*+]\s+/gm, "$1• "],
  [/(\*{1,3})(\S(?:.*?\S)?)\1/g, "$2"],
  [/(?<!\w)(_{1,3})(\S(?:.*?\S)?)\1(?!\w)/g, "$2"],
  [/`+/g, ""],
];

// Answer text without markdown marks, with clickable links, without HTML from the answer.
function linked(text) {
  const kept = [];
  let plain = text.replace(KEEP_PATTERN, (match, block, code, label, url, bare) => {
    if (url) kept.push({ text: label.replace(/[*_`]/g, ""), url });
    else if (bare) kept.push({ text: bare, url: bare });
    else kept.push({ text: block?.replace(/\n$/, "") ?? code });
    return `\u0000${kept.length - 1}\u0000`;
  });
  for (const [pattern, replacement] of MARKS) plain = plain.replace(pattern, replacement);
  const fragment = document.createDocumentFragment();
  plain.split(SLOT).forEach((part, index) => {
    const item = index % 2 === 0 ? { text: part } : kept[Number(part)];
    if (!item.url) {
      fragment.append(item.text);
      return;
    }
    const anchor = document.createElement("a");
    anchor.href = item.url;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    anchor.textContent = item.text;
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
    if (item.retry || failedFiles.has(item) || (item.retryRecording && unsent?.item === item)) {
      node.append(smallButton("Try again", () => retry(item), !canTalk()));
    }
    return node;
  }
  node.className = { me: "msg me", bot: "msg bot", note: "note", act: "act" }[item.kind];
  if (item.kind === "act") {
    const icon = document.createElement("i");
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = item.icon;
    node.append(icon);
  }
  node.append(item.kind === "bot" ? linked(item.text) : item.video ? `▶ ${item.text}` : item.text);
  if (item.files?.length) {
    const files = document.createElement("span");
    files.className = "files";
    files.textContent = item.files.map((name) => `📎 ${name}`).join("\n");
    node.append(files);
  }
  if (item.kind === "bot") {
    const tools = document.createElement("div");
    tools.className = "tools";
    tools.append(smallButton("Read again", () => readAloud(item.text), Boolean(recording)));
    node.append(tools);
  }
  return node;
}

function smallButton(label, action, disabled = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "small";
  button.textContent = label;
  button.disabled = disabled;
  button.addEventListener("click", action);
  return button;
}

function micBar() {
  const node = document.createElement("div");
  node.className = "bar warn";
  node.setAttribute("role", "alert");
  const text = document.createElement("span");
  text.textContent = "Chrome needs your permission to use the microphone.";
  node.append(text, smallButton("Allow", allowMic));
  return node;
}

function debugStoppedBar() {
  const node = document.createElement("div");
  node.className = "bar warn";
  node.setAttribute("role", "alert");
  const text = document.createElement("span");
  text.textContent = DEBUG_STOPPED;
  node.append(text, smallButton("Reconnect", reconnectDebugger));
  return node;
}

function highlightsBar() {
  const node = document.createElement("div");
  node.className = "bar info";
  const text = document.createElement("span");
  text.textContent = `${counted(highlights.count, "highlight")} on the page`;
  node.append(text, smallButton("Clear highlights", clearHighlights));
  return node;
}

function unreadableBar() {
  const node = document.createElement("div");
  node.className = "bar info";
  node.textContent = recordBar === "unreadable" ? CANNOT_RECORD : `${CANNOT_READ} Open a website tab.`;
  return node;
}

function grantBar() {
  const node = document.createElement("div");
  node.className = "bar warn";
  node.setAttribute("role", "alert");
  const text = document.createElement("span");
  text.textContent = `${NOT_GRANTED} ${shortcut ? `Press ${shortcut} to record this tab.` : "Codee has no shortcut yet."}`;
  node.append(text);
  if (!shortcut) node.append(smallButton("Set a shortcut", () => chrome.tabs.create({ url: "chrome://extensions/shortcuts" })));
  return node;
}

// The user can send a new message: by text or by voice.
function canTalk() {
  return connected && !chat.pending && !recording && !sending && !opening;
}

const ICONS = {
  speakerOn: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9z"/><path d="M16 9a4 4 0 0 1 0 6M19 6a8 8 0 0 1 0 12"/></svg>',
  gear: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>',
  clip: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5l-8.6 8.6a5 5 0 0 1-7.1-7.1l8.6-8.6a3.4 3.4 0 0 1 4.8 4.8l-8.6 8.6a1.7 1.7 0 0 1-2.4-2.4l7.9-7.9"/></svg>',
  history: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/></svg>',
  speakerOff: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9z"/><path d="M17 10l4 4M21 10l-4 4"/></svg>',
};

function clock(started) {
  const seconds = Math.max(0, Math.floor((Date.now() - started) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function renderLive() {
  const pending = chat.pending;
  // The clock is not in the aria-live text: a screen reader hears only state changes.
  let text = "";
  let started = 0;
  let limit = "";
  if (recording) {
    text = recording.mode === "tab" ? "Recording this tab" : "Recording";
    started = recording.started;
    limit = ` / ${clock(Date.now() - MAX_RECORDING_MS)}`;
  } else if (opening) {
    text = "Starting the recording";
  } else if (sending) {
    text = "Sending the recording";
    started = sending.started;
  } else if (pending && connected) {
    text = pending.status === "running" ? "Codee is working" : "Waiting for a free agent";
    started = pending.started;
  } else if (reading) {
    text = "Reading aloud";
  } else if (connected) {
    text = host ? `Codee sees ${host}` : "";
  }
  if ($("live").textContent !== text) $("live").textContent = text;
  $("clock").textContent = started ? clock(started) + limit : "";
  $("recDot").hidden = !recording;
  $("discard").hidden = !recording;
  $("stop").classList.toggle("solid", Boolean(recording));
  $("stop").hidden = !(recording || reading || (connected && pending?.id));
  if (!pending) $("stop").disabled = false;
}

function render() {
  $("dot").className = connected ? "dot" : "dot off";
  $("state").textContent = connected ? "Connected" : problem?.state || "Connecting";
  $("newChat").hidden = !connected;
  $("historyOpen").hidden = !connected;
  const speaker = $("speaker");
  speaker.hidden = !connected;
  speaker.setAttribute("aria-pressed", String(speakerOn));
  speaker.title = speakerOn ? "Answers are read aloud. Click to turn off." : "Answers are not read aloud. Click to turn on.";
  speaker.innerHTML = speakerOn ? ICONS.speakerOn : ICONS.speakerOff;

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
  if (needMic && connected) log.append(micBar());
  if (connected && recordBar === "grant") log.append(grantBar());
  if (connected && debugState === "stopped") log.append(debugStoppedBar());
  else if (connected && (targetUnreadable || recordBar === "unreadable")) log.append(unreadableBar());
  if (connected && highlights.count && highlights.tabId === targetId) log.append(highlightsBar());
  log.lastElementChild?.scrollIntoView({ block: "end" });

  const text = $("text");
  const ready = canTalk();
  text.disabled = !ready;
  text.placeholder = !connected ? problem?.placeholder || "Connecting"
    : chat.pending ? "Wait for the answer"
      : recording ? "Recording" : sending ? "Wait for the answer" : "Type a message";
  $("send").disabled = !ready;
  const record = $("record");
  record.disabled = !recording && !ready;
  record.classList.toggle("on", Boolean(recording));
  const what = recordMode === "tab" ? "this tab" : "what you choose";
  record.setAttribute("aria-label", recording ? "Stop and send" : `Record ${what}`);
  record.title = recording ? "Stop and send the recording" : `Record ${what} with your voice`;
  $("recordMenu").disabled = Boolean(recording) || opening;
  for (const item of document.querySelectorAll("#recordModes [data-mode]")) {
    item.setAttribute("aria-checked", String(item.dataset.mode === recordMode));
  }
  $("attach").disabled = !ready;
  renderAttachments();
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
    if ((!value.trim() && !attachments.length) || !canTalk()) return;
    const files = attachments;
    attachments = [];
    text.value = "";
    grow();
    send(value, files);
  });
  $("text").addEventListener("keydown", (event) => {
    // Enter sends; Shift and Enter make a new line.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $("form").requestSubmit();
    }
  });
  $("text").addEventListener("input", () => {
    stopReading(); // typing stops the speech
    grow();
  });
  $("record").addEventListener("click", () => recordClick());
  const menu = $("recordModes");
  menu.addEventListener("toggle", (event) => {
    const open = event.newState === "open";
    $("recordMenu").setAttribute("aria-expanded", String(open));
    if (!open) return;
    // Above the chevron; the side panel is narrow, so it opens from the left edge of the button.
    const box = $("recordMenu").getBoundingClientRect();
    menu.style.left = `${Math.max(8, box.left - 30)}px`;
    menu.style.bottom = `${innerHeight - box.top + 6}px`;
    (menu.querySelector('[aria-checked="true"]') || menu.querySelector("button")).focus();
  });
  menu.addEventListener("keydown", (event) => {
    if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
    event.preventDefault();
    const items = [...menu.querySelectorAll("button")];
    const next = items.indexOf(document.activeElement) + (event.key === "ArrowDown" ? 1 : -1);
    items[(next + items.length) % items.length].focus();
  });
  for (const item of menu.querySelectorAll("[data-mode]")) {
    // Selecting a mode starts the recording at once: the user opened the menu to record.
    item.addEventListener("click", () => {
      menu.hidePopover();
      recordMode = item.dataset.mode;
      chrome.storage.local.set({ recordMode });
      render();
      recordClick();
    });
  }
  $("attach").innerHTML = ICONS.clip;
  $("attach").addEventListener("click", () => $("fileInput").click());
  $("fileInput").addEventListener("change", (event) => {
    attach([...event.target.files]);
    event.target.value = "";
  });
  $("text").addEventListener("paste", (event) => {
    const files = [...(event.clipboardData?.files || [])];
    if (!files.length || !canTalk()) return;
    event.preventDefault(); // a pasted screenshot becomes an attachment
    attach(files);
  });
  $("discard").addEventListener("click", () => finishRecording("user", false));
  $("speaker").addEventListener("click", toggleSpeaker);
  $("settingsOpen").innerHTML = ICONS.gear;
  $("settingsOpen").addEventListener("click", openSettings);
  $("settingsBack").addEventListener("click", () => showPage("settings", false));
  $("settings").addEventListener("keydown", (event) => {
    if (event.key === "Escape") showPage("settings", false);
  });
  $("historyOpen").innerHTML = ICONS.history;
  $("historyOpen").addEventListener("click", openHistory);
  $("historyBack").addEventListener("click", () => showPage("history", false));
  $("history").addEventListener("keydown", (event) => {
    if (event.key === "Escape") showPage("history", false);
  });
  $("language").addEventListener("change", languageChanged);
  $("languageCode").addEventListener("input", codeChanged);
  $("languageCode").addEventListener("blur", () => {
    if (!/^[a-z]{2}$/i.test($("languageCode").value.trim())) showCode(true);
  });
  $("shortcutChange").addEventListener("click", () => chrome.tabs.create({ url: "chrome://extensions/shortcuts" }));
  chrome.runtime.onMessage.addListener((message) => {
    // mic.html got the permission: record as if the user clicked Record again.
    if (message?.micAllowed && needMic) {
      needMic = false;
      recordClick();
    }
    shortcutPressed(message?.recordCommand);
  });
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
  const saved = await chrome.storage.local.get(["link", "chat", "speakerOn", "lostRecording", "recordMode", "history"]);
  speakerOn = saved.speakerOn !== false;
  if (RECORD_MODES.includes(saved.recordMode)) recordMode = saved.recordMode;
  if (saved.link) link = saved.link;
  else await newLink();
  if (saved.chat) chat = saved.chat;
  chat.id ||= crypto.randomUUID(); // a chat saved by an older version
  history = saved.history || [];
  if (chat.pending && !chat.pending.id) {
    // The panel closed before Codee took the message.
    chat.pending = null;
    chat.items.push({ kind: "error", text: "The last message was not sent.", retry: chat.items.at(-1)?.text });
    save();
  }
  if (saved.lostRecording) {
    chat.items.push({ kind: "note", text: LOST_NOTES[saved.lostRecording] });
    chrome.storage.local.remove("lostRecording");
    save();
  }
  openDebugPort();
  watchTarget();
  render();
  readShortcut();
  await connect();
  // The shortcut opened this panel: start the recording now that Codee is connected.
  const { recordCommand } = await chrome.storage.session.get("recordCommand");
  if (recordCommand && Date.now() - recordCommand.at < 10000) shortcutPressed(recordCommand);
}

start();
