"use strict";
// The overlay on the recorded tab: toolbar, pointer dot, click ring, hover outline, arrows
// and rectangles, so all of them are in the video. It sends a time-coded event log to the
// panel on the "record" port. The panel injects this file after page.js into the top frame
// at the recording start and after each new document, then opens the port. A port
// disconnect (Stop, Discard, panel closed) removes everything. No typed text and no field
// value goes into the log.

if (!globalThis.codeeRecord) {
  const { selectorOf, nameOf } = globalThis.codeePage;
  const COLOR = "#e54666";
  const HOVER_MS = 700;
  const POINTER_MS = 100; // max 10 pointer events per second
  const SETTLE_MS = 300; // scroll and resize: one event after the last change
  const SEND_MS = 250;
  const MIN_SHAPE = 6; // a shorter drag is a click, not a shape
  const RECT_ELEMENTS = 5;
  // Elements a rectangle lists when they are fully inside it.
  const ITEMS = "a, button, input, select, textarea, img, h1, h2, h3, h4, h5, h6, label, p, li, td, th, [role]";
  // The element a click or a hover names: the control, not the text node in it.
  const CONTROLS = "a, button, input, select, textarea, label, summary, [role], [onclick], [tabindex]";
  const FIELDS = ["input", "select", "textarea"];
  const EDITABLE = '[contenteditable]:not([contenteditable="false"]), textarea';
  const PORT_MS = 5000; // no port after this time: the panel is gone, remove the overlay
  const BUTTON_TYPES = ["button", "submit", "reset", "image", "checkbox", "radio"];
  const BAR_PLACE = "recordBarPlace"; // chrome.storage.local: { x, y } of the toolbar (NIM-50191)

  const clean = (text) => (text || "").replace(/\s+/g, " ").trim();
  const cut = (text, max = 300) => (text.length > max ? `${text.slice(0, max)}…` : text);
  const round = (number) => Math.round(number);

  // A field or an editable region: its content is what the user typed.
  function isField(element) {
    if (element.isContentEditable) return true;
    return FIELDS.includes(element.localName) && !(element.localName === "input" && BUTTON_TYPES.includes(element.type));
  }

  // An element around a field or an editable region: its innerText holds the typed text.
  const holdsTyped = (element) => Boolean(element.querySelector(EDITABLE));

  // The element and its text for the log. A field gives its label, placeholder or name, never its content.
  function described(element) {
    if (element.isContentEditable) {
      while (element.parentElement?.isContentEditable) element = element.parentElement;
    } else {
      element = element.closest(CONTROLS) || element;
    }
    let text;
    if (holdsTyped(element)) text = clean(element.getAttribute("aria-label") || element.title || "");
    else text = nameOf(element) || (isField(element) ? element.getAttribute("name") || "" : "");
    return { element, selector: selectorOf(element), text };
  }

  const STYLE = `
    :host { all: initial; }
    :host::backdrop { display: none !important; }
    * { box-sizing: border-box; }
    .draw { position: fixed; inset: 0; cursor: crosshair; pointer-events: auto; }
    svg { position: fixed; inset: 0; width: 100vw; height: 100vh; overflow: visible; }
    .dot { position: fixed; left: -7px; top: -7px; width: 14px; height: 14px; border-radius: 50%;
      background: rgba(229, 70, 102, .55); border: 2px solid #fff; box-shadow: 0 0 0 1px rgba(0, 0, 0, .25); }
    .ring { position: fixed; width: 36px; height: 36px; margin: -18px 0 0 -18px; border-radius: 50%;
      border: 3px solid ${COLOR}; animation: ring .5s ease-out forwards; }
    @keyframes ring { from { transform: scale(.3); opacity: 1; } to { transform: scale(1.3); opacity: 0; } }
    .hover { position: fixed; border: 2px dashed rgba(62, 99, 221, .7); border-radius: 4px;
      background: rgba(62, 99, 221, .06); }
    .bar { position: fixed; left: 16px; bottom: 16px; display: flex; align-items: center; gap: 6px; padding: 6px;
      border-radius: 10px; background: #1c2024; color: #fff; font: 500 13px/18px system-ui, sans-serif;
      box-shadow: 0 4px 16px rgba(0, 0, 0, .3); pointer-events: auto; white-space: nowrap; }
    .grip { padding: 2px 3px; cursor: grab; color: rgba(255, 255, 255, .5); letter-spacing: -2px; user-select: none; touch-action: none; }
    .grip:hover { color: #fff; }
    .rec { width: 10px; height: 10px; margin-left: 6px; border-radius: 50%; background: ${COLOR}; }
    .time { min-width: 36px; font-variant-numeric: tabular-nums; }
    button { all: unset; padding: 4px 10px; border-radius: 6px; cursor: pointer; font: inherit; color: #fff;
      background: rgba(255, 255, 255, .1); }
    button:hover { background: rgba(255, 255, 255, .2); }
    button:focus-visible { outline: 2px solid #fff; outline-offset: 1px; }
    button[aria-pressed="true"] { background: ${COLOR}; }
    .stop { background: ${COLOR}; }
  `;

  const host = document.createElement("codee-record");
  host.style.cssText = "all: initial; position: fixed; inset: 0; pointer-events: none; z-index: 2147483647;";
  host.popover = "manual";
  const shadow = host.attachShadow({ mode: "closed" });
  shadow.innerHTML = `<style>${STYLE}</style>
    <svg aria-hidden="true"><defs><marker id="head" markerWidth="5" markerHeight="5" refX="4" refY="2.5"
      orient="auto"><path d="M0,0 L5,2.5 L0,5 z" fill="${COLOR}"/></marker></defs><g></g></svg>
    <div class="draw" hidden></div>
    <div class="hover" hidden></div>
    <div class="dot" hidden></div>
    <div class="bar" role="toolbar" aria-label="Codee recording">
      <span class="grip" title="Drag to move the toolbar" aria-hidden="true">&#8942;&#8942;</span>
      <span class="rec" aria-hidden="true"></span><span class="time">0:00</span>
      <button data-tool="arrow" aria-pressed="false" aria-label="Draw an arrow">&#8599; Arrow</button>
      <button data-tool="rect" aria-pressed="false" aria-label="Draw a rectangle">&#9634; Rectangle</button>
      <button class="clear" aria-label="Clear the drawings">Clear</button>
      <button class="stop" aria-label="Stop and send the recording">&#9632; Stop</button>
    </div>`;
  const $ = (selector) => shadow.querySelector(selector);
  const shapesNode = $("svg g");
  const drawLayer = $(".draw");
  const hoverBox = $(".hover");
  const dot = $(".dot");
  const bar = $(".bar");
  const grip = $(".grip");

  const SVG = "http://www.w3.org/2000/svg";
  const done = new AbortController();
  const on = (target, type, handler, options = {}) => target.addEventListener(type, handler, { ...options, signal: done.signal });
  let port = null; // the panel opens it after the injection
  const queue = [];
  const state = {
    started: 0, tool: "", shapes: [], drag: null, hovered: null, hoverTimer: 0, lastPointer: 0,
    scrollTimer: 0, resizeTimer: 0, selection: "", selectionTimer: 0, topLayer: -1, portTimer: 0,
    place: null, move: null, moved: false,
  };

  function log(event, at = Date.now()) {
    queue.push({ ...event, at });
  }

  function send() {
    if (queue.length && port) port.postMessage({ events: queue.splice(0) });
  }

  // --- Shapes (page coordinates, so they move with the page when it scrolls) -----

  function placeShapes() {
    shapesNode.setAttribute("transform", `translate(${-scrollX} ${-scrollY})`);
  }

  function shapeNode(tool) {
    const node = document.createElementNS(SVG, tool === "arrow" ? "line" : "rect");
    node.setAttribute("stroke", COLOR);
    node.setAttribute("stroke-width", "4");
    node.setAttribute("fill", "none");
    node.setAttribute("stroke-linecap", "round");
    if (tool === "arrow") node.setAttribute("marker-end", "url(#head)");
    else node.setAttribute("rx", "6");
    shapesNode.append(node);
    return node;
  }

  function drawShape({ tool, node, from, to }) {
    if (tool === "arrow") {
      node.setAttribute("x1", from.x + scrollX);
      node.setAttribute("y1", from.y + scrollY);
      node.setAttribute("x2", to.x + scrollX);
      node.setAttribute("y2", to.y + scrollY);
    } else {
      node.setAttribute("x", Math.min(from.x, to.x) + scrollX);
      node.setAttribute("y", Math.min(from.y, to.y) + scrollY);
      node.setAttribute("width", Math.abs(to.x - from.x));
      node.setAttribute("height", Math.abs(to.y - from.y));
    }
  }

  // The page element at a point, under the overlay.
  function pageElementAt(x, y) {
    return document.elementsFromPoint(x, y).find((element) => element !== host && element !== document.documentElement);
  }

  function target(element) {
    if (!element) return null;
    const { selector, text } = described(element);
    return { selector, text };
  }

  function insideRect(x, y, w, h) {
    const found = [];
    for (const element of document.querySelectorAll(ITEMS)) {
      if (element === host) continue;
      const box = element.getBoundingClientRect();
      if (!box.width || box.x < x || box.y < y || box.right > x + w || box.bottom > y + h) continue;
      if (found.some((item) => item.contains(element))) continue; // the outer one names it
      found.push(element);
      if (found.length === RECT_ELEMENTS) break;
    }
    const centre = pageElementAt(x + w / 2, y + h / 2);
    if (centre && !found.includes(centre)) found.push(centre);
    return found.map(target);
  }

  function finishShape(drag) {
    const { tool, node, from, to } = drag;
    if (Math.hypot(to.x - from.x, to.y - from.y) < MIN_SHAPE) {
      node.remove();
      return;
    }
    state.shapes.push(node);
    if (tool === "arrow") {
      log({ type: "arrow", from: { x: round(from.x), y: round(from.y) }, to: { x: round(to.x), y: round(to.y) },
        target: target(pageElementAt(to.x, to.y)) });
    } else {
      const x = round(Math.min(from.x, to.x));
      const y = round(Math.min(from.y, to.y));
      const w = round(Math.abs(to.x - from.x));
      const h = round(Math.abs(to.y - from.y));
      log({ type: "rect", x, y, w, h, elements: insideRect(x, y, w, h) });
    }
  }

  function setTool(tool) {
    state.tool = tool;
    for (const button of shadow.querySelectorAll("[data-tool]")) {
      button.setAttribute("aria-pressed", String(button.dataset.tool === tool));
    }
    drawLayer.hidden = !tool;
    if (tool) hideHover();
  }

  function clearShapes() {
    const shapes = state.shapes.length;
    shapesNode.replaceChildren();
    state.shapes = [];
    if (shapes) log({ type: "clear", shapes });
  }

  // --- Toolbar place ------------------------------------------------------------

  // Put the toolbar at state.place, but fully in the window. No place: the default bottom left.
  function placeBar() {
    if (!state.place) return;
    const box = bar.getBoundingClientRect();
    // innerWidth/innerHeight include the page scrollbars; clientWidth/clientHeight do not.
    // scrollingElement is body in quirks mode, where its clientHeight is the window height (root has the page height).
    const root = document.scrollingElement || document.documentElement;
    const width = Math.min(innerWidth, root.clientWidth || innerWidth);
    const height = Math.min(innerHeight, root.clientHeight || innerHeight);
    const x = Math.max(0, Math.min(state.place.x, width - box.width));
    const y = Math.max(0, Math.min(state.place.y, height - box.height));
    Object.assign(bar.style, { left: `${x}px`, top: `${y}px`, bottom: "auto" });
    return { x, y };
  }

  function moveBar(event) {
    state.place = { x: event.clientX - state.move.x, y: event.clientY - state.move.y };
    placeBar();
  }

  // Keep the place where the person put the toolbar, inside the window, for the next recording.
  function endMove() {
    state.move = null;
    chrome.storage.local.set({ [BAR_PLACE]: placeBar() });
  }

  chrome.storage.local.get(BAR_PLACE).then((stored) => {
    if (state.move || !stored[BAR_PLACE]) return;
    state.place = stored[BAR_PLACE];
    placeBar();
  });

  // --- Pointer, click, hover --------------------------------------------------

  function hideHover() {
    clearTimeout(state.hoverTimer);
    state.hovered = null;
    hoverBox.hidden = true;
  }

  function placeHover() {
    if (!state.hovered) return;
    const box = state.hovered.getBoundingClientRect();
    Object.assign(hoverBox.style, {
      left: `${box.x - 3}px`, top: `${box.y - 3}px`, width: `${box.width + 6}px`, height: `${box.height + 6}px`,
    });
  }

  function hover(x, y) {
    const element = pageElementAt(x, y);
    if (!element || element === document.body) return;
    const { element: shown, selector, text } = described(element);
    state.hovered = shown;
    placeHover();
    hoverBox.hidden = false;
    log({ type: "hover", x: round(x), y: round(y), selector, text });
  }

  function ours(event) {
    return event.composedPath().includes(host);
  }

  const inside = (node, event) => {
    const box = node.getBoundingClientRect();
    return event.clientX >= box.left && event.clientX <= box.right && event.clientY >= box.top && event.clientY <= box.bottom;
  };

  // A listener outside the closed shadow root sees only the host as the target: use the place.
  const onBar = (event) => inside(bar, event);
  // An open modal dialog makes the toolbar inert, so the page under it gets the toolbar clicks.
  const inertBar = (event) => onBar(event) && !ours(event);

  function pointerMove(event) {
    const { clientX: x, clientY: y } = event;
    dot.hidden = false;
    dot.style.transform = `translate(${x}px, ${y}px)`;
    if (state.move) {
      if (event.pointerId !== state.move.id) return; // a second finger does nothing during the move
      if (event.buttons & 1) moveBar(event);
      else endMove(); // the button went up outside the window
      hideHover();
      return;
    }
    if (state.drag) {
      state.drag.to = { x, y };
      drawShape(state.drag);
    }
    if (event.timeStamp - state.lastPointer >= POINTER_MS) {
      state.lastPointer = event.timeStamp;
      log({ type: "pointer", x: round(x), y: round(y) });
    }
    if (state.tool) return;
    if (onBar(event)) {
      hideHover();
      return;
    }
    // The outline stays while the pointer is on the same element; a new element starts the wait again.
    const element = event.target;
    if (state.hovered && (state.hovered === element || state.hovered.contains(element))) return;
    hideHover();
    state.hoverTimer = setTimeout(() => hover(x, y), HOVER_MS);
  }

  function ring(x, y) {
    const node = document.createElement("div");
    node.className = "ring";
    node.style.left = `${x}px`;
    node.style.top = `${y}px`;
    node.addEventListener("animationend", () => node.remove());
    shadow.append(node);
  }

  // While a tool is on, the page gets no pointer events: they draw. This also works under
  // an open modal dialog, where the page outside the dialog cannot get the pointer.
  function stop(event) {
    event.preventDefault();
    event.stopImmediatePropagation();
  }

  function block(event) {
    if (state.move) {
      stop(event); // no text selection on the page while the toolbar moves
      return true;
    }
    if (!inertBar(event) && (!state.tool || onBar(event))) return false;
    stop(event);
    return true;
  }

  function pointerDown(event) {
    ring(event.clientX, event.clientY);
    if (state.move) {
      stop(event); // a second finger during the move: no shape, no page press
      return;
    }
    state.moved = false;
    // The grip moves the toolbar. Found by place, so it works also when a modal dialog makes the toolbar inert.
    if (inside(grip, event) && event.button === 0) {
      stop(event);
      const box = bar.getBoundingClientRect();
      state.move = { id: event.pointerId, x: event.clientX - box.left, y: event.clientY - box.top };
      state.place = { x: box.left, y: box.top };
      return;
    }
    if (!block(event) || onBar(event) || event.button !== 0) return;
    const from = { x: event.clientX, y: event.clientY };
    state.drag = { tool: state.tool, node: shapeNode(state.tool), from, to: from };
    drawShape(state.drag);
  }

  function pointerUp(event) {
    if (state.move) {
      stop(event);
      if (event.pointerId !== state.move.id) return;
      moveBar(event);
      endMove();
      state.moved = true; // the click after this button-up is not a page click
      return;
    }
    if (!state.drag) {
      block(event);
      return;
    }
    stop(event);
    const drag = state.drag;
    state.drag = null;
    drag.to = { x: event.clientX, y: event.clientY };
    drawShape(drag);
    finishShape(drag);
  }

  function click(event) {
    if (state.moved) {
      state.moved = false;
      stop(event);
      return;
    }
    if (inertBar(event)) {
      const button = [...bar.querySelectorAll("button")].find((node) => inside(node, event));
      if (button) actions.get(button)();
    }
    if (block(event) || ours(event)) return;
    const { selector, text } = described(event.target);
    log({ type: "click", x: round(event.clientX), y: round(event.clientY), selector, text });
  }

  // --- Selection, scroll, keys ------------------------------------------------

  // One event when the selection stops changing, with the time of its last change.
  function selectionChanged() {
    const at = Date.now();
    clearTimeout(state.selectionTimer);
    state.selectionTimer = setTimeout(() => {
      // The focused element can be inside shadow roots: activeElement then gives only the host.
      let field = document.activeElement;
      while (field && chrome.dom.openOrClosedShadowRoot(field)?.activeElement) {
        field = chrome.dom.openOrClosedShadowRoot(field).activeElement;
      }
      if (field && isField(field) && field.selectionStart !== field.selectionEnd && field.selectionStart != null) {
        // A selection in a field: only where, never its text.
        const { selector, text } = described(field);
        const key = `field:${selector}:${field.selectionStart}:${field.selectionEnd}`;
        if (key !== state.selection) log({ type: "selection", text: "", selector, field: text }, at);
        state.selection = key;
        return;
      }
      if (field?.isContentEditable && field.getRootNode() !== document) {
        // An editor inside a shadow root: the range below gives only the host, so log only where.
        const length = getSelection().toString().length;
        const { selector, text } = described(field);
        const key = `editor:${selector}:${length}`;
        if (length && key !== state.selection) log({ type: "selection", text: "", selector, field: text }, at);
        state.selection = length ? key : "";
        return;
      }
      const selection = getSelection();
      const text = cut(clean(selection.toString()));
      if (!text || text === state.selection) {
        if (!text) state.selection = "";
        return;
      }
      state.selection = text;
      let around = selection.getRangeAt(0).commonAncestorContainer;
      if (around.nodeType !== Node.ELEMENT_NODE) around = around.parentElement;
      const typed = around && [...around.querySelectorAll(EDITABLE)].some((element) => selection.containsNode(element, true));
      if (!around || isField(around) || typed) {
        log({ type: "selection", text: "", selector: around ? described(around).selector : "", field: "" }, at);
        return;
      }
      // About 100 characters around the selection, from its nearest block.
      const block = around.closest("p, li, td, th, h1, h2, h3, h4, h5, h6, pre, blockquote, div, section, article") || around;
      // A block around an editable region: its text holds the typed text, so no context.
      const whole = holdsTyped(block) ? text : clean(block.innerText);
      const start = Math.max(0, whole.indexOf(text) - 50);
      log({ type: "selection", text, selector: selectorOf(around), context: cut(whole.slice(start, start + text.length + 100)) }, at);
    }, SETTLE_MS);
  }

  // Inner scroll areas move the hovered element only; the shapes and the log follow the window.
  function scrolled(event) {
    placeHover();
    if (event.target !== document) return;
    placeShapes();
    clearTimeout(state.scrollTimer);
    state.scrollTimer = setTimeout(() => log({ type: "scroll", x: round(scrollX), y: round(scrollY) }), SETTLE_MS);
  }

  function resized() {
    placeBar();
    clearTimeout(state.resizeTimer);
    state.resizeTimer = setTimeout(() => log({ type: "resize", w: innerWidth, h: innerHeight }), SETTLE_MS);
  }

  function keyDown(event) {
    if (event.key !== "Enter" && event.key !== "Escape") return; // other keys can be typed text
    log({ type: "key", key: event.key });
    if (event.key === "Escape" && state.tool) setTool("");
  }

  // --- Life cycle ---------------------------------------------------------------

  // A modal dialog or a popover that opens later goes above the overlay: show the host again.
  function keepOnTop() {
    const open = document.querySelectorAll(":modal, :popover-open").length;
    if (open === state.topLayer) return;
    if (host.matches(":popover-open")) host.hidePopover();
    host.showPopover();
    state.topLayer = document.querySelectorAll(":modal, :popover-open").length;
  }

  function tick() {
    send();
    keepOnTop();
    if (!state.started) return;
    const seconds = Math.max(0, Math.floor((Date.now() - state.started) / 1000));
    $(".time").textContent = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }

  function remove() {
    done.abort();
    chrome.runtime.onConnect.removeListener(connected);
    clearInterval(state.interval);
    for (const timer of [state.hoverTimer, state.scrollTimer, state.resizeTimer, state.selectionTimer, state.portTimer]) clearTimeout(timer);
    host.remove();
    globalThis.codeeRecord = null;
  }

  // The panel opened the port; only the panel of the recorded tab can (tabs.connect).
  // A second port (an injection into the same document) is not needed.
  function connected(next) {
    if (next.name !== "record") return;
    if (port) {
      next.disconnect();
      return;
    }
    port = next;
    port.onMessage.addListener((message) => {
      if (message.started) {
        state.started = message.started;
        tick();
      }
    });
    port.onDisconnect.addListener(remove);
  }
  chrome.runtime.onConnect.addListener(connected);
  state.portTimer = setTimeout(() => port || remove(), PORT_MS);

  const actions = new Map([
    ...[...shadow.querySelectorAll("[data-tool]")].map((button) => [button, () => setTool(state.tool === button.dataset.tool ? "" : button.dataset.tool)]),
    [$(".clear"), clearShapes],
    [$(".stop"), () => {
      send();
      port?.postMessage({ stop: true });
    }],
  ]);
  actions.forEach((action, button) => button.addEventListener("click", action));
  // Toolbar clicks are not page clicks: page listeners (for example "click outside closes the menu") do not get them.
  for (const type of ["pointerdown", "pointerup", "mousedown", "mouseup", "click"]) {
    bar.addEventListener(type, (event) => event.stopPropagation());
  }

  on(window, "pointermove", pointerMove, { capture: true, passive: true });
  on(window, "pointerdown", pointerDown, { capture: true });
  on(window, "pointerup", pointerUp, { capture: true });
  on(window, "pointercancel", (event) => state.move?.id === event.pointerId && endMove(), { capture: true });
  for (const type of ["mousedown", "mouseup", "contextmenu", "dblclick", "auxclick"]) on(window, type, block, { capture: true });
  on(window, "click", click, { capture: true });
  on(window, "keydown", keyDown, { capture: true });
  on(window, "scroll", scrolled, { capture: true, passive: true });
  on(window, "resize", resized);
  on(document, "selectionchange", selectionChanged);
  on(document, "visibilitychange", () => log({ type: "visibility", state: document.visibilityState }));
  on(document.documentElement, "pointerleave", () => {
    dot.hidden = true;
  });
  on(window, "pagehide", send);

  document.documentElement.append(host);
  keepOnTop();
  placeShapes();
  log({ type: "start", url: location.href, viewport: { w: innerWidth, h: innerHeight }, dpr: devicePixelRatio,
    scroll: { x: round(scrollX), y: round(scrollY) } });
  state.interval = setInterval(tick, SEND_MS);
  globalThis.codeeRecord = { remove };
}
