/* ==========================================================================
   Group Assessment & Scoring System — app logic
   Flow: Sector -> Indicator Group -> Questions -> Suggested Answers -> Summary

   Nothing here is hard-coded: sectors, indicator groups, questions and
   answer choices are all fetched from the FastAPI backend, which parses
   them live from the reference Excel workbook (backend/app/indicator_bank_loader.py).

   Every choice-selection input (single/multi choice question answers, and
   the Governorate/District pickers) is a searchable autocomplete: click or
   focus the field to see all choices, type to filter, click a choice to
   select it, click outside or press Escape to close. See createAutocomplete().
   ========================================================================== */

(function () {
  "use strict";

  // Same-origin by default: the backend serves this page itself (see
  // backend/app/main.py), so relative /api/... calls just work. If you serve
  // this file separately, point this at the backend, e.g. "http://127.0.0.1:8000".
  const API_BASE = "";

  // The workbook's "Residence" question only says its answer should be a
  // "Governorate / District / Location" address - that's a hierarchy, not
  // mutually-exclusive choices, so it gets a dedicated cascading selector
  // instead of the generic choice-list, populated with Lebanon's real
  // administrative divisions (Mohafazat -> Caza). Location (town/
  // neighborhood) is free text: there are thousands of them.
  const LEBANON_GOVERNORATES = {
    "Beirut": ["Beirut"],
    "Mount Lebanon": ["Baabda", "Aley", "Chouf", "Keserwan", "Jbeil (Byblos)", "Matn"],
    "North Lebanon": ["Tripoli", "Zgharta", "Koura", "Batroun", "Bsharri", "Miniyeh-Danniyeh"],
    "Akkar": ["Akkar"],
    "Beqaa": ["Zahle", "West Beqaa", "Rachaya"],
    "Baalbek-Hermel": ["Baalbek", "Hermel"],
    "South Lebanon": ["Sidon (Saida)", "Tyre (Sour)", "Jezzine"],
    "Nabatieh": ["Nabatieh", "Bint Jbeil", "Marjeyoun", "Hasbaya"],
  };

  // Every assessment opens with the same demographic block (Nationality,
  // Age, Sex, Residence, ...). It lives in the workbook under the
  // "Metadata" sector, "Demographic groups" indicator group - fetched
  // through the normal indicator-group endpoint (no dedicated backend
  // route needed) and cached after the first load.
  const BASIC_INFO_SECTOR_ID = "metadata";
  const BASIC_INFO_GROUP_ID = "metadata__demographic-groups";
  let basicInfoCache = null;

  /* ---------------- STATE ---------------- */

  const state = {
    sector: null,
    indicatorGroup: null,
    questions: [],
    currentIndex: 0,
    answers: {}, // question_id -> string | string[] | { governorate, district, location }
    otherText: {}, // question_id -> the typed write-in text for an "Other" choice
  };

  /* ---------------- DOM REFS ---------------- */

  const $ = (id) => document.getElementById(id);

  const errorBanner = $("errorBanner");
  const errorBannerText = $("errorBannerText");

  const sectorGrid = $("sectorGrid");

  const activeSectorName = $("activeSectorName");
  const groupGrid = $("groupGrid");
  const btnBackToSectors = $("btnBackToSectors");

  const activeGroupName = $("activeGroupName");
  const progressFill = $("progressFill");
  const progressText = $("progressText");
  const questionCategory = $("questionCategory");
  const questionText = $("questionText");
  const answerArea = $("answerArea");
  const questionDots = $("questionDots");
  const btnPrev = $("btnPrev");
  const btnNext = $("btnNext");
  const btnBackToGroups = $("btnBackToGroups");

  const summaryPath = $("summaryPath");
  const summaryList = $("summaryList");
  const notesPanel = $("notesPanel");
  const assessorNotes = $("assessorNotes");
  const printNotesText = $("printNotesText");
  const btnPrint = $("btnPrint");
  const btnRestart = $("btnRestart");

  const stepper = $("stepper");

  /* ---------------- HELPERS ---------------- */

  function getInitials(name) {
    return (name || "")
      .split(/\s+/)
      .filter(Boolean)
      .slice(0, 2)
      .map((w) => w[0])
      .join("")
      .toUpperCase();
  }

  function pluralize(n, word) {
    return `${n} ${word}${n === 1 ? "" : "s"}`;
  }

  function setStep(stepNumber) {
    stepper.querySelectorAll(".step").forEach((el) => {
      const n = Number(el.dataset.step);
      el.classList.toggle("active", n === stepNumber);
      el.classList.toggle("done", n < stepNumber);
    });
  }

  function showScreen(id) {
    document.querySelectorAll(".screen").forEach((s) => s.classList.remove("active"));
    $(id).classList.add("active");
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // Every forward navigation (selecting a sector/group, reaching the
  // summary, restarting) pushes a browser history entry, so the browser's
  // own Back/Forward buttons step through the app's screens instead of
  // leaving the page entirely. The in-app "Back to..." links just call
  // history.back() so both paths stay in sync.
  function pushHistoryState(screen) {
    history.pushState({ screen }, "");
  }

  function applyScreenState(screen) {
    if (screen === "groups" && state.sector) {
      setStep(2);
      showScreen("screen-groups");
    } else if (screen === "questions" && state.indicatorGroup && state.questions.length) {
      setStep(3);
      showScreen("screen-questions");
      renderQuestion();
    } else if (screen === "summary" && state.questions.length) {
      setStep(4);
      showScreen("screen-summary");
      renderSummary();
    } else {
      setStep(1);
      showScreen("screen-sectors");
    }
  }

  window.addEventListener("popstate", (event) => {
    applyScreenState(event.state && event.state.screen);
  });

  function showError(message) {
    if (!message) {
      errorBanner.hidden = true;
      errorBannerText.textContent = "";
      return;
    }
    errorBannerText.textContent = message;
    errorBanner.hidden = false;
  }

  function loadingState(container, label) {
    container.innerHTML = "";
    const wrap = document.createElement("div");
    wrap.className = "loading-state";
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    spinner.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.textContent = label;
    wrap.appendChild(spinner);
    wrap.appendChild(text);
    container.appendChild(wrap);
  }

  function emptyState(message) {
    const p = document.createElement("p");
    p.className = "empty-state";
    p.textContent = message;
    return p;
  }

  async function apiGet(path) {
    let res;
    try {
      res = await fetch(`${API_BASE}${path}`);
    } catch (networkErr) {
      throw new Error("Could not reach the backend API. Make sure the FastAPI server is running.");
    }
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        if (body && body.detail) detail = body.detail;
      } catch (_) {
        /* response wasn't JSON, keep statusText */
      }
      throw new Error(detail);
    }
    return res.json();
  }

  async function loadBasicInfoQuestions() {
    if (basicInfoCache) return basicInfoCache;
    try {
      basicInfoCache = await apiGet(`/api/indicator-groups/${BASIC_INFO_GROUP_ID}/questions`);
    } catch (_) {
      basicInfoCache = [];
    }
    return basicInfoCache;
  }

  function createOptionCard({ title, subtitle, metaText, onClick }) {
    const card = document.createElement("div");
    card.className = "option-card";
    card.setAttribute("role", "button");
    card.setAttribute("tabindex", "0");

    const top = document.createElement("div");
    top.className = "option-card-top";

    const avatar = document.createElement("div");
    avatar.className = "option-avatar";
    avatar.textContent = getInitials(title);

    const textWrap = document.createElement("div");
    const name = document.createElement("div");
    name.className = "option-name";
    name.textContent = title;
    const sub = document.createElement("div");
    sub.className = "option-sub";
    sub.textContent = subtitle;
    textWrap.appendChild(name);
    textWrap.appendChild(sub);

    top.appendChild(avatar);
    top.appendChild(textWrap);

    const meta = document.createElement("div");
    meta.className = "option-meta";
    meta.innerHTML =
      '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/></svg>';
    const metaSpan = document.createElement("span");
    metaSpan.textContent = metaText;
    meta.appendChild(metaSpan);

    card.appendChild(top);
    card.appendChild(meta);

    card.addEventListener("click", onClick);
    card.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        onClick();
      }
    });
    return card;
  }

  function isResidenceQuestion(q) {
    return (q.indicator || "").trim().toLowerCase() === "residence";
  }

  // Matches "Other", "Other (specify)", "Others" etc., but not e.g. "Otherwise".
  function isOtherLabel(label) {
    return /^other\b/i.test((label || "").trim());
  }

  function hasOtherText(q) {
    return (state.otherText[q.id] || "").trim().length > 0;
  }

  function isAnswered(q) {
    const v = state.answers[q.id];
    if (isResidenceQuestion(q)) {
      return !!(v && v.governorate && v.district && v.location && v.location.trim());
    }
    if (q.answer_type === "multi_choice") {
      if (!Array.isArray(v) || v.length === 0) return false;
      if (v.some(isOtherLabel) && !hasOtherText(q)) return false;
      return true;
    }
    if (v === undefined || v === null) return false;
    if (typeof v === "string") {
      if (v.trim().length === 0) return false;
      if (isOtherLabel(v) && !hasOtherText(q)) return false;
      return true;
    }
    return true;
  }

  /* ==================================================================
     SEARCHABLE AUTOCOMPLETE — used for every choice-selection input:
     single/multi choice question answers, and the Governorate/District
     residence pickers.

     - Click/focus the text input: shows every available choice.
     - Typing filters the list live (case-insensitive substring match).
     - Clicking a choice selects it.
     - Single-select: the chosen choice is put inside the input and the
       dropdown closes.
     - Multi-select: chosen choices appear as removable chips above the
       input, so the dropdown stays open for picking more; it closes when
       you click outside, press Escape or Tab away.
     - No match for the typed text -> "No results found".
     ================================================================== */

  function createAutocomplete({ mount, choices, multi, placeholder, selected, onChange }) {
    let currentChoices = choices.slice();
    let currentSelected = multi ? (selected ? selected.slice() : []) : selected || null;
    let filtered = [];
    let activeIndex = -1;
    let open = false;

    const field = document.createElement("div");
    field.className = "ac-field" + (multi ? " ac-multi" : "");

    const chips = multi ? document.createElement("div") : null;
    if (chips) {
      chips.className = "ac-chips";
      field.appendChild(chips);
    }

    const inputWrap = document.createElement("div");
    inputWrap.className = "ac-input-wrap";

    const input = document.createElement("input");
    input.type = "text";
    input.className = "ac-input";
    input.autocomplete = "off";
    input.placeholder = placeholder || "Click to see choices…";
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-autocomplete", "list");

    const caret = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    caret.setAttribute("class", "ac-caret");
    caret.setAttribute("viewBox", "0 0 24 24");
    caret.setAttribute("aria-hidden", "true");
    caret.innerHTML =
      '<path d="m6 9 6 6 6-6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>';

    inputWrap.appendChild(input);
    inputWrap.appendChild(caret);
    field.appendChild(inputWrap);

    const panel = document.createElement("div");
    panel.className = "ac-panel";
    panel.setAttribute("role", "listbox");
    panel.hidden = true;
    field.appendChild(panel);

    mount.appendChild(field);

    function syncInputDisplay() {
      input.value = multi ? "" : currentSelected || "";
      input.placeholder = placeholder;
    }
    syncInputDisplay();

    function renderChips() {
      if (!chips) return;
      chips.innerHTML = "";
      currentSelected.forEach((label) => {
        const chip = document.createElement("span");
        chip.className = "ac-chip";
        const text = document.createElement("span");
        text.textContent = label;
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "ac-chip-remove";
        remove.setAttribute("aria-label", `Remove ${label}`);
        remove.textContent = "×";
        remove.addEventListener("click", (event) => {
          event.stopPropagation();
          toggleChoice(label);
        });
        chip.appendChild(text);
        chip.appendChild(remove);
        chips.appendChild(chip);
      });
    }
    if (multi) renderChips();

    function applyFilter() {
      const term = input.value.trim().toLowerCase();
      const pool = multi ? currentChoices.filter((c) => !currentSelected.includes(c)) : currentChoices;
      filtered = term ? pool.filter((c) => c.toLowerCase().includes(term)) : pool.slice();
      activeIndex = filtered.length ? 0 : -1;
      renderPanel();
    }

    function renderPanel() {
      panel.innerHTML = "";
      if (!filtered.length) {
        panel.appendChild(emptyState("No results found"));
        panel.lastChild.className = "ac-empty";
        input.removeAttribute("aria-activedescendant");
        return;
      }
      filtered.forEach((choice, index) => {
        const optionId = `${field.dataset.acId}-opt-${index}`;
        const opt = document.createElement("button");
        opt.type = "button";
        opt.id = optionId;
        opt.className = "ac-option" + (index === activeIndex ? " is-active" : "");
        opt.setAttribute("role", "option");
        const isSelected = multi ? currentSelected.includes(choice) : currentSelected === choice;
        opt.setAttribute("aria-selected", isSelected ? "true" : "false");
        opt.textContent = choice;
        opt.addEventListener("mousedown", (event) => {
          event.preventDefault(); // keep focus in the input, don't fire a blur first
          selectChoice(choice);
        });
        opt.addEventListener("mousemove", () => setActive(index, false));
        panel.appendChild(opt);
      });
      if (activeIndex >= 0) input.setAttribute("aria-activedescendant", `${field.dataset.acId}-opt-${activeIndex}`);
    }

    function setActive(index, scroll = true) {
      activeIndex = index;
      Array.from(panel.children).forEach((node, i) => {
        node.classList.toggle("is-active", i === index);
        if (i === index && scroll) node.scrollIntoView({ block: "nearest" });
      });
      if (filtered[index]) input.setAttribute("aria-activedescendant", `${field.dataset.acId}-opt-${index}`);
    }

    function openPanel() {
      if (open || input.disabled) return;
      open = true;
      panel.hidden = false;
      input.setAttribute("aria-expanded", "true");
      field.classList.add("is-open");
      if (!multi) input.value = "";
      applyFilter();
      document.addEventListener("mousedown", onOutside, true);
    }

    function closePanel() {
      if (!open) return;
      open = false;
      panel.hidden = true;
      input.setAttribute("aria-expanded", "false");
      field.classList.remove("is-open");
      document.removeEventListener("mousedown", onOutside, true);
      syncInputDisplay();
    }

    function onOutside(event) {
      if (!field.contains(event.target)) closePanel();
    }

    function selectChoice(choice) {
      if (multi) {
        toggleChoice(choice);
        input.value = "";
        applyFilter();
        input.focus();
      } else {
        currentSelected = choice;
        closePanel();
        onChange(currentSelected);
      }
    }

    function toggleChoice(choice) {
      const idx = currentSelected.indexOf(choice);
      if (idx >= 0) currentSelected.splice(idx, 1);
      else currentSelected.push(choice);
      renderChips();
      onChange(currentSelected.slice());
    }

    input.addEventListener("focus", openPanel);
    input.addEventListener("click", openPanel);
    input.addEventListener("input", () => {
      if (!open) openPanel();
      else applyFilter();
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (!open) return openPanel();
        if (filtered.length) setActive((activeIndex + 1) % filtered.length);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        if (filtered.length) setActive((activeIndex - 1 + filtered.length) % filtered.length);
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (open && filtered[activeIndex]) selectChoice(filtered[activeIndex]);
      } else if (event.key === "Escape") {
        event.preventDefault();
        closePanel();
      } else if (event.key === "Tab") {
        closePanel();
      } else if (event.key === "Backspace" && multi && !input.value && currentSelected.length) {
        toggleChoice(currentSelected[currentSelected.length - 1]);
      }
    });

    field.dataset.acId = `ac-${Math.random().toString(36).slice(2, 9)}`;

    return {
      setChoices(newChoices) {
        currentChoices = newChoices.slice();
        if (!multi && currentSelected && !currentChoices.includes(currentSelected)) {
          currentSelected = null;
          syncInputDisplay();
        }
        if (open) applyFilter();
      },
      reset() {
        currentSelected = multi ? [] : null;
        syncInputDisplay();
        if (multi) renderChips();
      },
      setDisabled(disabled) {
        input.disabled = disabled;
        if (disabled) closePanel();
      },
      setPlaceholder(text) {
        placeholder = text;
        if (!open) syncInputDisplay();
      },
    };
  }

  /* ---------------- SCREEN 1: SECTORS ---------------- */

  async function initSectors() {
    showError(null);
    loadingState(sectorGrid, "Loading sectors…");
    try {
      const sectors = await apiGet("/api/sectors");
      renderSectors(sectors);
    } catch (err) {
      sectorGrid.innerHTML = "";
      showError(`Couldn't load sectors. ${err.message}`);
    }
  }

  function renderSectors(sectors) {
    sectorGrid.innerHTML = "";
    if (sectors.length === 0) {
      sectorGrid.appendChild(emptyState("No sectors were found in the workbook."));
      return;
    }
    sectors.forEach((sector) => {
      sectorGrid.appendChild(
        createOptionCard({
          title: sector.name,
          subtitle: pluralize(sector.indicator_group_count, "indicator group"),
          metaText: pluralize(sector.question_count, "question"),
          onClick: () => selectSector(sector),
        })
      );
    });
  }

  function selectSector(sector) {
    state.sector = sector;
    state.indicatorGroup = null;
    activeSectorName.textContent = sector.name;
    setStep(2);
    showScreen("screen-groups");
    pushHistoryState("groups");
    loadIndicatorGroups();
  }

  btnBackToSectors.addEventListener("click", () => {
    history.back();
  });

  /* ---------------- SCREEN 2: INDICATOR GROUPS ---------------- */

  async function loadIndicatorGroups() {
    showError(null);
    loadingState(groupGrid, "Loading indicator groups…");
    try {
      const groups = await apiGet(`/api/sectors/${encodeURIComponent(state.sector.id)}/indicator-groups`);
      renderIndicatorGroups(groups);
    } catch (err) {
      groupGrid.innerHTML = "";
      showError(`Couldn't load indicator groups. ${err.message}`);
    }
  }

  function renderIndicatorGroups(groups) {
    groupGrid.innerHTML = "";
    if (groups.length === 0) {
      groupGrid.appendChild(emptyState("No indicator groups were found for this sector."));
      return;
    }
    groups.forEach((group) => {
      groupGrid.appendChild(
        createOptionCard({
          title: group.name,
          subtitle: state.sector ? state.sector.name : "",
          metaText: pluralize(group.question_count, "question"),
          onClick: () => selectIndicatorGroup(group),
        })
      );
    });
  }

  function selectIndicatorGroup(group) {
    state.indicatorGroup = group;
    activeGroupName.textContent = `${state.sector.name} — ${group.name}`;
    setStep(3);
    showScreen("screen-questions");
    pushHistoryState("questions");
    loadQuestions();
  }

  btnBackToGroups.addEventListener("click", () => {
    history.back();
  });

  /* ---------------- SCREEN 3: QUESTIONS ---------------- */

  async function loadQuestions() {
    showError(null);
    questionCategory.textContent = "";
    questionText.textContent = "Loading…";
    answerArea.innerHTML = "";
    questionDots.innerHTML = "";
    progressFill.style.width = "0%";
    progressText.textContent = "";
    btnNext.disabled = true;
    try {
      const [basicInfo, groupQuestions] = await Promise.all([
        loadBasicInfoQuestions(),
        apiGet(`/api/indicator-groups/${encodeURIComponent(state.indicatorGroup.id)}/questions`),
      ]);
      // Every assessment opens with the same basic-info block; if the
      // chosen indicator group IS that demographic block, don't ask it twice.
      const basicIds = new Set(basicInfo.map((q) => q.id));
      const questions = [...basicInfo, ...groupQuestions.filter((q) => !basicIds.has(q.id))];
      if (questions.length === 0) {
        questionText.textContent = "";
        showError("This indicator group has no questions.");
        return;
      }
      state.questions = questions;
      state.currentIndex = 0;
      state.answers = {};
      state.otherText = {};
      renderQuestion();
    } catch (err) {
      questionText.textContent = "";
      showError(`Couldn't load questions. ${err.message}`);
    }
  }

  function renderQuestion() {
    const q = state.questions[state.currentIndex];
    const total = state.questions.length;

    questionCategory.textContent = q.indicator || "";
    questionText.textContent = q.text;

    progressFill.style.width = `${(state.currentIndex / total) * 100}%`;
    progressText.textContent = `Question ${state.currentIndex + 1} of ${total}`;

    renderAnswerArea(q);

    questionDots.innerHTML = "";
    state.questions.forEach((qq, i) => {
      const dot = document.createElement("span");
      dot.className = "dot";
      if (isAnswered(qq)) dot.classList.add("answered");
      if (i === state.currentIndex) dot.classList.add("current");
      questionDots.appendChild(dot);
    });

    btnPrev.disabled = state.currentIndex === 0;
    btnNext.disabled = !isAnswered(q);
    btnNext.innerHTML =
      state.currentIndex === total - 1
        ? 'Submit <svg viewBox="0 0 24 24" class="icon icon-right" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
        : 'Next <svg viewBox="0 0 24 24" class="icon icon-right" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }

  function refreshOtherBox(q, list) {
    // Called after a multi-choice toggle, without rebuilding the whole
    // answer area (that would close the autocomplete mid-selection).
    const existingWrap = answerArea.querySelector(".other-input-wrap");
    const current = Array.isArray(state.answers[q.id]) ? state.answers[q.id] : [];
    const needsOther = current.some(isOtherLabel);

    if (needsOther && !existingWrap) {
      answerArea.appendChild(buildOtherInput(q));
      answerArea.querySelector(".other-input-wrap input").focus();
    } else if (!needsOther && existingWrap) {
      existingWrap.remove();
    }
    btnNext.disabled = !isAnswered(q);

    questionDots.querySelectorAll(".dot").forEach((dot, i) => {
      dot.classList.toggle("answered", isAnswered(state.questions[i]));
    });
  }

  function buildOtherInput(q) {
    const otherWrap = document.createElement("div");
    otherWrap.className = "other-input-wrap";
    const otherInput = document.createElement("input");
    otherInput.type = "text";
    otherInput.className = "free-input";
    otherInput.placeholder = "Please specify…";
    otherInput.value = state.otherText[q.id] || "";
    otherInput.addEventListener("input", () => {
      state.otherText[q.id] = otherInput.value;
      btnNext.disabled = !isAnswered(q);
    });
    otherWrap.appendChild(otherInput);
    return otherWrap;
  }

  function renderAnswerArea(q) {
    answerArea.innerHTML = "";
    const existing = state.answers[q.id];

    if (isResidenceQuestion(q)) {
      renderResidenceInput(q);
      return;
    }

    if (q.answer_type === "single_choice" || q.answer_type === "multi_choice") {
      const isMulti = q.answer_type === "multi_choice";

      if (q.suggested_answers.length === 0) {
        answerArea.appendChild(
          emptyState("No suggested answers were provided for this question in the workbook.")
        );
        return;
      }

      createAutocomplete({
        mount: answerArea,
        choices: q.suggested_answers,
        multi: isMulti,
        placeholder: isMulti ? "Click to see choices, pick one or more…" : "Click to see choices…",
        selected: isMulti ? (Array.isArray(existing) ? existing : []) : existing || null,
        onChange: (value) => {
          state.answers[q.id] = value;
          if (isMulti) {
            refreshOtherBox(q, value);
          } else {
            renderQuestion();
          }
        },
      });

      // Google Forms-style write-in box: appears once an "Other" option is selected.
      const selectedLabels = isMulti ? (Array.isArray(existing) ? existing : []) : existing != null ? [existing] : [];
      if (selectedLabels.some(isOtherLabel)) {
        answerArea.appendChild(buildOtherInput(q));
      }
    } else if (q.answer_type === "numeric") {
      const input = document.createElement("input");
      input.type = "number";
      input.className = "free-input";
      input.placeholder = q.hint || "Enter a number";
      input.value = existing != null ? existing : "";
      input.addEventListener("input", () => {
        state.answers[q.id] = input.value;
        btnNext.disabled = !isAnswered(q);
      });
      answerArea.appendChild(input);
      if (q.hint) answerArea.appendChild(inputHint(q.hint));
    } else {
      const textarea = document.createElement("textarea");
      textarea.className = "free-input";
      textarea.rows = 3;
      textarea.placeholder = q.hint || "Type your answer…";
      textarea.value = existing != null ? existing : "";
      textarea.addEventListener("input", () => {
        state.answers[q.id] = textarea.value;
        btnNext.disabled = !isAnswered(q);
      });
      answerArea.appendChild(textarea);
      if (q.hint) answerArea.appendChild(inputHint(q.hint));
    }
  }

  function renderResidenceInput(q) {
    const existing = state.answers[q.id] && typeof state.answers[q.id] === "object" ? state.answers[q.id] : {};

    const wrap = document.createElement("div");
    wrap.className = "residence-input";

    function fieldWrap(labelText) {
      const field = document.createElement("div");
      field.className = "select-field";
      const label = document.createElement("label");
      label.textContent = labelText;
      field.appendChild(label);
      wrap.appendChild(field);
      return field;
    }

    function updateAnswer() {
      const value = {
        governorate: govAc.getValue ? govAc.getValue() : govValue,
        district: distAc.getValue ? distAc.getValue() : distValue,
        location: locInput.value.trim(),
      };
      if (value.governorate || value.district || value.location) {
        state.answers[q.id] = value;
      } else {
        delete state.answers[q.id];
      }
      btnNext.disabled = !isAnswered(q);
      questionDots.querySelectorAll(".dot").forEach((dot, i) => {
        dot.classList.toggle("answered", isAnswered(state.questions[i]));
      });
    }

    let govValue = existing.governorate || null;
    let distValue = existing.district || null;

    const govField = fieldWrap("Governorate (Mohafazat)");
    const govAc = createAutocomplete({
      mount: govField,
      choices: Object.keys(LEBANON_GOVERNORATES),
      multi: false,
      placeholder: "Select a governorate…",
      selected: govValue,
      onChange: (value) => {
        govValue = value;
        distValue = null;
        distAc.setChoices(LEBANON_GOVERNORATES[value] || []);
        distAc.reset();
        distAc.setDisabled(false);
        distAc.setPlaceholder("Select a district…");
        updateAnswer();
      },
    });

    const distField = fieldWrap("District (Caza)");
    const distAc = createAutocomplete({
      mount: distField,
      choices: LEBANON_GOVERNORATES[govValue] || [],
      multi: false,
      placeholder: govValue ? "Select a district…" : "Select a governorate first…",
      selected: distValue,
      onChange: (value) => {
        distValue = value;
        updateAnswer();
      },
    });
    if (!govValue) distAc.setDisabled(true);

    const locField = fieldWrap("Location (Town / Neighborhood)");
    const locInput = document.createElement("input");
    locInput.type = "text";
    locInput.className = "free-input";
    locInput.placeholder = "e.g. Furn El Chebbak";
    locInput.value = existing.location || "";
    locInput.addEventListener("input", updateAnswer);
    locField.appendChild(locInput);

    // Expose getValue() for updateAnswer() above without needing extra state plumbing.
    govAc.getValue = () => govValue;
    distAc.getValue = () => distValue;

    answerArea.appendChild(wrap);
  }

  function inputHint(text) {
    const hint = document.createElement("p");
    hint.className = "input-hint";
    hint.textContent = text;
    return hint;
  }

  btnPrev.addEventListener("click", () => {
    if (state.currentIndex > 0) {
      state.currentIndex -= 1;
      renderQuestion();
    }
  });

  btnNext.addEventListener("click", () => {
    const q = state.questions[state.currentIndex];
    if (!isAnswered(q)) return;
    if (state.currentIndex < state.questions.length - 1) {
      state.currentIndex += 1;
      renderQuestion();
    } else {
      finishQuestions();
    }
  });

  /* ---------------- SCREEN 4: SUMMARY ---------------- */

  function finishQuestions() {
    progressFill.style.width = "100%";
    renderSummary();
    setStep(4);
    showScreen("screen-summary");
    pushHistoryState("summary");
  }

  function formatChoiceLabel(q, label) {
    if (isOtherLabel(label) && hasOtherText(q)) {
      return `${label}: ${state.otherText[q.id].trim()}`;
    }
    return label;
  }

  function formatAnswerValue(q, value) {
    if (Array.isArray(value) && value.length) {
      return value.map((label) => formatChoiceLabel(q, label)).join(", ");
    }
    if (value && typeof value === "object") {
      const parts = [value.governorate, value.district, value.location].filter(Boolean);
      return parts.length ? parts.join(" — ") : "—";
    }
    if (typeof value === "string" && value.trim()) {
      return formatChoiceLabel(q, value);
    }
    return "—";
  }

  function renderSummary() {
    summaryPath.textContent = `${state.sector.name} — ${state.indicatorGroup.name}`;
    summaryList.innerHTML = "";

    state.questions.forEach((q) => {
      const item = document.createElement("div");
      item.className = "summary-item";

      const tag = document.createElement("span");
      tag.className = "summary-tag";
      tag.textContent = q.indicator || "";

      const question = document.createElement("p");
      question.className = "summary-q";
      question.textContent = q.text;

      const answer = document.createElement("p");
      answer.className = "summary-a";
      answer.textContent = formatAnswerValue(q, state.answers[q.id]);

      item.appendChild(tag);
      item.appendChild(question);
      item.appendChild(answer);
      summaryList.appendChild(item);
    });

    syncNotesPrintState();
  }

  // Print should show the notes as plain typed text (not a scrollable
  // textarea box, which would clip long notes), and skip the section
  // entirely when there's nothing written.
  function syncNotesPrintState() {
    const text = assessorNotes.value.trim();
    printNotesText.textContent = text;
    notesPanel.classList.toggle("no-notes", !text);
  }

  assessorNotes.addEventListener("input", syncNotesPrintState);

  btnPrint.addEventListener("click", () => window.print());

  btnRestart.addEventListener("click", () => {
    state.sector = null;
    state.indicatorGroup = null;
    state.questions = [];
    state.currentIndex = 0;
    state.answers = {};
    state.otherText = {};
    assessorNotes.value = "";
    syncNotesPrintState();
    setStep(1);
    showScreen("screen-sectors");
    pushHistoryState("sectors");
  });

  /* ---------------- INIT ---------------- */

  $("year").textContent = new Date().getFullYear();
  history.replaceState({ screen: "sectors" }, "");
  initSectors();
})();
