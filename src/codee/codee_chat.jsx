// The chat of the admin UI, built on assistant-ui. The state of the page
// (chat_ui.py) has the data: it gives the messages, and gets the actions of the
// user back.
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ActionBarPrimitive, AssistantRuntimeProvider, AttachmentPrimitive, AuiIf,
  ComposerPrimitive, MessagePrimitive, ThreadPrimitive, useAui, useAuiState,
  useExternalStoreRuntime,
} from "@assistant-ui/react";
import { MarkdownTextPrimitive } from "@assistant-ui/react-markdown";
import remarkGfm from "remark-gfm";
import {
  ArrowDown, ArrowUp, Check, ChevronRight, Copy, Paperclip, RotateCcw, Square, X,
} from "lucide-react";

const STATUS = {
  queued: { type: "running" },
  running: { type: "running" },
  done: { type: "complete", reason: "stop" },
  stopped: { type: "incomplete", reason: "cancelled" },
  failed: { type: "incomplete", reason: "error" },
};
const NOT_SENT = "Codee did not get the message. Check your connection, or reload the page to sign in again.";
const STOPPED = "This answer was stopped.";
const EMPTY = "Codee finished without a text answer.";

// The server has the same limits, see lib/attachments.py.
const MAX_FILES = 5;
const MAX_FILE = 20 * 1024 * 1024;
const FILES_TOO_LARGE = "Attach up to 5 files of up to 20 MB each.";

const isOpen = (status) => status === "queued" || status === "running";

