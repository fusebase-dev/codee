"use strict";
// Page content commands: query, structure, highlight, clear and count.
// The panel injects this file into the top frame of the target tab (isolated
// world), then calls codeePage[name](args). Each call returns a result object or
// { error }. No password value leaves the page.

if (!globalThis.codeePage) {
  const MAX_MATCHES = 20;
  const MAX_TEXT = 300;
  const MAX_HTML = 1000;
  const MAX_BOXES = 10;
  const MAX_NAME = 80;
  const MAX_OUTLINE = 30 * 1024;
  const ATTRIBUTES = ["id", "class", "name", "type", "href", "role", "aria-label", "placeholder", "disabled"];
  const LANDMARKS = { header: "header", nav: "nav", main: "main", aside: "aside", footer: "footer", dialog: "dialog" };
  const LANDMARK_ROLES = ["banner", "navigation", "main", "complementary", "contentinfo", "dialog", "alertdialog",
    "search", "region"];
  const FIELDS = ["input", "select", "textarea"];
  const BUTTON_TYPES = ["button", "submit", "reset", "image"];

  const clean = (text) => (text || "").replace(/\s+/g, " ").trim();
  const cut = (text, max) => (text.length > max ? `${text.slice(0, max)}…` : text);
  const isPassword = (element) => element.localName === "input" && element.type === "password";

  function visible(element) {
    return element.checkVisibility({ checkOpacity: false, checkVisibilityCSS: true });
  }

  function unique(selector, element) {
    const found = document.querySelectorAll(selector);
    return found.length === 1 && found[0] === element;
  }

  // A short CSS selector that finds only this element.
  function selectorOf(element) {
    const parts = [];
    for (let node = element; node && node !== document.documentElement; node = node.parentElement) {
      if (node.id && unique(`#${CSS.escape(node.id)}`, node)) {
        parts.unshift(`#${CSS.escape(node.id)}`);
        return parts.join(" > ");
      }
      let part = node.localName;
      const name = node.getAttribute("name");
      if (name && unique(`${part}[name="${CSS.escape(name)}"]`, node)) {
        parts.unshift(`${part}[name="${CSS.escape(name)}"]`);
        return parts.join(" > ");
      }
      const parent = node.parentElement;
      if (parent) {
        const same = [...parent.children].filter((child) => child.localName === node.localName);
        if (same.length > 1) part += `:nth-of-type(${same.indexOf(node) + 1})`;
      }
      parts.unshift(part);
      if (unique(parts.join(" > "), element)) return parts.join(" > ");
    }
    return parts.join(" > ");
  }

  function value(element) {
    if (isPassword(element)) return null;
    if (element.localName === "select") return clean(element.selectedOptions[0]?.textContent);
    if (FIELDS.includes(element.localName)) return element.value;
    return null;
  }

  // outerHTML without the value attribute of password fields.
  function safeHtml(element) {
    const copy = element.cloneNode(true);
    for (const field of [copy, ...copy.querySelectorAll("input")]) {
      if (isPassword(field)) field.removeAttribute("value");
    }
    return cut(copy.outerHTML, MAX_HTML);
  }

  function box(element) {
    const rect = element.getBoundingClientRect();
    return { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) };
  }

  function select(selector) {
    try {
      return { found: [...document.querySelectorAll(selector)] };
    } catch (error) {
      return { error: error.message };
    }
  }

  function query({ selector }) {
    const { found, error } = select(selector);
    if (error) return { error };
    const matches = found.slice(0, MAX_MATCHES).map((element) => {
      const attributes = {};
      for (const name of ATTRIBUTES) {
        if (element.hasAttribute(name)) attributes[name] = cut(element.getAttribute(name), MAX_TEXT);
      }
      const fieldValue = value(element);
      if (fieldValue !== null) attributes.value = fieldValue;
      return {
        tag: element.localName,
        selector: selectorOf(element),
        visible: visible(element),
        box: box(element),
        text: cut(clean(element.innerText ?? element.textContent), MAX_TEXT),
        attributes,
        html: safeHtml(element),
      };
    });
    return { count: found.length, matches };
  }

  // --- Structure ---------------------------------------------------------------

  function textOf(ids) {
    return clean(ids.split(/\s+/).map((id) => document.getElementById(id)?.textContent).join(" "));
  }

  // The label text without the text of the fields in it (the options of a select).
  function labelText(label) {
    const copy = label.cloneNode(true);
    copy.querySelectorAll("select, textarea").forEach((field) => field.remove());
    return copy.textContent;
  }

  // A simple accessible name: aria-label, aria-labelledby, label, then text.
  function nameOf(element) {
    let name = element.getAttribute("aria-label") || "";
    if (!name && element.hasAttribute("aria-labelledby")) name = textOf(element.getAttribute("aria-labelledby"));
    if (!name && element.labels?.length) name = clean([...element.labels].map(labelText).join(" "));
    if (!name && FIELDS.includes(element.localName)) name = element.placeholder || "";
    if (!name && element.localName === "input" && BUTTON_TYPES.includes(element.type)) name = element.value || element.alt;
    if (!name && element.localName === "img") name = element.alt;
    // The text of a field or an editable region is what the user typed: not a name.
    if (!name && element.localName !== "form" && !FIELDS.includes(element.localName) && !element.isContentEditable) {
      name = element.innerText;
    }
    if (!name) name = element.title || "";
    return cut(clean(name), MAX_NAME);
  }

  const quoted = (text) => (text ? ` "${text}"` : "");

  function fieldLine(element) {
    const flags = [element.localName === "input" ? element.type : element.localName];
    if (element.required) flags.push("required");
    if (element.disabled) flags.push("disabled");
    if (element.localName === "input" && ["checkbox", "radio"].includes(element.type)) {
      flags.push(element.checked ? "checked" : "not checked");
    } else if (isPassword(element)) {
      flags.push(element.value ? "has a value" : "empty");
    } else {
      flags.push(`value "${cut(value(element), MAX_NAME)}"`);
    }
    return `field${quoted(nameOf(element))} ${flags.join(", ")}`;
  }

  // One outline line for the element, and whether to read its children.
  function describe(element) {
    const tag = element.localName;
    const role = element.getAttribute("role");
    const disabled = element.disabled || element.getAttribute("aria-disabled") === "true" ? ", disabled" : "";
    if (/^h[1-6]$/.test(tag) || role === "heading") {
      const level = tag[1] || element.getAttribute("aria-level") || "";
      return { line: `heading ${level}${quoted(nameOf(element))}` };
    }
    if (tag === "form" || role === "form") return { line: `form${quoted(nameOf(element))}`, open: true };
    if (tag === "input" && BUTTON_TYPES.includes(element.type)) return { line: `button${quoted(nameOf(element))}${disabled}` };
    if (tag === "input" && element.type === "hidden") return {};
    if (FIELDS.includes(tag)) return { line: fieldLine(element) };
    if (tag === "button" || role === "button") return { line: `button${quoted(nameOf(element))}${disabled}` };
    if ((tag === "a" && element.hasAttribute("href")) || role === "link") {
      return { line: `link${quoted(nameOf(element))}${disabled}` };
    }
    if (tag === "img") return { line: `image${quoted(nameOf(element))}` };
    if (tag === "ul" || tag === "ol") {
      const items = [...element.children].filter((child) => child.localName === "li").length;
      return { line: `list, ${items} items`, open: true };
    }
    if (tag === "table") {
      const rows = element.rows.length;
      const columns = Math.max(0, ...[...element.rows].map((row) => row.cells.length));
      return { line: `table, ${rows} rows, ${columns} columns${quoted(clean(element.caption?.innerText))}`, open: true };
    }
    if (LANDMARKS[tag] || LANDMARK_ROLES.includes(role)) {
      return { line: `${role || LANDMARKS[tag]}${quoted(cut(clean(element.getAttribute("aria-label") || ""), MAX_NAME))}`, open: true };
    }
    return { open: true, same: true };
  }

  // ponytail: no shadow DOM and no frames; add when a page needs them.
  function structure() {
    const lines = [`page "${cut(clean(document.title), MAX_NAME)}" ${location.href}`];
    let size = lines[0].length;
    let skipped = 0;
    let full = false;
    const walk = (parent, depth) => {
      for (const element of parent.children) {
        if (["script", "style", "template", "noscript", "svg"].includes(element.localName)) continue;
        if (!visible(element)) {
          // A display: contents wrapper has no box, but its children can have one.
          if (getComputedStyle(element).display === "contents") walk(element, depth);
          continue;
        }
        const { line, open, same } = describe(element);
        // When the outline is full, only count: selectorOf on each item of a long page takes many seconds.
        if (line && full) skipped++;
        else if (line) {
          const text = `${"  ".repeat(depth)}${line} | ${selectorOf(element)}`;
          if (size + text.length + 1 > MAX_OUTLINE) {
            skipped++;
            full = true;
          } else {
            lines.push(text);
            size += text.length + 1;
          }
        }
        if (open) walk(element, same ? depth : depth + 1);
      }
    };
    walk(document.body || document.documentElement, 0);
    if (skipped) lines.push(`… ${skipped} more items, use query for the details`);
    return { outline: lines.join("\n") };
  }

  // --- Highlights --------------------------------------------------------------

  const STYLE = `
    :host { all: initial; }
    /* The host is in the top layer: a page rule for ::backdrop must not paint the page. */
    :host::backdrop { display: none !important; }
    .box { position: fixed; box-sizing: border-box; border: 2px solid #e54666; border-radius: 6px;
      background: rgba(229, 70, 102, .08); }
    .tag { position: absolute; left: -2px; bottom: 100%; margin-bottom: 4px; max-width: 320px;
      background: #e54666; color: #fff; font: 600 12px/16px system-ui, sans-serif; padding: 3px 8px;
      border-radius: 5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .box.low .tag { bottom: auto; top: 100%; margin: 4px 0 0; }
    .tag b { display: inline-grid; place-items: center; min-width: 16px; height: 16px; margin-right: 5px;
      border-radius: 8px; background: #fff; color: #e54666; font-size: 11px; }
  `;
  // Each box: { node, element } or { node, rect } with the rectangle in page pixels.
  const state = { next: 1, boxes: [], host: null, shadow: null, frame: 0 };

  function overlay() {
    if (state.host?.isConnected) return state.shadow;
    state.host = document.createElement("codee-highlights");
    state.host.style.cssText = "all: initial; position: fixed; inset: 0; pointer-events: none; z-index: 2147483647;";
    state.host.popover = "manual";
    state.shadow = state.host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = STYLE;
    state.shadow.append(style);
    document.documentElement.append(state.host);
    return state.shadow;
  }

  // ponytail: one frame loop while boxes exist; it also follows inner scroll and layout moves.
  function place() {
    for (const item of state.boxes) {
      const rect = item.element
        ? item.element.getBoundingClientRect()
        : { x: item.rect.x - scrollX, y: item.rect.y - scrollY, width: item.rect.w, height: item.rect.h };
      const hidden = item.element && (!item.element.isConnected || !visible(item.element));
      item.node.style.display = hidden ? "none" : "";
      item.node.style.transform = `translate(${rect.x}px, ${rect.y}px)`;
      item.node.style.width = `${rect.width}px`;
      item.node.style.height = `${rect.height}px`;
      item.node.classList.toggle("low", rect.y < 28);
    }
    state.frame = state.boxes.length ? requestAnimationFrame(place) : 0;
  }

  function addBox(target, note) {
    const node = document.createElement("div");
    node.className = "box";
    node.style.left = "0";
    node.style.top = "0";
    const tag = document.createElement("span");
    tag.className = "tag";
    const number = document.createElement("b");
    number.textContent = String(state.next);
    tag.append(number, note); // text only, never HTML
    node.append(tag);
    overlay().append(node);
    state.boxes.push({ node, ...target });
    state.next++;
    return state.next - 1;
  }

  function highlight({ selector, rect, note = "" }) {
    let targets;
    if (rect) {
      const [x, y, w, h] = rect;
      targets = [{ rect: { x: x + scrollX, y: y + scrollY, w, h } }];
    } else {
      const { found, error } = select(selector);
      if (error) return { error };
      if (!found.length) return { error: `Nothing on the page matches ${selector}` };
      const shown = found.filter(visible);
      if (!shown.length) return { error: `The elements of ${selector} are hidden` };
      targets = shown.slice(0, MAX_BOXES).map((element) => ({ element }));
    }
    const drawn = targets.map((target) => addBox(target, note));
    // Show the host again, so it is in the top layer above the modal dialogs that are open now.
    if (state.host.matches(":popover-open")) state.host.hidePopover();
    state.host.showPopover();
    if (!state.frame) place();
    return { drawn, total: state.boxes.length };
  }

  function clear() {
    const removed = state.boxes.length;
    state.host?.remove();
    state.host = null;
    state.boxes = [];
    state.next = 1;
    return { removed, total: 0 };
  }

  globalThis.codeePage = {
    selectorOf, // record.js uses these two
    nameOf,
    query,
    structure,
    highlight,
    clear,
    count: () => ({ total: state.boxes.length }),
  };
}
