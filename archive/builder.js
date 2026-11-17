/* ==========================================================================
   Questionnaire Builder — app logic
   Flow: Sector -> Indicator Group -> Indicator -> Select Questions -> Generate

   Reuses the same backend indicator bank as the assessment flow
   (backend/app/indicator_bank_loader.py) via new read-only endpoints, plus
   POST /api/questionnaire/generate to build the downloadable .xlsx.
   Nothing here is hard-coded - sectors, groups, indicators, questions and
   answer choices are all fetched from the workbook-backed API.
   ========================================================================== */

(function () {
  "use strict";

  const API_BASE = "";

  const state = {
    sector: null,
    indicatorGroup: null,
    indicator: null,
    questions: [],
    selectedIds: new Set(),
  };

  const $ = (id) => document.getElementById(id);

  const errorBanner = $("errorBanner");
  const errorBannerText = $("errorBannerText");
  const successBanner = $("successBanner");
  const successBannerText = $("successBannerText");

  const sectorGrid = $("sectorGrid");

  const activeSectorName = $("activeSectorName");
  const groupGrid = $("groupGrid");
  const btnBackToSectors = $("btnBackToSectors");

  const activeGroupName = $("activeGroupName");
  const indicatorGrid = $("indicatorGrid");
  const btnBackToGroups = $("btnBackToGroups");

  const activeIndicatorName = $("activeIndicatorName");
  const questionPickerList = $("questionPickerList");
  const btnBackToIndicators = $("btnBackToIndicators");
  const btnSelectAll = $("btnSelectAll");
  const btnSelectNone = $("btnSelectNone");
  const selectionCount = $("selectionCount");
  const btnGenerate = $("btnGenerate");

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

  // Same History API pattern as the main assessment page, so the browser's
  // Back button steps through this builder's screens instead of leaving it.
  function pushHistoryState(screen) {
    history.pushState({ screen }, "");
  }

  function applyScreenState(screen) {
    if (screen === "groups" && state.sector) {
      setStep(2);
      showScreen("screen-groups");
    } else if (screen === "indicators" && state.indicatorGroup) {
      setStep(3);
      showScreen("screen-indicators");
    } else if (screen === "questions" && state.indicator) {
      setStep(4);
      showScreen("screen-questions");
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
    successBanner.hidden = true;
  }

  let successTimer = null;
  function showSuccess(message) {
    successBannerText.textContent = message;
    successBanner.hidden = false;
    errorBanner.hidden = true;
    window.clearTimeout(successTimer);
    successTimer = window.setTimeout(() => {
      successBanner.hidden = true;
    }, 6000);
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
    state.indicator = null;
    activeSectorName.textContent = sector.name;
    setStep(2);
    showScreen("screen-groups");
    pushHistoryState("groups");
    loadIndicatorGroups();
  }

  btnBackToSectors.addEventListener("click", () => history.back());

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
    state.indicator = null;
    activeGroupName.textContent = `${state.sector.name} — ${group.name}`;
    setStep(3);
    showScreen("screen-indicators");
    pushHistoryState("indicators");
    loadIndicators();
  }

  btnBackToGroups.addEventListener("click", () => history.back());

  /* ---------------- SCREEN 3: INDICATORS ---------------- */

  async function loadIndicators() {
    showError(null);
    loadingState(indicatorGrid, "Loading indicators…");
    try {
      const indicators = await apiGet(
        `/api/indicator-groups/${encodeURIComponent(state.indicatorGroup.id)}/indicators`
      );
      renderIndicators(indicators);
    } catch (err) {
      indicatorGrid.innerHTML = "";
      showError(`Couldn't load indicators. ${err.message}`);
    }
  }

  function renderIndicators(indicators) {
    indicatorGrid.innerHTML = "";
    if (indicators.length === 0) {
      indicatorGrid.appendChild(emptyState("No indicators were found for this group."));
      return;
    }
    indicators.forEach((indicator) => {
      indicatorGrid.appendChild(
        createOptionCard({
          title: indicator.name,
          subtitle: state.indicatorGroup ? state.indicatorGroup.name : "",
          metaText: pluralize(indicator.question_count, "question"),
          onClick: () => selectIndicator(indicator),
        })
      );
    });
  }

  function selectIndicator(indicator) {
    state.indicator = indicator;
    activeIndicatorName.textContent = `${state.sector.name} — ${state.indicatorGroup.name} — ${indicator.name}`;
    setStep(4);
    showScreen("screen-questions");
    pushHistoryState("questions");
    loadQuestionsForIndicator();
  }

  btnBackToIndicators.addEventListener("click", () => history.back());

  /* ---------------- SCREEN 4: SELECT QUESTIONS ---------------- */

  async function loadQuestionsForIndicator() {
    showError(null);
    state.selectedIds = new Set();
    loadingState(questionPickerList, "Loading questions…");
    updateSelectionUI();
    try {
      const questions = await apiGet(`/api/indicators/${encodeURIComponent(state.indicator.id)}/questions`);
      state.questions = questions;
      renderQuestionPicker();
    } catch (err) {
      questionPickerList.innerHTML = "";
      showError(`Couldn't load questions. ${err.message}`);
    }
  }

  function choicesPreview(q) {
    if (q.answer_type === "single_choice" || q.answer_type === "multi_choice") {
      return q.suggested_answers.length ? q.suggested_answers.join(" / ") : "No suggested answers in the workbook";
    }
    if (q.answer_type === "numeric") return q.hint ? `Numeric — ${q.hint}` : "Numeric answer";
    return q.hint ? `Free text — ${q.hint}` : "Free text answer";
  }

  function renderQuestionPicker() {
    questionPickerList.innerHTML = "";
    if (state.questions.length === 0) {
      questionPickerList.appendChild(emptyState("No questions were found for this indicator."));
      return;
    }
    state.questions.forEach((q) => {
      const item = document.createElement("label");
      item.className = "question-picker-item";

      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.className = "picker-checkbox";
      checkbox.checked = state.selectedIds.has(q.id);

      const mark = document.createElement("span");
      mark.className = "mark";

      const textWrap = document.createElement("div");
      textWrap.className = "picker-text";
      const qText = document.createElement("p");
      qText.className = "picker-question";
      qText.textContent = q.text;
      const choices = document.createElement("p");
      choices.className = "picker-choices";
      choices.textContent = choicesPreview(q);
      textWrap.appendChild(qText);
      textWrap.appendChild(choices);

      item.classList.toggle("selected", checkbox.checked);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.selectedIds.add(q.id);
        else state.selectedIds.delete(q.id);
        item.classList.toggle("selected", checkbox.checked);
        updateSelectionUI();
      });

      item.appendChild(checkbox);
      item.appendChild(mark);
      item.appendChild(textWrap);
      questionPickerList.appendChild(item);
    });
    updateSelectionUI();
  }

  function updateSelectionUI() {
    const n = state.selectedIds.size;
    selectionCount.textContent = `${pluralize(n, "question")} selected`;
    btnGenerate.disabled = n === 0;
  }

  btnSelectAll.addEventListener("click", () => {
    state.questions.forEach((q) => state.selectedIds.add(q.id));
    renderQuestionPicker();
  });

  btnSelectNone.addEventListener("click", () => {
    state.selectedIds.clear();
    renderQuestionPicker();
  });

  /* ---------------- GENERATE ---------------- */

  btnGenerate.addEventListener("click", async () => {
    if (state.selectedIds.size === 0) return;
    showError(null);
    const originalLabel = btnGenerate.innerHTML;
    btnGenerate.disabled = true;
    btnGenerate.textContent = "Generating…";

    try {
      const res = await fetch(`${API_BASE}/api/questionnaire/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_ids: Array.from(state.selectedIds) }),
      });
      if (!res.ok) {
        let detail = res.statusText;
        try {
          const body = await res.json();
          if (body && body.detail) detail = body.detail;
        } catch (_) {
          /* not JSON */
        }
        throw new Error(detail);
      }

      const blob = await res.blob();
      const disposition = res.headers.get("Content-Disposition") || "";
      const match = disposition.match(/filename="?([^"]+)"?/);
      const filename = match ? match[1] : "questionnaire.xlsx";

      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);

      showSuccess(`Questionnaire downloaded as ${filename}.`);
    } catch (err) {
      showError(`Couldn't generate the questionnaire. ${err.message}`);
    } finally {
      btnGenerate.innerHTML = originalLabel;
      btnGenerate.disabled = state.selectedIds.size === 0;
    }
  });

  /* ---------------- INIT ---------------- */

  $("year").textContent = new Date().getFullYear();
  history.replaceState({ screen: "sectors" }, "");
  initSectors();
})();