function duration(seconds) {
  if (seconds < 60) return `${seconds} s`;
  return `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
}

function toThreadMessage(message) {
  const content = message.text ? [{ type: "text", text: message.text }] : [];
  if (message.role === "user")
    return { id: message.id, role: "user", content, metadata: { custom: message } };
  return {
    id: message.id, role: "assistant", status: STATUS[message.status], content,
    metadata: { custom: message },
  };
}

function Steps() {
  const { seconds, status, started_at, steps } =
    useAuiState((s) => s.message.metadata.custom);
  const running = isOpen(status);
  const [open, setOpen] = useState(false);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);

  if (!running && seconds == null) return null;
  // Codee cannot read the steps of an old message any more: only the time is left.
  if (!running && !steps.length)
    return <p className="cc-note">Worked for {duration(seconds)}</p>;

  const elapsed = Math.max(0, Math.round((now - Date.parse(started_at)) / 1000));
  let label = `Worked for ${duration(seconds)}`;
  if (running) label = status === "queued" ? "Waiting for a free agent" : "Codee is working";
  let shown = running ? steps.slice(-3) : [];
  if (open) shown = steps;
  return (
    <div className="cc-steps" data-running={running || undefined}>
      <button type="button" className="cc-steps-head" aria-expanded={open}
              onClick={() => setOpen(!open)}>
        {running ? <span className="cc-pulse" aria-hidden="true" />
                 : <ChevronRight size={14} className="cc-chevron" />}
        {label}
        <span className="cc-muted">
          {running && ` · ${duration(elapsed)}`}
          {steps.length > 0 && ` · ${steps.length} step${steps.length === 1 ? "" : "s"}`}
        </span>
      </button>
      {shown.length > 0 && (
        <ol className="cc-steps-list">
          {shown.map((step, i) => (
            <li key={steps.length - shown.length + i} data-kind={step.kind}>{step.text}</li>
          ))}
        </ol>
      )}
    </div>
  );
}

// A link in an answer must not close the chat.
const markdown = {
  a: ({ node, ...props }) => <a {...props} target="_blank" rel="noreferrer" />,
};

function AssistantMessage() {
  const { status, error, text } = useAuiState((s) => s.message.metadata.custom);
  return (
    <MessagePrimitive.Root className="cc-assistant">
      <Steps />
      <MessagePrimitive.Parts>
        {() => <MarkdownTextPrimitive className="cc-markdown"
                 remarkPlugins={[remarkGfm]} components={markdown} />}
      </MessagePrimitive.Parts>
      {status === "stopped" && <p className="cc-note">{STOPPED}</p>}
      {status === "done" && !text && <p className="cc-note">{EMPTY}</p>}
      {status === "failed" && (
        <div className="cc-failed">
          <p className="cc-note cc-error">{error}</p>
          <AuiIf condition={(s) => s.message.isLast && s.thread.capabilities.reload}>
            <ActionBarPrimitive.Reload className="cc-button">
              <RotateCcw size={14} /> Send again
            </ActionBarPrimitive.Reload>
          </AuiIf>
        </div>
      )}
      {/* A plain HTTP address has no clipboard. */}
      {status === "done" && text && navigator.clipboard && (
        <ActionBarPrimitive.Root>
          <ActionBarPrimitive.Copy className="cc-icon" aria-label="Copy answer" title="Copy answer">
            <AuiIf condition={(s) => s.message.isCopied}><Check size={15} /></AuiIf>
            <AuiIf condition={(s) => !s.message.isCopied}><Copy size={15} /></AuiIf>
          </ActionBarPrimitive.Copy>
        </ActionBarPrimitive.Root>
      )}
    </MessagePrimitive.Root>
  );
}

function UserMessage() {
  const { files } = useAuiState((s) => s.message.metadata.custom);
  return (
    <MessagePrimitive.Root className="cc-user">
      <div className="cc-bubble">
        {files.length > 0 && (
          <div className="cc-files">
            {files.map((name, i) => (
              <span className="cc-file" key={i} title={name}>
                <Paperclip size={13} /><span className="cc-cut">{name}</span>
              </span>
            ))}
          </div>
        )}
        <MessagePrimitive.Parts />
      </div>
    </MessagePrimitive.Root>
  );
}

let fileCount = 0; // crypto.randomUUID() does not exist on a plain HTTP address
const attachmentAdapter = {
  accept: "*", // "*/*" refuses each file
  // "complete", because the files go with the message. Without this, the thread
  // shows its own copy of the message, also after the server refused it.
  add: async ({ file }) => ({
    id: `file-${++fileCount}`, type: "file", name: file.name, contentType: file.type, file,
    status: { type: "complete" }, content: [],
  }),
  send: async (attachment) => attachment,
  remove: async () => {},
};

function pastedFiles({ clipboardData }) {
  const files = [...clipboardData.files];
  const names = files.map((file) => file.name);
  const lines = clipboardData.getData("text/plain").split(/[\r\n]+/).filter((line) => line.trim());
  // Excel adds a picture of the cells to the text: then the text wins. A file
  // that is copied on the desktop can have its name or path as the text.
  return lines.every((line) => names.some((name) => line.endsWith(name))) ? files : [];
}

function droppedFiles({ dataTransfer }) {
  return [...dataTransfer.items]
    // A browser cannot send a folder.
    .filter((item) => item.kind === "file" && !item.webkitGetAsEntry()?.isDirectory)
    .map((item) => item.getAsFile());
}

// A file can be dropped on each place of the page. Without this, a file that is
// dropped next to the input opens in the tab, and the chat closes.
function useDrop(onFiles) {
  const latest = useRef(onFiles);
  latest.current = onFiles;
  useEffect(() => {
    const onDrag = (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      if (event.type === "drop") latest.current(droppedFiles(event));
    };
    window.addEventListener("dragover", onDrag);
    window.addEventListener("drop", onDrag);
    return () => {
      window.removeEventListener("dragover", onDrag);
      window.removeEventListener("drop", onDrag);
    };
  }, []);
}

function ComposerFile() {
  const name = useAuiState((s) => s.attachment.name);
  return (
    <AttachmentPrimitive.Root className="cc-file" title={name}>
      <Paperclip size={13} /><span className="cc-cut">{name}</span>
      <AttachmentPrimitive.Remove className="cc-icon" aria-label={`Remove ${name}`} title="Remove">
        <X size={13} />
      </AttachmentPrimitive.Remove>
    </AttachmentPrimitive.Root>
  );
}

function Composer({ placeholder, note, noteAction, onNoteAction, children, error, sending, autoFocus }) {
  const aui = useAui();
  const running = useAuiState((s) => s.thread.isRunning);
  const files = useAuiState((s) => s.composer.attachments);
  const tooLarge = files.length > MAX_FILES || files.some(({ file }) => file.size > MAX_FILE);
  const input = useRef(null);
  const [hint, setHint] = useState(false);
  useEffect(() => { if (!running) setHint(false); }, [running]);

  const add = (added) => { for (const file of added) aui.composer.addAttachment(file); };
  useDrop((dropped) => { if (!note) add(dropped); });
  // After a file is added or removed, the user can type or press Enter.
  const shownFiles = useRef(files.length);
  useEffect(() => {
    if (shownFiles.current !== files.length) input.current?.focus();
    shownFiles.current = files.length;
  }, [files.length]);

  if (note)
    return (
      <div className="cc-composer cc-composer-off">
        <span role="status">{note}</span>
        <button type="button" className="cc-button" onClick={() => onNoteAction()}>{noteAction}</button>
      </div>
    );

  const onKeyDown = (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
    if (!running && !sending && !tooLarge) return;
    event.preventDefault(); // Without this, Enter adds a line break.
    setHint(running);
  };
  const onPaste = (event) => {
    const pasted = pastedFiles(event);
    if (!pasted.length) return;
    event.preventDefault();
    add(pasted);
  };
  return (
    <ComposerPrimitive.Root className="cc-composer">
      {files.length > 0 && (
        <div className="cc-files">
          <ComposerPrimitive.Attachments>{() => <ComposerFile />}</ComposerPrimitive.Attachments>
        </div>
      )}
      <ComposerPrimitive.Input ref={input} className="cc-input" rows={1} maxRows={10}
        placeholder={placeholder} aria-label="Message to Codee" autoFocus={autoFocus}
        cancelOnEscape={false} onKeyDown={onKeyDown} addAttachmentOnPaste={false} onPaste={onPaste} />
      <div className="cc-composer-row">
        <ComposerPrimitive.AddAttachment className="cc-icon" aria-label="Attach files" title="Attach files">
          <Paperclip size={17} />
        </ComposerPrimitive.AddAttachment>
        {children}
        <span className="cc-space" />
        {running
          // The button goes away after the click, and the focus with it.
          ? <ComposerPrimitive.Cancel className="cc-send cc-stop" aria-label="Stop Codee" title="Stop"
              onClick={() => input.current?.focus()}>
              <Square size={13} fill="currentColor" />
            </ComposerPrimitive.Cancel>
          : <ComposerPrimitive.Send className="cc-send" aria-label="Send" title="Send"
              disabled={sending || tooLarge}>
              <ArrowUp size={17} />
            </ComposerPrimitive.Send>}
      </div>
      {hint && <p className="cc-note cc-hint" role="status">Codee is answering. Send this after the answer, or press Stop.</p>}
      {sending && <p className="cc-note cc-hint cc-sending" role="status">Sending…</p>}
      {tooLarge && <p className="cc-note cc-hint cc-error" role="alert">{FILES_TOO_LARGE}</p>}
      {error && <p className="cc-note cc-hint cc-error" role="alert">{error}</p>}
    </ComposerPrimitive.Root>
  );
}

// Over HTTP and not as a Reflex event: an event has no reply, and a refused
// message must go back into the input.
async function post(chat, agent, model, text, files) {
  const body = new FormData();
  body.append("chat", chat);
  body.append("agent", agent || "");
  body.append("model", model);
  body.append("text", text);
  for (const file of files) body.append("files", file);
  try {
    const response = await fetch("/chat/api/messages", { method: "POST", body });
    const result = await response.json();
    if (result.chat || result.error) return result;
  } catch { /* no connection, or the sign-in page of the proxy */ }
  return { error: NOT_SENT };
}

function useChatRuntime({ chat, messages, steps, note, agent, model, onOpen, onSent, onStop, onSendAgain }) {
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    onOpen();
    return () => { mounted.current = false; };
  }, []);

  const last = messages.at(-1);
  const isRunning = isOpen(last?.status);
  // The reason of a refused message is not true any more.
  useEffect(() => { if (!isRunning) setError(""); }, [isRunning, note]);

  const thread = useMemo(() => messages.map(toThreadMessage), [messages]);
  const live = useMemo(
    // The steps of the open message come separately, so that a long chat is
    // not sent again each second.
    () => isRunning ? [...thread.slice(0, -1), toThreadMessage({ ...last, steps })] : thread,
    [thread, isRunning, last, steps]);

  const runtime = useExternalStoreRuntime({
    messages: live,
    isRunning,
    convertMessage: (message) => message,
    onNew: async (message) => {
      const text = message.content.map((part) => part.text).join("\n");
      const files = message.attachments.map((attachment) => attachment.file);
      setError("");
      setSending(true);
      const result = await post(chat, agent, model, text, files);
      // The user opened a different page during the send: stay there.
      if (!mounted.current) return;
      setSending(false);
      if (!result.error) return onSent(result.chat);
      setError(result.error);
      const composer = latest.current.thread.composer;
      // The user can type the next text during a slow send.
      const typed = composer.getState().text;
      composer.setText(text && typed ? `${text}\n${typed}` : text || typed);
      for (const file of files) await composer.addAttachment(file);
    },
    onCancel: async () => onStop(),
    onReload: onSendAgain && !note ? async () => onSendAgain() : undefined,
    adapters: { attachments: attachmentAdapter },
  });
  const latest = useRef(runtime);
  latest.current = runtime;
  return { runtime, error, sending };
}

// The clock is not in it: a screen reader would speak each second.
function announcement({ status, text, error } = {}) {
  if (status === "queued") return "Waiting for a free agent";
  if (status === "running") return "Codee is working";
  if (status === "stopped") return STOPPED;
  if (status === "failed") return error;
  if (status === "done") return text ? "Codee answered" : EMPTY;
  return "";
}

function Announcer({ message }) {
  const text = announcement(message);
  // A screen reader speaks a change, and not the text that is there from the
  // start. Thus an open answer starts empty.
  const [spoken, setSpoken] = useState(isOpen(message?.status) ? "" : text);
  useEffect(() => { setSpoken(text); }, [text]);
  return <p className="cc-sr" role="status">{spoken}</p>;
}

export function CodeeChat(props) {
  const { runtime, ...state } = useChatRuntime(props);
  const column = useRef(null);
  // The chat opens at its last question, so that the answer starts on the screen.
  useEffect(() => {
    const questions = column.current.querySelectorAll(".cc-user");
    questions[questions.length - 1]?.scrollIntoView();
  }, []);
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <ThreadPrimitive.Root className="cc-root cc-thread">
        <Announcer message={props.messages.at(-1)} />
        {/* "top": a long answer shows its beginning, not its end. */}
        <ThreadPrimitive.Viewport className="cc-viewport" turnAnchor="top" scrollToBottomOnInitialize={false}>
          <div className="cc-column" ref={column}>
            <ThreadPrimitive.Messages>
              {({ message }) => message.role === "user" ? <UserMessage /> : <AssistantMessage />}
            </ThreadPrimitive.Messages>
          </div>
          <ThreadPrimitive.ViewportFooter className="cc-footer">
            <ThreadPrimitive.ScrollToBottom className="cc-scroll" aria-label="Scroll to the newest message">
              <ArrowDown size={16} />
            </ThreadPrimitive.ScrollToBottom>
            <Composer {...props} {...state} />
          </ThreadPrimitive.ViewportFooter>
        </ThreadPrimitive.Viewport>
      </ThreadPrimitive.Root>
    </AssistantRuntimeProvider>
  );
}

const NO_MESSAGES = [];

// Only the input, for the first message of a chat.
export function CodeeChatInput(props) {
  const { runtime, ...state } = useChatRuntime({ ...props, chat: "", messages: NO_MESSAGES });
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <div className="cc-root"><Composer {...props} {...state} /></div>
    </AssistantRuntimeProvider>
  );
}
