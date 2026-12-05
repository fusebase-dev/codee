"use strict";
// Side panel: the connection to Codee, the text chat and the voice.
// The routes are in plugins/voice/src/codee_voice/api.py.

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
let chat = { sessionId: "", items: [], pending: null };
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
  chrome.tabs.onActivated.addListener(updateHost);
  chrome.tabs.onUpdated.addListener((tabId, change) => {
    if (change.status === "loading" && tabId === highlights.tabId) setHighlights(tabId, 0);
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
  if (item.retryAudio) transcribe(failedAudio.audio);
  else submit(item.retry);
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
  finishRecording(false);
  stopReading();
  if (chat.pending?.id) post(`/messages/${encodeURIComponent(chat.pending.id)}/cancel`, {}).catch(() => {});
  clearTimeout(pollTimer);
  chat = { sessionId: "", items: [], pending: null };
  save();
  render();
  $("text").focus();
}

// --- Voice ------------------------------------------------------------------

const SILENCE_MS = 1500; // silence after speech that sends the recording
const NO_SPEECH_MS = 8000;
const MAX_RECORDING_MS = 3 * 60 * 1000;
// RMS level of the microphone signal (0 to 1) that counts as speech.
// ponytail: fixed level; measure the room noise first if loud rooms never send.
const SPEECH_LEVEL = 0.02;
const NOT_HEARD = "I did not hear anything. Try again.";

let speakerOn = true;
let opening = false; // getUserMedia is not done yet
let recording = null;
let transcribing = false;
let reading = null;
let needMic = false;
let failedAudio = null; // { audio, item }: the recording that Try again sends again

async function micClick() {
  if (recording) {
    finishRecording();
    return;
  }
  stopReading();
  if (!connected || chat.pending || transcribing || opening) return;
  opening = true;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (error) {
    // A side panel cannot show the Chrome prompt: getUserMedia fails at once.
    if (error.name === "NotAllowedError") needMic = true;
    else failed("Chrome found no microphone. Connect one and try again.");
    render();
    return;
  } finally {
    opening = false;
  }
  needMic = false;
  startRecording(stream);
}

function startRecording(stream) {
  const recorder = new MediaRecorder(stream, { mimeType: "audio/webm;codecs=opus" });
  const audioContext = new AudioContext();
  const analyser = audioContext.createAnalyser();
  analyser.fftSize = 1024;
  audioContext.createMediaStreamSource(stream).connect(analyser);
  const samples = new Float32Array(analyser.fftSize);
  const chunks = [];
  const rec = { recorder, started: Date.now(), heard: false, lastSpeech: 0, levels: [], send: true };

  recorder.ondataavailable = (event) => chunks.push(event.data);
  recorder.onstop = () => {
    stream.getTracks().forEach((track) => track.stop());
    audioContext.close();
    if (rec.send) transcribe(new Blob(chunks, { type: recorder.mimeType }));
  };
  rec.timer = setInterval(() => {
    analyser.getFloatTimeDomainData(samples);
    let sum = 0;
    for (const sample of samples) sum += sample * sample;
    const level = Math.sqrt(sum / samples.length);
    const now = Date.now();
    if (level > SPEECH_LEVEL) {
      rec.heard = true;
      rec.lastSpeech = now;
    }
    rec.levels = [...rec.levels.slice(-5), level];
    if (rec.heard && now - rec.lastSpeech > SILENCE_MS) {
      finishRecording();
    } else if (!rec.heard && now - rec.started > NO_SPEECH_MS) {
      finishRecording(false);
      failed(NOT_HEARD);
    } else if (now - rec.started > MAX_RECORDING_MS) {
      finishRecording();
    } else {
      renderLive();
    }
  }, 50);

  recording = rec;
  recorder.start();
  render();
}

// send = false drops the recording.
function finishRecording(send = true) {
  const rec = recording;
  if (!rec) return;
  recording = null;
  rec.send = send;
  clearInterval(rec.timer);
  transcribing = send; // until onstop gives the audio to transcribe()
  rec.recorder.stop();
  render();
}

async function transcribe(audio) {
  const startChat = chat; // New chat makes a new object
  transcribing = true;
  render();
  const form = new FormData();
  form.append("audio", audio, "speech.webm");
  let text;
  try {
    ({ text } = await call("/transcribe", { method: "POST", body: form }));
  } catch (error) {
    transcribing = false;
    if (chat !== startChat) return render();
    const item = {
      kind: "error", text: `Codee could not turn your speech into text. ${error.message}`, retryAudio: true,
    };
    failedAudio = { audio, item };
    chat.items.push(item);
    save();
    render();
    if (error.kind === "signin" || error.kind === "voiceoff") showProblem(error);
    return;
  }
  transcribing = false;
  failedAudio = null;
  if (chat !== startChat) return render();
  if (text.trim()) send(text);
  else failed(NOT_HEARD);
}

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
  const tabId = tab?.id ?? null;
  targetUnreadable = Boolean(tab) && cannotRead(tab.url);
  if (debugState === "stopped" || (debugState === "attached" && tabId === debugTabId && !targetUnreadable)) {
    render();
    return;
  }
  if (debugState === "attached") {
    debugState = "off";
    await chrome.debugger.detach({ tabId: debugTabId }).catch(() => {});
  }
  debugTabId = tabId;
  debugError = "";
  resetPageData();
  debugPort.postMessage({ tabId: null });
  if (tabId === null || targetUnreadable) {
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
      id: params.requestId, start: params.timestamp, method: params.request.method, url: cut(params.request.url),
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
    if (!params.frame.parentId) mainFrameId = params.frame.id;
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
  const requests = pageData.requests.map(({ id, start, ...request }) => request);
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
    if (item.retry || (item.retryAudio && failedAudio?.item === item)) {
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
  node.append(item.kind === "bot" ? linked(item.text) : item.text);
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
  node.textContent = `${CANNOT_READ} Open a website tab.`;
  return node;
}

// The user can send a new message: by text or by voice.
function canTalk() {
  return connected && !chat.pending && !recording && !transcribing;
}

const ICONS = {
  mic: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>',
  send: '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>',
  speakerOn: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9v6h4l5 4V5L8 9z"/><path d="M16 9a4 4 0 0 1 0 6M19 6a8 8 0 0 1 0 12"/></svg>',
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
  if (recording) {
    text = "Listening. Sends after a short pause, or click to send.";
    started = recording.started;
  } else if (transcribing) {
    text = "Turning your speech into text";
  } else if (pending && connected) {
    text = pending.status === "running" ? "Codee is working" : "Waiting for a free agent";
    started = pending.started;
  } else if (reading) {
    text = "Reading aloud";
  } else if (connected) {
    text = host ? `Codee sees ${host}` : "";
  }
  if ($("live").textContent !== text) $("live").textContent = text;
  $("clock").textContent = started ? clock(started) : "";
  $("meter").hidden = !recording;
  if (recording) {
    $("meter").replaceChildren(...recording.levels.map((level) => {
      const bar = document.createElement("span");
      bar.style.height = `${Math.min(16, 2 + level * 150)}px`;
      return bar;
    }));
  }
  $("stop").hidden = !(reading || (connected && pending?.id));
  if (!pending) $("stop").disabled = false;
}

function render() {
  $("dot").className = connected ? "dot" : "dot off";
  $("state").textContent = connected ? "Connected" : problem?.state || "Connecting";
  $("newChat").hidden = !connected;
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
  if (connected && debugState === "stopped") log.append(debugStoppedBar());
  else if (connected && targetUnreadable) log.append(unreadableBar());
  if (connected && highlights.count && highlights.tabId === targetId) log.append(highlightsBar());
  log.lastElementChild?.scrollIntoView({ block: "end" });

  const text = $("text");
  const ready = canTalk();
  text.disabled = !ready;
  text.placeholder = !connected ? problem?.placeholder || "Connecting"
    : chat.pending ? "Wait for the answer"
      : recording || transcribing ? "Listening" : "Type a message";
  $("send").disabled = !ready;
  const mic = $("mic");
  mic.disabled = !recording && !ready;
  mic.classList.toggle("rec", Boolean(recording));
  mic.setAttribute("aria-label", recording ? "Send now" : "Talk");
  mic.title = recording ? "Send now" : "Click and speak";
  const icon = recording ? ICONS.send : ICONS.mic;
  if (mic.innerHTML !== icon) mic.innerHTML = icon;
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
    if (!value.trim() || !canTalk()) return;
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
  $("text").addEventListener("input", () => {
    stopReading(); // typing stops the speech
    grow();
  });
  $("mic").addEventListener("click", micClick);
  $("speaker").addEventListener("click", toggleSpeaker);
  // mic.html got the permission: record as if the user clicked the microphone again.
  chrome.runtime.onMessage.addListener((message) => {
    if (message?.micAllowed && needMic) {
      needMic = false;
      micClick();
    }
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
  const saved = await chrome.storage.local.get(["link", "chat", "speakerOn"]);
  speakerOn = saved.speakerOn !== false;
  if (saved.link) link = saved.link;
  else await newLink();
  if (saved.chat) chat = saved.chat;
  if (chat.pending && !chat.pending.id) {
    // The panel closed before Codee took the message.
    chat.pending = null;
    chat.items.push({ kind: "error", text: "The last message was not sent.", retry: chat.items.at(-1)?.text });
    save();
  }
  openDebugPort();
  watchTarget();
  render();
  await connect();
}

start();
