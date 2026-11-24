/* ==========================================================================
   Shared tiny helpers, used by scoring.js (and safe to reuse from any other
   page). Deliberately small and dependency-free - not a framework.
   ========================================================================== */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/** Tiny DOM builder — keeps everything textContent-based (no HTML injection). */
function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "html") node.innerHTML = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2).toLowerCase(), value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

/** Builds an <svg><use href="#id"> reference into the page's icon sprite. */
function icon(id, className) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#${id}`);
  svg.append(use);
  return svg;
}

const clear = (node) => {
  while (node.firstChild) node.removeChild(node.firstChild);
};

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

async function request(path, options) {
  let res;
  try {
    res = await fetch(path, options);
  } catch (_) {
    throw new Error("Cannot reach the server. Check that the FastAPI backend is running.");
  }
  if (!res.ok) {
    let detail = `Request failed (${res.status})`;
    try {
      const body = await res.json();
      if (body && body.detail) detail = typeof body.detail === "string" ? body.detail : detail;
    } catch (_) {
      /* response wasn't JSON */
    }
    throw Object.assign(new Error(detail), { status: res.status });
  }
  return res;
}

/** The action link a toast can carry - "Open in KoboToolbox", "Download
 * again". A real <a> when it points somewhere (so it can be middle-clicked or
 * copied), a button when it only runs something locally. */
function toastAction({ label, iconId, href, onClick }) {
  const props = { class: "btn btn-link toast-action" };
  if (href) Object.assign(props, { href, target: "_blank", rel: "noopener" });
  else Object.assign(props, { type: "button", onClick });
  return el(href ? "a" : "button", props, [iconId ? icon(iconId) : null, el("span", { text: label })]);
}

/** `action` is an optional toastAction() spec - anything the message wants the
 * reader to be able to do lives in the toast itself, not in a separate panel.
 * Dismissal runs through timeMessage(), so the countdown is visible and pauses
 * while the toast is hovered or focused - otherwise a 5s toast would pull its
 * own link out from under the click. */
function toast(type, title, text, action) {
  const host = $("#toasts");
  if (!host) return;
  const iconId = type === "success" ? "i-check-circle" : "i-alert";
  const node = el("div", { class: `toast is-${type}` }, [
    icon(iconId, "toast-icon"),
    el("div", { class: "toast-body" }, [
      el("p", { class: "toast-title", text: title }),
      text ? el("p", { class: "toast-text", text }) : null,
      action ? toastAction(action) : null,
    ]),
    el("button", { type: "button", class: "btn-icon", "aria-label": "Dismiss notification", onClick: () => dismiss() }, [
      icon("i-x"),
    ]),
  ]);

  let removed = false;
  function dismiss() {
    if (removed) return;
    removed = true;
    cancelMessageTimer(node);
    node.classList.add("is-leaving");
    window.setTimeout(() => node.remove(), 160);
  }

  host.append(node);
  timeMessage(node, MESSAGE_MS[type] || MESSAGE_MS.success, dismiss);
}

/* ========================= TIMED MESSAGES ========================= */

/** How long each kind of message stays up. Keyed by toast type, plus `alert`
 * for the inline red panels - those sit in the page rather than the corner and
 * usually ask the reader to go and fix something, so they get longer. */
const MESSAGE_MS = { success: 5000, info: 5000, error: 7000, alert: 14000 };

const messageTimers = new WeakMap();

/** Gives a panel that would otherwise sit there until something replaced it
 * the same lifespan a toast has: a thin bar drains along its bottom edge and
 * `onExpire` runs when it empties. The countdown pauses while the pointer is
 * over the box or the keyboard focus is inside it, so an action the message
 * carries (Open in KoboToolbox, Download again, Try again) can't disappear
 * out from under the click. */
function timeMessage(node, ms, onExpire) {
  cancelMessageTimer(node);

  const bar = el("div", { class: "timer-bar" });
  bar.style.animationDuration = `${ms}ms`;
  node.classList.add("is-timed");
  node.append(bar);

  let remaining = ms;
  let startedAt = 0;
  let timer = 0;

  function stop() {
    window.clearTimeout(timer);
    timer = 0;
    node.removeEventListener("mouseenter", pause);
    node.removeEventListener("mouseleave", resume);
    node.removeEventListener("focusin", pause);
    node.removeEventListener("focusout", resume);
    node.classList.remove("is-timed");
    bar.remove();
    messageTimers.delete(node);
  }

  function pause() {
    if (!timer) return;
    remaining -= Date.now() - startedAt;
    window.clearTimeout(timer);
    timer = 0;
    bar.style.animationPlayState = "paused";
  }

  function resume() {
    if (timer) return;
    startedAt = Date.now();
    timer = window.setTimeout(expire, Math.max(remaining, 0));
    bar.style.animationPlayState = "running";
  }

  function expire() {
    stop();
    onExpire();
  }

  node.addEventListener("mouseenter", pause);
  node.addEventListener("mouseleave", resume);
  node.addEventListener("focusin", pause);
  node.addEventListener("focusout", resume);
  messageTimers.set(node, stop);
  resume();
}

/** Stops a countdown started by timeMessage() - called whenever the message is
 * hidden or replaced by hand, so a stale timer can't fire on the next one. */
function cancelMessageTimer(node) {
  const stop = messageTimers.get(node);
  if (stop) stop();
}
