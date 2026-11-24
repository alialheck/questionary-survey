/* ==========================================================================
   Questionnaire Builder — application logic

   Workflow: Sector -> Indicator group -> pick questions -> export .xlsx
   All data comes from the FastAPI backend, which parses the reference workbook:
     GET  /api/sectors
     GET  /api/sectors/{sector_id}/indicator-groups
     GET  /api/indicator-groups/{group_id}/questions
     POST /api/questionnaire/generate   { question_ids: [...] } -> .xlsx stream
     POST /api/admin/reload
   ========================================================================== */

(function () {
  "use strict";

  /* ============================ 1. HELPERS ============================ */

  const API_BASE = ""; // same origin: the backend serves this page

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

  /** Builds an <svg><use href="#id"> reference into the sprite in index.html. */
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

  function debounce(fn, wait) {
    let timer = null;
    return (...args) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => fn(...args), wait);
    };
  }

  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  const TYPE_LABELS = {
    single_choice: "Single choice",
    multi_choice: "Multiple choice",
    numeric: "Numeric",
    text: "Free text",
  };

  const typeGroup = (answerType) =>
    answerType === "single_choice" || answerType === "multi_choice" ? "choice" : answerType;

  /** Picks English, Arabic, or "both" (stacked/paired) text for display,
   * mirroring the same choice the backend bakes into an export via the
   * `language` field on /api/questionnaire/generate* - so what's shown
   * here always matches what a download produces. */
  function pickText(en, ar, language, sep = "\n") {
    if (language === "ar") return ar || en;
    if (language === "both") return ar && ar !== en ? `${en || ""}${en ? sep : ""}${ar}` : en;
    return en;
  }

  function pickList(en, ar, language) {
    en = en || [];
    ar = ar || [];
    if (language === "en" || !ar.length) return en;
    if (language === "ar") return ar;
    if (en.length && en.length === ar.length) {
      return en.map((e, i) => (ar[i] && ar[i] !== e ? `${e} / ${ar[i]}` : e));
    }
    return en.concat(ar.filter((a) => !en.includes(a)));
  }

  const qText = (q) => pickText(q.text, q.text_ar, state.language);
  const qHint = (q) => pickText(q.hint, q.hint_ar, state.language, " / ");
  const qIndicator = (q) => pickText(q.indicator, q.indicator_ar, state.language, " / ");
  const qChoices = (q) => pickList(q.suggested_answers, q.suggested_answers_ar, state.language);

  /* ============================== 2. API ============================== */

  async function request(path, options) {
    let res;
    try {
      res = await fetch(`${API_BASE}${path}`, options);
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

  const api = {
    sectors: () => request("/api/sectors").then((r) => r.json()),
    groups: (sectorId) =>
      request(`/api/sectors/${encodeURIComponent(sectorId)}/indicator-groups`).then((r) => r.json()),
    questions: (groupId) =>
      request(`/api/indicator-groups/${encodeURIComponent(groupId)}/questions`).then((r) => r.json()),
    generate: (questionIds, endpoint, language, logic) =>
      request(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_ids: questionIds, language, logic }),
      }),
    reload: () => request("/api/admin/reload", { method: "POST" }).then((r) => r.json()),
  };

  // One generate button, one format choice - each entry is everything the
  // button and the request need for that format.
  const EXPORT_FORMATS = {
    xlsx: {
      endpoint: "/api/questionnaire/generate",
      buttonLabel: "Generate Excel questionnaire",
      progressLabel: "Generating…",
      successVerb: "Questionnaire generated",
      fallbackName: "questionnaire.xlsx",
    },
    xlsform: {
      endpoint: "/api/questionnaire/generate-xlsform",
      buttonLabel: "Export for KoboToolbox (XLSForm)",
      progressLabel: "Exporting…",
      successVerb: "XLSForm exported",
      fallbackName: "xlsform.xlsx",
    },
    docx: {
      endpoint: "/api/questionnaire/generate-docx",
      buttonLabel: "Generate Word questionnaire",
      progressLabel: "Generating…",
      successVerb: "Word document generated",
      fallbackName: "questionnaire.docx",
    },
    pdf: {
      endpoint: "/api/questionnaire/generate-pdf",
      buttonLabel: "Generate PDF questionnaire",
      progressLabel: "Generating…",
      successVerb: "PDF generated",
      fallbackName: "questionnaire.pdf",
    },
    kobo: {
      endpoint: "/api/questionnaire/submit-kobo",
      buttonLabel: "Submit to KoboToolbox",
      progressLabel: "Submitting…",
      successVerb: "Submitted to KoboToolbox",
      kind: "kobo", // returns { asset_uid, url } instead of a file to download
    },
  };

  /* ============================= 3. STATE ============================= */

  const state = {
    sectors: [], // selected sectors (multi-select), in selection order
    groups: [], // selected indicator groups (multi-select), in selection order
    questions: [], // union of questions from every selected indicator group
    selected: new Map(), // question id -> question object (full data, survives navigation)
    order: [], // question ids, in export order
    // question id -> { skip: {question_id, operator, value} | null,
    //                  validation: {min, max, message} | null }
    // Only the XLSForm / Submit to Kobo exports use it.
    logic: new Map(),
    logicOpen: null, // id of the question whose logic editor is expanded
    filter: { search: "", type: "all" },
    format: "xlsx",
    language: (() => {
      try {
        const saved = window.localStorage.getItem("qb-language");
        return saved === "ar" || saved === "both" ? saved : "en";
      } catch (_) {
        return "en";
      }
    })(),
    cache: { groups: new Map(), questions: new Map() },
    isGenerating: false,
  };

  /* ============================== 4. DOM ============================== */

  const dom = {
    steps: $("#steps"),
    selectionAlert: $("#selectionAlert"),
    questionsSub: $("#questionsSub"),
    questionsShown: $("#questionsShown"),
    toolbar: $("#questionsToolbar"),
    search: $("#questionSearch"),
    searchClear: $("#questionSearchClear"),
    typeFilter: $("#typeFilter"),
    languageFilter: $("#languageFilter"),
    btnSelectAll: $("#btnSelectAll"),
    btnClearVisible: $("#btnClearVisible"),
    list: $("#questionList"),
    previewList: $("#previewList"),
    previewCount: $("#previewCount"),
    btnOpenLogicModal: $("#btnOpenLogicModal"),
    btnCloseLogicModal: $("#btnCloseLogicModal"),
    logicModalOverlay: $("#logicModalOverlay"),
    previewListModal: $("#previewListModal"),
    summaryTotal: $("#summaryTotal"),
    summaryScopeRow: $("#summaryScopeRow"),
    formatFilter: $("#formatFilter"),
    btnGenerate: $("#btnGenerate"),
    btnClearAll: $("#btnClearAll"),
    btnReload: $("#btnReload"),
    toasts: $("#toasts"),
  };

  /* ============================= 5. TOASTS ============================= */

  /** The action link a toast can carry - "Open in KoboToolbox", "Download
   * again". A real <a> when it points somewhere (so it can be middle-clicked
   * or copied), a button when it only runs something locally. */
  function toastAction({ label, iconId, href, onClick }) {
    const props = { class: "btn btn-link toast-action" };
    if (href) Object.assign(props, { href, target: "_blank", rel: "noopener" });
    else Object.assign(props, { type: "button", onClick });
    return el(href ? "a" : "button", props, [iconId ? icon(iconId) : null, el("span", { text: label })]);
  }

  /** `action` is an optional toastAction() spec - anything the message wants
   * the reader to be able to do lives in the toast itself, not in a separate
   * panel. Dismissal runs through timeMessage(), so the countdown is visible
   * and pauses while the toast is hovered or focused - otherwise a 5s toast
   * would pull its own link out from under the click. */
  function toast(type, title, text, action) {
    const iconId = type === "success" ? "i-check-circle" : type === "error" ? "i-alert" : "i-alert";
    const node = el("div", { class: `toast is-${type}` }, [
      icon(iconId, "toast-icon"),
      el("div", { class: "toast-body" }, [
        el("p", { class: "toast-title", text: title }),
        text ? el("p", { class: "toast-text", text }) : null,
        action ? toastAction(action) : null,
      ]),
      el(
        "button",
        {
          class: "btn-icon",
          "aria-label": "Dismiss notification",
          onClick: () => dismiss(),
        },
        [icon("i-x")]
      ),
    ]);

    let removed = false;
    function dismiss() {
      if (removed) return;
      removed = true;
      cancelMessageTimer(node);
      node.classList.add("is-leaving");
      window.setTimeout(() => node.remove(), 160);
    }

    dom.toasts.append(node);
    timeMessage(node, MESSAGE_MS[type] || MESSAGE_MS.success, dismiss);
  }

  /* ========================= TIMED MESSAGES ========================= */

  /** How long a message that isn't a toast stays up. Errors get longer: they
   * usually ask the reader to go and do something about them. */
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

  /* =========================== 6. COMBOBOX =========================== */

  /**
   * Accessible searchable combobox - single-select by default, or a
   * multi-select (pass `multi: true`) that shows picks as removable chips
   * and stays open across picks instead of closing after the first one.
   * Returns { setOptions, setLoading, setDisabled, reset, getValue }.
   * getValue() returns the picked option (or null) for single-select, and
   * an array of picked options for multi-select.
   */
  function createCombobox({ mount, key, placeholder, searchPlaceholder, emptyText, onChange, multi = false }) {
    let options = [];
    let filtered = [];
    let value = multi ? [] : null;
    let activeIndex = -1;
    let open = false;
    let loading = false;

    // One input serves as both the value display and the filter box (click
    // it to type directly); the arrow button is a separate, explicit way to
    // pop open the full unfiltered list. No separate search box in the panel.
    const input = el("input", {
      type: "text",
      class: "combobox-input",
      id: `${key}Trigger`,
      placeholder,
      autocomplete: "off",
      role: "combobox",
      "aria-haspopup": "listbox",
      "aria-expanded": "false",
      "aria-controls": `${key}Listbox`,
      "aria-autocomplete": "list",
      "aria-label": searchPlaceholder || placeholder,
    });

    const arrow = el(
      "button",
      { type: "button", class: "combobox-arrow", tabindex: "-1", "aria-label": `Show all ${placeholder.toLowerCase()}` },
      [icon("i-chevron", "combobox-caret")]
    );

    const chips = multi ? el("div", { class: "combobox-chips" }) : null;
    const field = el("div", { class: `combobox-field${multi ? " is-multi" : ""}` }, [chips, input, arrow]);

    const listbox = el("ul", { class: "combobox-list", id: `${key}Listbox`, role: "listbox" });
    const popover = el("div", { class: "combobox-popover", hidden: true }, [listbox]);

    mount.append(field);
    // The popover is appended to <body> (not `mount`) so it can never be
    // clipped by an ancestor's `overflow: hidden` (e.g. .panel) — its
    // position is computed from the field's rect each time it opens.
    document.body.append(popover);

    function positionPopover() {
      const rect = field.getBoundingClientRect();
      popover.style.top = `${rect.bottom + window.scrollY + 6}px`;
      popover.style.left = `${rect.left + window.scrollX}px`;
      popover.style.width = `${rect.width}px`;
    }

    function isPicked(opt) {
      return multi ? value.some((v) => v.id === opt.id) : value && value.id === opt.id;
    }

    function syncInputDisplay() {
      input.value = multi ? "" : value ? value.name : "";
    }
    syncInputDisplay();

    function renderChips() {
      if (!chips) return;
      // Once at least one chip is picked, the "Select ..." placeholder has
      // nothing left to say - clear it so it doesn't linger next to the chips.
      input.placeholder = value.length ? "" : placeholder;
      clear(chips);
      value.forEach((opt) => {
        chips.append(
          el("span", { class: "combobox-chip" }, [
            el("span", { text: opt.name }),
            el(
              "button",
              {
                type: "button",
                class: "combobox-chip-remove",
                "aria-label": `Remove ${opt.name}`,
                onMousedown: (event) => {
                  event.preventDefault();
                  toggle(opt);
                },
              },
              [icon("i-x")]
            ),
          ])
        );
      });
    }
    if (multi) renderChips();

    function renderList() {
      clear(listbox);
      if (!filtered.length) {
        listbox.append(el("li", { class: "combobox-empty", text: emptyText || "No matches found" }));
        input.removeAttribute("aria-activedescendant");
        return;
      }
      filtered.forEach((opt, index) => {
        const optionId = `${key}-opt-${index}`;
        const button = el(
          "button",
          {
            type: "button",
            class: `combobox-option${index === activeIndex ? " is-active" : ""}`,
            id: optionId,
            role: "option",
            "aria-selected": isPicked(opt) ? "true" : "false",
            onMousedown: (event) => {
              event.preventDefault(); // keep focus in the input, don't fire a blur first
              multi ? toggle(opt) : select(opt);
            },
            onMousemove: () => setActive(index, false),
          },
          [
            el("span", { class: "combobox-option-name", text: opt.name }),
            opt.meta ? el("span", { class: "combobox-option-meta", text: opt.meta }) : null,
            icon("i-check", "combobox-option-check"),
          ]
        );
        listbox.append(el("li", { role: "presentation" }, [button]));
      });
      if (activeIndex >= 0 && filtered[activeIndex]) {
        input.setAttribute("aria-activedescendant", `${key}-opt-${activeIndex}`);
      }
    }

    function setActive(index, scroll = true) {
      activeIndex = index;
      $$(".combobox-option", listbox).forEach((node, i) => {
        node.classList.toggle("is-active", i === index);
        if (i === index && scroll) node.scrollIntoView({ block: "nearest" });
      });
      if (filtered[index]) input.setAttribute("aria-activedescendant", `${key}-opt-${index}`);
    }

    function applyFilter() {
      const term = input.value.trim().toLowerCase();
      filtered = term ? options.filter((o) => o.name.toLowerCase().includes(term)) : options.slice();
      activeIndex = filtered.length ? 0 : -1;
      renderList();
    }

    function openPopover() {
      if (open || input.disabled) return;
      open = true;
      positionPopover();
      popover.hidden = false;
      field.classList.add("is-open");
      input.setAttribute("aria-expanded", "true");
      input.value = ""; // clicking in (or the arrow) always shows the full list first
      applyFilter();
      if (!multi) {
        const selectedIndex = filtered.findIndex((o) => value && o.id === value.id);
        if (selectedIndex >= 0) setActive(selectedIndex);
      }
      document.addEventListener("mousedown", onOutside, true);
      window.addEventListener("resize", onViewportChange);
      window.addEventListener("scroll", onViewportChange, true);
    }

    function closePopover(refocus) {
      if (!open) return;
      open = false;
      popover.hidden = true;
      field.classList.remove("is-open");
      input.setAttribute("aria-expanded", "false");
      document.removeEventListener("mousedown", onOutside, true);
      window.removeEventListener("resize", onViewportChange);
      window.removeEventListener("scroll", onViewportChange, true);
      syncInputDisplay();
      if (refocus) input.focus();
    }

    function onOutside(event) {
      if (!mount.contains(event.target) && !popover.contains(event.target)) closePopover(false);
    }

    // The popover is positioned in document coordinates (see positionPopover),
    // which already tracks whole-page scrolling correctly with no extra work.
    // This only has to handle the field itself moving under the popover -
    // a resize/reflow, or scrolling inside some other scrollable ancestor.
    function onViewportChange() {
      positionPopover();
    }

    function select(option) {
      value = option;
      syncInputDisplay();
      closePopover(true);
      onChange(option);
    }

    /** Multi-select: adds/removes `option`, keeps the popover open so the
     * user can keep picking, and refocuses the (now-cleared) filter box. */
    function toggle(option) {
      const index = value.findIndex((v) => v.id === option.id);
      if (index >= 0) value.splice(index, 1);
      else value.push(option);
      renderChips();
      if (open) {
        input.value = "";
        applyFilter();
        input.focus();
      }
      onChange(value.slice());
    }

    input.addEventListener("focus", () => openPopover());
    input.addEventListener("click", () => {
      if (!open) openPopover();
    });
    input.addEventListener("input", () => {
      if (!open) openPopover();
      else applyFilter();
    });

    input.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (!open) return openPopover();
        if (filtered.length) setActive((activeIndex + 1) % filtered.length);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        if (filtered.length) setActive((activeIndex - 1 + filtered.length) % filtered.length);
      } else if (event.key === "Home") {
        event.preventDefault();
        if (filtered.length) setActive(0);
      } else if (event.key === "End") {
        event.preventDefault();
        if (filtered.length) setActive(filtered.length - 1);
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (open && filtered[activeIndex]) (multi ? toggle : select)(filtered[activeIndex]);
      } else if (event.key === "Backspace" && multi && !input.value && value.length) {
        toggle(value[value.length - 1]);
      } else if (event.key === "Escape") {
        event.preventDefault();
        closePopover(true);
      } else if (event.key === "Tab") {
        closePopover(false);
      }
    });

    arrow.addEventListener("mousedown", (event) => {
      event.preventDefault(); // don't steal focus before we act
      if (open) {
        closePopover(true);
      } else {
        input.focus();
        openPopover();
      }
    });

    return {
      setOptions(list) {
        options = list;
        loading = false;
        input.disabled = false;
        arrow.disabled = false;
        field.classList.remove("is-disabled");
        input.placeholder = multi && value.length ? "" : placeholder;
        applyFilter();
      },
      setLoading(isLoading) {
        loading = isLoading;
        if (isLoading) {
          closePopover(false);
          input.disabled = true;
          arrow.disabled = true;
          field.classList.add("is-disabled");
          input.value = "";
          input.placeholder = "Loading…";
        }
      },
      setDisabled(disabled, disabledPlaceholder) {
        input.disabled = disabled;
        arrow.disabled = disabled;
        field.classList.toggle("is-disabled", disabled);
        if (disabled) {
          closePopover(false);
          value = multi ? [] : null;
          options = [];
          input.value = "";
          input.placeholder = disabledPlaceholder || placeholder;
          if (multi) renderChips();
        }
      },
      reset() {
        value = multi ? [] : null;
        syncInputDisplay();
        if (multi) renderChips();
      },
      /** Renames every known option in place (same objects held by `value`,
       * so already-picked chips relabel too) - used when the language
       * toggle changes what a sector/group's display name should be,
       * without disturbing what's currently selected. */
      relabel(getName) {
        options.forEach((opt) => {
          const name = getName(opt.id);
          if (name) opt.name = name;
        });
        if (multi) {
          value.forEach((opt) => {
            const name = getName(opt.id);
            if (name) opt.name = name;
          });
          renderChips();
        } else {
          if (value) {
            const name = getName(value.id);
            if (name) value.name = name;
          }
          syncInputDisplay();
        }
        if (open) renderList();
      },
      getValue: () => (multi ? value.slice() : value),
    };
  }

  /* ====================== 7. STEPS, SUMMARY, ALERTS ====================== */

  function setStepValue(name, text) {
    const node = $(`[data-step-value="${name}"]`, dom.steps);
    if (node) node.textContent = text || "";
  }

  /** "Not selected" | "Engagement" | "3 indicator groups". */
  function groupsSummaryText() {
    if (!state.groups.length) return "";
    if (state.groups.length === 1) return state.groups[0].name;
    return plural(state.groups.length, "indicator group");
  }

  /** "Not selected" | "Livelihood" | "3 sectors". */
  function sectorsSummaryText() {
    if (!state.sectors.length) return "";
    if (state.sectors.length === 1) return state.sectors[0].name;
    return plural(state.sectors.length, "sector");
  }

  function renderSteps() {
    const done = {
      1: state.sectors.length > 0,
      2: state.groups.length > 0,
      3: state.order.length > 0,
    };
    let current = 1;
    if (state.sectors.length) current = 2;
    if (state.groups.length) current = 3;

    $$(".step", dom.steps).forEach((node) => {
      const step = Number(node.dataset.step);
      node.classList.toggle("is-done", done[step] && step < 3);
      node.classList.toggle("is-current", step === current);
      if (step === 3 && done[3]) node.classList.add("is-done");
    });

    setStepValue("sector", sectorsSummaryText());
    setStepValue("group", groupsSummaryText());
    setStepValue("questions", state.order.length ? `${state.order.length} selected` : "");
  }

  function setSummary(name, text) {
    const node = $(`[data-summary="${name}"]`);
    if (!node) return;
    node.textContent = text || "Not selected";
    node.classList.toggle("is-empty", !text);
  }

  function renderSummary() {
    setSummary("sector", sectorsSummaryText());
    setSummary("group", groupsSummaryText());

    const selected = state.order.map((id) => state.selected.get(id)).filter(Boolean);
    const indicators = new Set(selected.map((q) => q.indicator));
    const sectors = new Set(selected.map((q) => q.sector_id));

    if (indicators.size > 1) {
      const parts = [plural(indicators.size, "indicator")];
      if (sectors.size > 1) parts.push(plural(sectors.size, "sector"));
      $('[data-summary="scope"]').textContent = parts.join(" · ");
      dom.summaryScopeRow.hidden = false;
    } else {
      dom.summaryScopeRow.hidden = true;
    }

    dom.summaryTotal.textContent = String(state.order.length);
    dom.previewCount.textContent = String(state.order.length);
    dom.previewCount.classList.toggle("is-zero", state.order.length === 0);
    dom.btnGenerate.disabled = state.order.length === 0 || state.isGenerating;
    dom.btnClearAll.disabled = state.order.length === 0;
  }

  function showSelectionError(message, onRetry) {
    clear(dom.selectionAlert);
    if (!message) return;
    const node = el("div", { class: "alert" }, [
      icon("i-alert"),
      el("div", { class: "alert-body" }, [
        message,
        onRetry
          ? el("div", { style: "margin-top:6px" }, [
              el("button", { type: "button", class: "btn btn-link", text: "Try again", onClick: onRetry }),
            ])
          : null,
      ]),
    ]);
    dom.selectionAlert.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }

  /* ====================== 8. QUESTION LIST RENDERING ====================== */

  function stateBlock({ iconId, title, text, action, isError }) {
    return el("div", { class: `state${isError ? " is-error" : ""}` }, [
      el("div", { class: "state-icon" }, [icon(iconId)]),
      el("p", { class: "state-title", text: title }),
      text ? el("p", { class: "state-text", text }) : null,
      action ? el("div", { class: "state-action" }, [action]) : null,
    ]);
  }

  function showSkeletons(count = 4) {
    clear(dom.list);
    for (let i = 0; i < count; i += 1) {
      dom.list.append(
        el("div", { class: "skeleton-row" }, [
          el("div", { class: "skeleton skeleton-box" }),
          el("div", { class: "skeleton-lines" }, [
            el("div", { class: "skeleton skeleton-line", style: "width:72%" }),
            el("div", { class: "skeleton skeleton-line", style: "width:42%" }),
          ]),
        ])
      );
    }
  }

  function visibleQuestions() {
    const term = state.filter.search.trim().toLowerCase();
    return state.questions.filter((q) => {
      if (state.filter.type !== "all" && typeGroup(q.answer_type) !== state.filter.type) return false;
      if (!term) return true;
      const haystack = [
        q.text,
        q.text_ar || "",
        q.indicator,
        q.indicator_ar || "",
        ...(q.suggested_answers || []),
        ...(q.suggested_answers_ar || []),
        q.notes || "",
        q.hint || "",
        q.hint_ar || "",
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(term);
    });
  }

  function buildQuestionCard(q) {
    const isSelected = state.selected.has(q.id);
    const choices = qChoices(q);
    const hint = qHint(q);

    const checkbox = el("input", {
      type: "checkbox",
      class: "qcard-check",
      checked: isSelected,
      "aria-label": qText(q),
      onChange: (event) => toggleQuestion(q, event.target.checked),
    });

    const card = el("label", { class: `qcard${isSelected ? " is-selected" : ""}`, dataset: { id: q.id } }, [
      checkbox,
      el("span", { class: "qcard-box" }, [icon("i-check")]),
      el("div", { class: "qcard-body" }, [
        el("p", { class: "qcard-text", text: qText(q) }),
        el("div", { class: "qcard-meta" }, [
          el("span", { class: "badge badge-type", text: TYPE_LABELS[q.answer_type] || q.answer_type }),
          el("span", { class: "chip" }, [icon("i-tag"), el("span", { text: qIndicator(q) })]),
          el("span", { class: "chip" }, [icon("i-folder"), el("span", { text: groupNameFor(q) })]),
          el("span", { class: "chip" }, [icon("i-layers"), el("span", { text: sectorNameFor(q) })]),
        ]),
        choices.length
          ? el("div", { class: "qcard-choices" }, [
              el("p", { class: "choices-label", text: `Answer choices (${choices.length})` }),
              el(
                "div",
                { class: `choices-list${q.answer_type === "multi_choice" ? " is-multi" : ""}` },
                choices.map((choice) => el("span", { class: "choice", text: choice }))
              ),
            ])
          : null,
        hint ? el("p", { class: "qcard-note", text: `Expected answer: ${hint}` }) : null,
      ]),
    ]);

    return card;
  }

  /** Looks up a sector/group's display name straight from the raw
   * bilingual data cached from the API (not the picked-option objects,
   * which only exist once something is selected) - used both for the
   * question cards' chips and to relabel the comboboxes when the
   * language toggle changes. */
  function sectorNameById(id) {
    const raw = (state.cache.sectors || []).find((s) => s.id === id);
    return raw ? pickText(raw.name, raw.name_ar, state.language) : null;
  }

  function groupNameById(id) {
    for (const list of state.cache.groups.values()) {
      const raw = list.find((g) => g.id === id);
      if (raw) return pickText(raw.name, raw.name_ar, state.language);
    }
    return null;
  }

  function groupNameFor(q) {
    const picked = state.groups.find((g) => g.id === q.indicator_group_id);
    if (picked) return picked.name;
    return groupNameById(q.indicator_group_id) || q.indicator_group_id;
  }

  function sectorNameFor(q) {
    const picked = state.sectors.find((s) => s.id === q.sector_id);
    if (picked) return picked.name;
    return sectorNameById(q.sector_id) || q.sector_id;
  }

  function renderQuestions() {
    clear(dom.list);

    if (!state.groups.length) {
      dom.toolbar.hidden = true;
      dom.questionsShown.hidden = true;
      dom.questionsSub.textContent = "Select one or more indicator groups to load their questions.";
      dom.list.append(
        stateBlock({
          iconId: "i-list",
          title: "No indicator group selected yet",
          text: "Pick at least one sector and indicator group above to see the questions available for export.",
        })
      );
      return;
    }

    const visible = visibleQuestions();
    dom.toolbar.hidden = false;
    dom.questionsSub.textContent = `${plural(state.questions.length, "question")} in ${groupsSummaryText()}`;
    dom.questionsShown.hidden = false;
    dom.questionsShown.textContent =
      visible.length === state.questions.length
        ? `${state.questions.length} shown`
        : `${visible.length} of ${state.questions.length} shown`;

    if (!visible.length) {
      dom.list.append(
        stateBlock({
          iconId: "i-search",
          title: "No questions match your filters",
          text: "Try a different search term or answer type.",
          action: el("button", {
            type: "button",
            class: "btn btn-secondary btn-sm",
            text: "Reset filters",
            onClick: resetFilters,
          }),
        })
      );
      return;
    }

    const fragment = document.createDocumentFragment();
    visible.forEach((q) => fragment.append(buildQuestionCard(q)));
    dom.list.append(fragment);
  }

  function resetFilters() {
    state.filter.search = "";
    state.filter.type = "all";
    dom.search.value = "";
    dom.searchClear.hidden = true;
    $$("button", dom.typeFilter).forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.type === "all")));
    renderQuestions();
  }

  /* ========================= 9. SELECTION LOGIC ========================= */

  function toggleQuestion(question, shouldSelect) {
    if (shouldSelect) {
      if (!state.selected.has(question.id)) {
        state.selected.set(question.id, question);
        state.order.push(question.id);
      }
    } else {
      state.selected.delete(question.id);
      state.order = state.order.filter((id) => id !== question.id);
      pruneLogic();
    }
    syncCardStates();
    renderPreview();
    renderSummary();
    renderSteps();
  }

  /** Keeps card visuals in sync without re-rendering the whole list. */
  function syncCardStates() {
    $$(".qcard", dom.list).forEach((card) => {
      const selected = state.selected.has(card.dataset.id);
      card.classList.toggle("is-selected", selected);
      const input = $(".qcard-check", card);
      if (input) input.checked = selected;
    });
  }

  function selectAllVisible() {
    const visible = visibleQuestions();
    let added = 0;
    visible.forEach((q) => {
      if (!state.selected.has(q.id)) {
        state.selected.set(q.id, q);
        state.order.push(q.id);
        added += 1;
      }
    });
    syncCardStates();
    renderPreview();
    renderSummary();
    renderSteps();
    if (added) toast("info", `Added ${plural(added, "question")}`, "They are listed in the questionnaire preview.");
  }

  function clearVisible() {
    const visibleIds = new Set(visibleQuestions().map((q) => q.id));
    let removed = 0;
    visibleIds.forEach((id) => {
      if (state.selected.delete(id)) removed += 1;
    });
    state.order = state.order.filter((id) => !visibleIds.has(id));
    pruneLogic();
    syncCardStates();
    renderPreview();
    renderSummary();
    renderSteps();
    if (removed) toast("info", `Removed ${plural(removed, "question")}`, "The questionnaire preview was updated.");
  }

  function clearAll() {
    if (!state.order.length) return;
    const count = state.order.length;
    state.selected.clear();
    state.order = [];
    pruneLogic();
    syncCardStates();
    renderPreview();
    renderSummary();
    renderSteps();
    toast("info", "Selection cleared", `${plural(count, "question")} removed from the questionnaire.`);
  }

  /* ========================== 10. PREVIEW LIST ========================== */

  function moveQuestion(id, delta) {
    const index = state.order.indexOf(id);
    const target = index + delta;
    if (index < 0 || target < 0 || target >= state.order.length) return;
    const [moved] = state.order.splice(index, 1);
    state.order.splice(target, 0, moved);
    renderPreview();
  }

  /** Builds one preview <li> - shared by the sidebar list and the full-view
   * modal, so both stay in lockstep instead of drifting apart. */
  function buildPreviewItem(id, index) {
    const q = state.selected.get(id);
    if (!q) return null;
    const choices = qChoices(q);
    const choiceSummary = choices.length
      ? `${TYPE_LABELS[q.answer_type]} · ${plural(choices.length, "choice")}`
      : TYPE_LABELS[q.answer_type] || q.answer_type;

    const isOpen = state.logicOpen === id;
    // Arabic-only questions read right-to-left, so the whole row mirrors:
    // the number sits at the reading-start (right), the buttons trail at
    // the far left, and the notes line (fixed below) lines up under the
    // question instead of under the number.
    const isRtlRow = state.language === "ar";
    return el("li", { class: `preview-item${isOpen ? " is-editing" : ""}${isRtlRow ? " is-rtl-row" : ""}` }, [
      el("span", { class: "preview-index", text: String(index + 1) }),
      el("div", { class: "preview-body" }, [
        el("p", { class: "preview-text", text: qText(q) }),
        el("p", { class: "preview-meta", text: `${qIndicator(q)} · ${choiceSummary}` }),
        el("div", { class: "logic-badges", dataset: { logicBadges: id } }, logicBadges(id)),
      ]),
      el("div", { class: "preview-actions" }, actionButtons(isRtlRow, isOpen, id, index, q)),
      isOpen ? buildLogicEditor(q) : null,
    ]);
  }

  /** The row's 4 action icons - Remove/Up/Down/Skip-logic for Arabic rows
   * (reads right-to-left, so this order reads first-to-last), reversed for
   * English/mixed rows (which read left-to-right the other way). */
  function actionButtons(isRtlRow, isOpen, id, index, q) {
    const buttons = [
      el(
        "button",
        {
          type: "button",
          class: "btn-icon is-danger",
          title: "Remove",
          "aria-label": `Remove question ${index + 1}`,
          onClick: () => toggleQuestion(q, false),
        },
        [icon("i-x")]
      ),
      el(
        "button",
        {
          type: "button",
          class: "btn-icon",
          title: "Move up",
          "aria-label": `Move question ${index + 1} up`,
          disabled: index === 0,
          onClick: () => moveQuestion(id, -1),
        },
        [icon("i-up")]
      ),
      el(
        "button",
        {
          type: "button",
          class: "btn-icon",
          title: "Move down",
          "aria-label": `Move question ${index + 1} down`,
          disabled: index === state.order.length - 1,
          onClick: () => moveQuestion(id, 1),
        },
        [icon("i-down")]
      ),
      el(
        "button",
        {
          type: "button",
          class: `btn-icon${isOpen || hasLogic(id) ? " is-active" : ""}`,
          title: "Skip logic & validation",
          "aria-label": `Skip logic and validation for question ${index + 1}`,
          "aria-expanded": isOpen ? "true" : "false",
          onClick: () => {
            state.logicOpen = isOpen ? null : id;
            renderPreview();
          },
        },
        [icon("i-logic")]
      ),
    ];
    return isRtlRow ? buttons : buttons.reverse();
  }

  /** Fills one list container (the sidebar's compact list, or the full-view
   * modal's roomier one) with the same items, in the same order. */
  function buildPreviewList(container) {
    clear(container);

    if (!state.order.length) {
      container.append(
        stateBlock({
          iconId: "i-inbox",
          title: "No questions selected",
          text: "Tick questions in the list to build your questionnaire.",
        })
      );
      $(".state", container).classList.add("state-sm");
      return;
    }

    state.order.forEach((id, index) => {
      const item = buildPreviewItem(id, index);
      if (item) container.append(item);
    });
  }

  /** Re-renders the sidebar preview list, plus the full-view modal's own
   * copy when it's open, so both always agree with the current state. */
  function renderPreview() {
    renderBulkOtherSpecify();
    buildPreviewList(dom.previewList);
    if (!dom.logicModalOverlay.hidden) buildPreviewList(dom.previewListModal);
  }

  /* =================== 10b. SKIP LOGIC & VALIDATION =================== */

  // Mirrors backend/app/xlsform_adapter.py: in the XLSForm, questions are
  // grouped by indicator group (groups in first-appearance order), so a
  // question can only depend on one that is *written* before it there.
  function writtenOrder() {
    const byGroup = new Map();
    state.order.forEach((id) => {
      const q = state.selected.get(id);
      if (!q) return;
      if (!byGroup.has(q.indicator_group_id)) byGroup.set(q.indicator_group_id, []);
      byGroup.get(q.indicator_group_id).push(id);
    });
    return [...byGroup.values()].flat();
  }

  const isChoice = (q) => q.answer_type === "single_choice" || q.answer_type === "multi_choice";

  // Matches an "Other" choice in the question's own (always-English)
  // suggested_answers list, regardless of what language is displayed.
  const OTHER_CHOICE_RE = /other|أخرى|اخرى|آخر|غير ذلك/i;
  const hasOtherChoice = (q) => isChoice(q) && (q.suggested_answers || []).some((c) => OTHER_CHOICE_RE.test(c));

  const SKIP_OPERATORS = {
    single_choice: [["=", "is"], ["!=", "is not"]],
    multi_choice: [["selected", "includes"], ["not_selected", "does not include"]],
    numeric: [["=", "="], ["!=", "≠"], [">", ">"], [">=", "≥"], ["<", "<"], ["<=", "≤"]],
    text: [["=", "is"], ["!=", "is not"]],
  };

  function getLogic(id) {
    if (!state.logic.has(id)) state.logic.set(id, { skip: null, validation: null, otherSpecify: false });
    return state.logic.get(id);
  }

  const skipIsSet = (rule) => Boolean(rule && rule.question_id && rule.value !== "" && rule.value !== null);
  const validationIsSet = (rule) => Boolean(rule && (rule.min !== null || rule.max !== null));
  const hasLogic = (id) => {
    const rules = state.logic.get(id);
    return Boolean(rules && (skipIsSet(rules.skip) || validationIsSet(rules.validation) || rules.otherSpecify));
  };

  /** Every currently-selected question that could take "Other" specify
   * logic - skip logic stays a manual, per-question choice, but "Other"
   * specify has one master switch that applies it to all of them at once. */
  function otherSpecifyEligible() {
    return state.order.map((id) => state.selected.get(id)).filter((q) => q && hasOtherChoice(q));
  }

  function allOtherSpecifyOn(eligible) {
    return eligible.length > 0 && eligible.every((q) => getLogic(q.id).otherSpecify);
  }

  function toggleOtherSpecifyForAll() {
    const eligible = otherSpecifyEligible();
    if (!eligible.length) return;
    const turnOn = !allOtherSpecifyOn(eligible);
    eligible.forEach((q) => {
      getLogic(q.id).otherSpecify = turnOn;
    });
    renderPreview();
    toast(
      "info",
      turnOn ? `"Other" specify turned on for all` : `"Other" specify turned off for all`,
      `Applied to ${plural(eligible.length, "question")}.`
    );
  }

  /** Shows/hides and paints the master "Other" specify switch above the
   * preview list - only when at least one selected question has an
   * "Other" choice to toggle. There are two copies of this bar (the
   * sidebar's and the full-view modal's), kept in sync together. */
  function renderBulkOtherSpecify() {
    const eligible = otherSpecifyEligible();
    const bars = $$("[data-bulk-other-specify]");
    if (!eligible.length) {
      bars.forEach((bar) => {
        bar.hidden = true;
      });
      return;
    }
    const on = allOtherSpecifyOn(eligible);
    bars.forEach((bar) => {
      bar.hidden = false;
      $(".bulk-action-label", bar).textContent = `"Other" specify, ${plural(eligible.length, "question")}`;
      $(".logic-switch", bar).setAttribute("aria-checked", on ? "true" : "false");
    });
  }

  /** Drops logic for deselected questions, and skip rules whose parent was deselected. */
  function pruneLogic() {
    for (const [id, rules] of state.logic) {
      if (!state.selected.has(id)) {
        state.logic.delete(id);
        continue;
      }
      if (rules.skip && !state.selected.has(rules.skip.question_id)) rules.skip = null;
    }
    if (state.logicOpen && !state.selected.has(state.logicOpen)) state.logicOpen = null;
  }

  /** Only fully-filled rules are sent; half-edited ones are ignored. */
  function logicPayload() {
    const payload = {};
    for (const [id, rules] of state.logic) {
      if (!state.selected.has(id)) continue;
      const entry = {};
      if (skipIsSet(rules.skip)) entry.skip = { ...rules.skip, value: String(rules.skip.value) };
      if (validationIsSet(rules.validation)) entry.validation = rules.validation;
      if (rules.otherSpecify) entry.other_specify = true;
      if (Object.keys(entry).length) payload[id] = entry;
    }
    return payload;
  }

  function previewNumber(id) {
    return state.order.indexOf(id) + 1;
  }

  function logicBadges(id) {
    const rules = state.logic.get(id);
    if (!rules) return [];
    const badges = [];
    if (skipIsSet(rules.skip)) {
      const written = writtenOrder();
      const ok = written.indexOf(rules.skip.question_id) < written.indexOf(id);
      const parent = state.selected.get(rules.skip.question_id);
      const opLabel = (SKIP_OPERATORS[parent.answer_type].find(([op]) => op === rules.skip.operator) || [])[1] || "";
      const valueLabel = isChoice(parent) ? qChoices(parent)[Number(rules.skip.value)] : rules.skip.value;
      badges.push(
        ok
          ? el("span", {
              class: "logic-badge",
              text: `Shown if Q${previewNumber(rules.skip.question_id)} ${opLabel} ${valueLabel}`,
            })
          : el("span", {
              class: "logic-badge is-warning",
              text: `Q${previewNumber(rules.skip.question_id)} comes after this in the form`,
              title: "Skip logic must depend on an earlier question. Move this question below it.",
            })
      );
    }
    if (validationIsSet(rules.validation)) {
      const { min, max } = rules.validation;
      const range = min !== null && max !== null ? `${min}–${max}` : min !== null ? `≥ ${min}` : `≤ ${max}`;
      badges.push(el("span", { class: "logic-badge is-validation", text: `Validation ${range}` }));
    }
    if (rules.otherSpecify) {
      badges.push(el("span", { class: "logic-badge", text: `"Other" requires specifying` }));
    }
    return badges;
  }

  /** Repaints just one row's badges + logic-button state - used while typing
   * in the editor, where re-rendering the whole list would steal focus. */
  function paintLogicBadges(id) {
    // The sidebar list and the full-view modal can both be showing this
    // question's row at once, each with its own badge holder - repaint both.
    document.querySelectorAll(`[data-logic-badges="${CSS.escape(id)}"]`).forEach((holder) => {
      clear(holder);
      logicBadges(id).forEach((badge) => holder.append(badge));
    });
  }

  function buildLogicEditor(q) {
    const rules = getLogic(q.id);
    const written = writtenOrder();
    const earlier = written.slice(0, written.indexOf(q.id)).map((id) => state.selected.get(id));

    // ---- Skip logic - a single Kobo-style "only show if..." condition ----
    const parent = rules.skip ? state.selected.get(rules.skip.question_id) : null;

    const parentSelect = el(
      "select",
      {
        class: "skip-underline",
        "aria-label": "Only show this question if the answer to",
        onChange: (event) => {
          const parentId = event.target.value;
          if (!parentId) {
            rules.skip = null;
          } else {
            const p = state.selected.get(parentId);
            rules.skip = {
              question_id: parentId,
              operator: SKIP_OPERATORS[p.answer_type][0][0],
              value: isChoice(p) ? "0" : "",
            };
          }
          renderPreview();
        },
      },
      [
        el("option", { value: "", text: "Select a question…" }),
        ...earlier.map((p) =>
          el("option", {
            value: p.id,
            selected: parent && parent.id === p.id,
            text: `Q${previewNumber(p.id)}. ${qText(p).split("\n")[0]}`,
          })
        ),
      ]
    );

    const skipRowChildren = [parentSelect];
    if (parent) {
      const operatorSelect = el(
        "select",
        {
          class: "skip-operator",
          "aria-label": "Condition",
          onChange: (event) => {
            rules.skip.operator = event.target.value;
            paintLogicBadges(q.id);
          },
        },
        SKIP_OPERATORS[parent.answer_type].map(([value, label]) =>
          el("option", { value, text: label, selected: rules.skip.operator === value })
        )
      );

      const valueControl = isChoice(parent)
        ? el(
            "select",
            {
              class: "skip-value",
              "aria-label": "Answer",
              onChange: (event) => {
                rules.skip.value = event.target.value;
                paintLogicBadges(q.id);
              },
            },
            qChoices(parent).map((choice, i) =>
              el("option", { value: String(i), text: choice, selected: String(rules.skip.value) === String(i) })
            )
          )
        : el("input", {
            class: "skip-value",
            type: parent.answer_type === "numeric" ? "number" : "text",
            step: parent.answer_type === "numeric" ? "any" : null,
            placeholder: parent.answer_type === "numeric" ? "Number" : "Answer text",
            value: rules.skip.value,
            "aria-label": "Answer",
            onInput: (event) => {
              rules.skip.value = event.target.value;
              paintLogicBadges(q.id);
            },
          });

      skipRowChildren.push(
        operatorSelect,
        valueControl,
        el(
          "button",
          {
            type: "button",
            class: "btn-icon is-danger",
            title: "Remove this condition",
            "aria-label": "Remove this condition",
            onClick: () => {
              rules.skip = null;
              renderPreview();
            },
          },
          [icon("i-trash")]
        )
      );
    }

    const skipSection = el("div", { class: "logic-section" }, [
      el("p", { class: "skip-heading", text: "This question will only be displayed if the following conditions apply" }),
      earlier.length
        ? el("div", { class: "skip-row" }, skipRowChildren)
        : el("p", { class: "logic-empty", text: "No earlier question in the form to depend on." }),
    ]);

    // ---- "Other" needs a specify text box ----
    // Only shown for choice questions that actually have an "Other" option -
    // there's nothing to switch on otherwise.
    const otherSpecifySection = hasOtherChoice(q)
      ? el("div", { class: "logic-section" }, [
          el("p", { class: "logic-title", text: "“Other” needs a specify text box" }),
          el("div", { class: "logic-switch-row" }, [
            el("span", {
              class: "logic-field-label",
              text: "Require the respondent to type what they mean when they pick “Other”",
            }),
            el("button", {
              type: "button",
              class: "logic-switch",
              role: "switch",
              "aria-checked": rules.otherSpecify ? "true" : "false",
              "aria-label": "Require a specify text box when “Other” is chosen",
              onClick: () => {
                rules.otherSpecify = !rules.otherSpecify;
                renderPreview();
              },
            }),
          ]),
        ])
      : null;

    return el("div", { class: "logic-editor" }, [skipSection, otherSpecifySection]);
  }

  /* ======================= 11. CASCADING SELECTORS ======================= */

  const sectorBox = createCombobox({
    mount: $('[data-combobox="sector"]'),
    key: "sector",
    placeholder: "Select sectors",
    searchPlaceholder: "Search sectors…",
    emptyText: "No sectors found",
    onChange: onSectorsChange,
    multi: true,
  });

  const groupBox = createCombobox({
    mount: $('[data-combobox="group"]'),
    key: "group",
    placeholder: "Select indicator groups",
    searchPlaceholder: "Search indicator groups…",
    emptyText: "No indicator groups found",
    onChange: onGroupsChange,
    multi: true,
  });

  groupBox.setDisabled(true, "Select a sector first");

  function setHint(name, text) {
    const node = $(`[data-hint="${name}"]`);
    if (node) node.textContent = text;
  }

  /** Fires with the full set of currently-picked sectors every time one is
   * added or removed (multi-select combobox). Fetches (and caches) each
   * sector's indicator groups and offers the union of all picked sectors'
   * groups, in the order the sectors were picked. Picking/unpicking a
   * sector always resets the group selection below it, same as before. */
  async function onSectorsChange(selectedSectors) {
    state.sectors = selectedSectors;
    state.groups = [];
    state.questions = [];
    groupBox.reset();
    renderQuestions();
    renderSteps();
    renderSummary();

    if (!selectedSectors.length) {
      groupBox.setDisabled(true, "Select a sector first");
      setHint("sector", `${plural(state.cache.sectors.length, "sector")} available.`);
      setHint("group", "Available after a sector is selected.");
      return;
    }

    setHint("sector", sectorsSummaryText());
    setHint("group", "Loading indicator groups…");
    groupBox.setDisabled(false);
    groupBox.setLoading(true);
    try {
      const perSector = await Promise.all(
        selectedSectors.map((s) => cached(state.cache.groups, s.id, () => api.groups(s.id)))
      );
      // Group ids are sector-prefixed and therefore unique across sectors,
      // so a plain concat is already the union.
      const groups = perSector.flat();
      groupBox.setOptions(
        groups.map((g) => ({
          id: g.id,
          name: pickText(g.name, g.name_ar, state.language),
          meta: plural(g.question_count, "question"),
          raw: g,
        }))
      );
      setHint("group", `${plural(groups.length, "indicator group")} in ${sectorsSummaryText()}`);
      showSelectionError(null);
    } catch (error) {
      groupBox.setLoading(false);
      groupBox.setDisabled(true, "Could not load groups");
      setHint("group", "Could not load indicator groups.");
      showSelectionError(error.message, () => onSectorsChange(selectedSectors));
      toast("error", "Could not load indicator groups", error.message);
    }
  }

  /** Fires with the full set of currently-picked groups every time one is
   * added or removed (multi-select combobox). Fetches (and caches) each
   * group's questions and shows the union of all picked groups' questions,
   * in the order the groups were picked. */
  async function onGroupsChange(selectedGroups) {
    state.groups = selectedGroups;
    state.filter.search = "";
    dom.search.value = "";
    dom.searchClear.hidden = true;
    renderSteps();
    renderSummary();

    if (!selectedGroups.length) {
      state.questions = [];
      renderQuestions();
      return;
    }

    dom.toolbar.hidden = true;
    dom.questionsShown.hidden = true;
    dom.questionsSub.textContent = "Loading questions…";
    showSkeletons();

    try {
      const perGroup = await Promise.all(
        selectedGroups.map((g) => cached(state.cache.questions, g.id, () => api.questions(g.id)))
      );
      // Question ids are unique across the whole workbook, so a group can
      // never contribute a duplicate - a plain concat is already the union.
      state.questions = perGroup.flat();
      renderQuestions();
      showSelectionError(null);
    } catch (error) {
      state.questions = [];
      dom.questionsSub.textContent = "Could not load questions.";
      clear(dom.list);
      dom.list.append(
        stateBlock({
          isError: true,
          iconId: "i-alert",
          title: "Could not load questions",
          text: error.message,
          action: el("button", {
            type: "button",
            class: "btn btn-secondary btn-sm",
            text: "Try again",
            onClick: () => onGroupsChange(selectedGroups),
          }),
        })
      );
      toast("error", "Could not load questions", error.message);
    }
  }

  /** Small memo helper so re-picking a previous selection doesn't refetch. */
  async function cached(store, key, loader) {
    if (store.has(key)) return store.get(key);
    const value = await loader();
    store.set(key, value);
    return value;
  }

  /* ========================== 12. GENERATE XLSX ========================== */

  function triggerDownload(url, filename) {
    const link = el("a", { href: url, download: filename });
    document.body.append(link);
    link.click();
    link.remove();
  }

  /** Excel is the one format that splits "both" into two separate,
   * single-language workbooks (see the backend's /generate endpoint) -
   * the button label says so up front, before the click. */
  function generateButtonLabel(format) {
    if (state.format === "xlsx" && state.language === "both") {
      return "Generate Excel questionnaires (EN + AR)";
    }
    return format.buttonLabel;
  }

  function paintGenerateButton() {
    const format = EXPORT_FORMATS[state.format];
    clear(dom.btnGenerate);
    if (state.isGenerating) {
      dom.btnGenerate.append(el("span", { class: "spinner" }), el("span", { text: format.progressLabel }));
    } else {
      const iconId = format.kind === "kobo" ? "i-external" : "i-sheet";
      dom.btnGenerate.append(icon(iconId), el("span", { id: "btnGenerateLabel", text: generateButtonLabel(format) }));
    }
  }

  /** PDF export uses a Latin-1-only renderer that can't draw Arabic text,
   * so that format is switched off whenever Arabic is part of the chosen
   * display language - falling back to Excel if it was the active pick. */
  function syncPdfAvailability() {
    const pdfButton = dom.formatFilter.querySelector('button[data-format="pdf"]');
    if (!pdfButton) return;
    const disable = state.language !== "en";
    pdfButton.disabled = disable;
    pdfButton.title = disable ? "PDF export currently supports English only" : "";
    if (disable && state.format === "pdf") {
      state.format = "xlsx";
      $$("button", dom.formatFilter).forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.format === state.format)));
      paintGenerateButton();
      toast("info", "Switched to Excel", "PDF export doesn't support Arabic text yet.");
    }
  }

  /** After a successful generate/submit, starts the next questionnaire
   * fresh - resets sector, indicator groups and ticked questions back to
   * step 1, without touching the toast that was just shown. */
  function resetAfterGenerate() {
    state.selected.clear();
    state.order = [];
    pruneLogic();
    state.sectors = [];
    state.groups = [];
    state.questions = [];
    sectorBox.reset();
    groupBox.setDisabled(true, "Select a sector first");
    setHint("sector", `${plural(state.cache.sectors.length, "sector")} available.`);
    setHint("group", "Available after a sector is selected.");
    renderQuestions();
    renderPreview();
    renderSummary();
    renderSteps();
  }

  async function generate() {
    if (state.isGenerating || !state.order.length) return;
    const format = EXPORT_FORMATS[state.format];

    state.isGenerating = true;
    dom.btnGenerate.disabled = true;
    paintGenerateButton();

    try {
      const res = await api.generate(state.order.slice(), format.endpoint, state.language, logicPayload());

      if (format.kind === "kobo") {
        const data = await res.json();
        toast(
          "success",
          format.successVerb,
          `${plural(state.order.length, "question")} submitted as a new KoboToolbox project.`,
          { label: "Open in KoboToolbox", iconId: "i-external", href: data.url }
        );
        resetAfterGenerate();
      } else {
        const blob = await res.blob();
        const disposition = res.headers.get("Content-Disposition") || "";
        const match = disposition.match(/filename="?([^";]+)"?/i);
        const filename = match ? match[1] : format.fallbackName;

        const url = URL.createObjectURL(blob);
        triggerDownload(url, filename);
        // outlives the toast (which pauses while hovered) by a wide margin,
        // so "Download again" still has something to hand back.
        window.setTimeout(() => URL.revokeObjectURL(url), 60000);

        const isBilingualZip = state.format === "xlsx" && state.language === "both";
        toast(
          "success",
          format.successVerb,
          isBilingualZip
            ? `${filename} has been downloaded - it contains a separate English workbook and Arabic workbook.`
            : `${filename} has been downloaded.`,
          { label: "Download again", iconId: "i-download", onClick: () => triggerDownload(url, filename) }
        );
      }
    } catch (error) {
      toast("error", `Could not generate the ${format.buttonLabel.toLowerCase()}`, error.message,
        error.status === 409 ? { label: "Link Kobo account", iconId: "i-external", href: "kobo-account.html" } : null);
    } finally {
      state.isGenerating = false;
      paintGenerateButton();
      renderSummary();
    }
  }

  /* ============================ 13. EVENTS ============================ */

  dom.search.addEventListener(
    "input",
    debounce((event) => {
      state.filter.search = event.target.value;
      dom.searchClear.hidden = !event.target.value;
      renderQuestions();
    }, 180)
  );

  dom.searchClear.addEventListener("click", () => {
    dom.search.value = "";
    state.filter.search = "";
    dom.searchClear.hidden = true;
    renderQuestions();
    dom.search.focus();
  });

  dom.typeFilter.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-type]");
    if (!button) return;
    state.filter.type = button.dataset.type;
    $$("button", dom.typeFilter).forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.type === state.filter.type))
    );
    renderQuestions();
  });

  dom.formatFilter.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-format]");
    if (!button || state.isGenerating || button.disabled) return;
    state.format = button.dataset.format;
    $$("button", dom.formatFilter).forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.format === state.format))
    );
    paintGenerateButton();
  });

  dom.languageFilter.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-lang]");
    if (!button) return;
    state.language = button.dataset.lang;
    try {
      window.localStorage.setItem("qb-language", state.language);
    } catch (_) {
      /* private browsing / storage disabled - the toggle still works for this session */
    }
    $$("button", dom.languageFilter).forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.lang === state.language))
    );
    sectorBox.relabel(sectorNameById);
    groupBox.relabel(groupNameById);
    syncPdfAvailability();
    paintGenerateButton();
    renderQuestions();
    renderPreview();
    renderSummary();
    renderSteps();
  });

  dom.btnSelectAll.addEventListener("click", selectAllVisible);
  dom.btnClearVisible.addEventListener("click", clearVisible);
  dom.btnClearAll.addEventListener("click", clearAll);
  dom.btnGenerate.addEventListener("click", generate);

  // Both bulk-action bars (sidebar + modal) delegate their switch clicks here.
  $$("[data-bulk-other-specify] .logic-switch").forEach((sw) =>
    sw.addEventListener("click", toggleOtherSpecifyForAll)
  );

  function openLogicModal() {
    dom.logicModalOverlay.hidden = false;
    dom.btnOpenLogicModal.classList.add("is-open");
    buildPreviewList(dom.previewListModal);
    renderBulkOtherSpecify();
  }

  function closeLogicModal() {
    dom.logicModalOverlay.hidden = true;
    dom.btnOpenLogicModal.classList.remove("is-open");
  }

  dom.btnOpenLogicModal.addEventListener("click", openLogicModal);
  dom.btnCloseLogicModal.addEventListener("click", closeLogicModal);
  dom.logicModalOverlay.addEventListener("click", (event) => {
    if (event.target === dom.logicModalOverlay) closeLogicModal();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !dom.logicModalOverlay.hidden) closeLogicModal();
  });

  dom.btnReload.addEventListener("click", async () => {
    dom.btnReload.disabled = true;
    try {
      await api.reload();
      state.cache.groups.clear();
      state.cache.questions.clear();
      state.sectors = [];
      state.groups = [];
      state.questions = [];
      sectorBox.reset();
      groupBox.setDisabled(true, "Select a sector first");
      setHint("sector", "Choose one or more sectors to begin.");
      setHint("group", "Available after a sector is selected.");
      await loadSectors();
      renderQuestions();
      renderSteps();
      renderSummary();
      toast("success", "Data refreshed", "The source workbook was re-read from disk.");
    } catch (error) {
      toast("error", "Could not refresh data", error.message);
    } finally {
      dom.btnReload.disabled = false;
    }
  });

  /* ============================== 14. INIT ============================== */

  async function loadSectors() {
    sectorBox.setLoading(true);
    try {
      const sectors = await api.sectors();
      state.cache.sectors = sectors;
      sectorBox.setOptions(
        sectors.map((s) => ({
          id: s.id,
          name: pickText(s.name, s.name_ar, state.language),
          meta: plural(s.question_count, "question"),
        }))
      );
      setHint("sector", `${plural(sectors.length, "sector")} available.`);
      showSelectionError(null);
    } catch (error) {
      sectorBox.setLoading(false);
      sectorBox.setDisabled(true, "Could not load sectors");
      setHint("sector", "Could not load sectors.");
      showSelectionError(error.message, loadSectors);
      throw error;
    }
  }

  function init() {
    $$("button", dom.languageFilter).forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.lang === state.language))
    );
    syncPdfAvailability();
    paintGenerateButton();
    renderQuestions();
    renderPreview();
    renderSummary();
    renderSteps();
    loadSectors().catch(() => {
      toast("error", "Could not load sectors", "Check that the FastAPI backend is running.");
    });
  }

  init();
})();
