/* ==========================================================================
   Question Bank page — add new questions, either from an Excel file or one
   at a time.

   UI-only for now: nothing here is sent to the server yet. Manually-added
   questions are kept in a "pending" list (persisted to localStorage, for
   each user apart, so a refresh doesn't lose them) and an uploaded Excel file is just staged for
   review - both "Submit to database" actions are stubs that explain the
   backend isn't wired up yet, rather than pretending to save anything.
   Uses js/common.js for $, $$, el, icon, clear, plural, toast.
   ========================================================================== */

(function () {
  "use strict";

  const PENDING_STORAGE_KEY = "qb-pending-questions"; // + ":<username>"
  let storageKey = null; // known once session.js says who is signed in

  const TYPE_LABELS = {
    text: "Text",
    numeric: "Number",
    date: "Date",
    single_choice: "Select one",
    multi_choice: "Select multiple",
    note: "Note",
  };

  const CHOICE_TYPES = new Set(["single_choice", "multi_choice"]);

  function loadPending() {
    try {
      // A list from before it was kept per user goes to the first who opens it.
      const old = window.localStorage.getItem(PENDING_STORAGE_KEY);
      if (old && !window.localStorage.getItem(storageKey)) window.localStorage.setItem(storageKey, old);
      if (old) window.localStorage.removeItem(PENDING_STORAGE_KEY);
      const raw = window.localStorage.getItem(storageKey);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (_) {
      return [];
    }
  }

  function savePending() {
    if (!storageKey) return;
    try {
      window.localStorage.setItem(storageKey, JSON.stringify(state.pending));
    } catch (_) {
      /* private browsing / storage disabled - the list still works for this session */
    }
  }

  const state = {
    tab: "excel",
    excelFile: null,
    pending: [],
  };

  const dom = {
    tabs: $("#sourceTabs"),
    tabExcel: $("#tabExcel"),
    tabManual: $("#tabManual"),
    excelPanel: $("#excelPanel"),
    manualPanel: $("#manualPanel"),

    excelAlert: $("#excelAlert"),
    dropzone: $("#excelDropzone"),
    excelFileInput: $("#excelFileInput"),
    excelFile: $("#excelFile"),
    excelFileName: $("#excelFileName"),
    excelFileMeta: $("#excelFileMeta"),
    btnRemoveExcelFile: $("#btnRemoveExcelFile"),
    btnUploadExcel: $("#btnUploadExcel"),

    manualAlert: $("#manualAlert"),
    form: $("#questionForm"),
    sectionEn: $("#sectionEn"),
    sectionAr: $("#sectionAr"),
    questionEn: $("#questionEn"),
    questionAr: $("#questionAr"),
    answerType: $("#answerType"),
    optionsField: $("#optionsField"),
    optionRows: $("#optionRows"),
    btnAddOption: $("#btnAddOption"),
    questionNotes: $("#questionNotes"),

    pendingCount: $("#pendingCount"),
    pendingList: $("#pendingList"),
    pendingFoot: $("#pendingFoot"),
    btnClearPending: $("#btnClearPending"),
    btnSubmitPending: $("#btnSubmitPending"),
  };

  /* ============================== ALERTS ============================== */

  function showAlert(container, message) {
    clear(container);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    container.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }

  /* ================================ TABS ================================ */

  function selectTab(tab) {
    state.tab = tab;
    dom.tabExcel.setAttribute("aria-selected", String(tab === "excel"));
    dom.tabManual.setAttribute("aria-selected", String(tab === "manual"));
    dom.tabExcel.classList.toggle("is-active", tab === "excel");
    dom.tabManual.classList.toggle("is-active", tab === "manual");
    dom.excelPanel.hidden = tab !== "excel";
    dom.manualPanel.hidden = tab !== "manual";
  }

  dom.tabs.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-tab]");
    if (button) selectTab(button.dataset.tab);
  });

  /* ========================== EXCEL FILE UPLOAD ========================== */

  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function selectExcelFile(file) {
    if (!file) return;
    if (!/\.(xlsx|xls)$/i.test(file.name)) {
      showAlert(dom.excelAlert, "That doesn't look like an Excel file - choose a .xlsx or .xls file.");
      return;
    }
    showAlert(dom.excelAlert, null);
    state.excelFile = file;
    dom.dropzone.hidden = true;
    dom.excelFile.hidden = false;
    dom.excelFileName.textContent = file.name;
    dom.excelFileMeta.textContent = `${formatBytes(file.size)} · ready to upload`;
    dom.btnUploadExcel.disabled = false;
  }

  function removeExcelFile() {
    state.excelFile = null;
    dom.excelFileInput.value = "";
    dom.excelFile.hidden = true;
    dom.dropzone.hidden = false;
    dom.btnUploadExcel.disabled = true;
    showAlert(dom.excelAlert, null);
  }

  dom.dropzone.addEventListener("click", () => dom.excelFileInput.click());
  dom.dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      dom.excelFileInput.click();
    }
  });
  dom.dropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    dom.dropzone.classList.add("is-dragover");
  });
  dom.dropzone.addEventListener("dragleave", () => {
    dom.dropzone.classList.remove("is-dragover");
  });
  dom.dropzone.addEventListener("drop", (event) => {
    event.preventDefault();
    dom.dropzone.classList.remove("is-dragover");
    selectExcelFile(event.dataTransfer.files[0]);
  });
  dom.excelFileInput.addEventListener("change", (event) => selectExcelFile(event.target.files[0]));
  dom.btnRemoveExcelFile.addEventListener("click", removeExcelFile);

  dom.btnUploadExcel.addEventListener("click", () => {
    toast(
      "info",
      "Not connected to the database yet",
      `"${state.excelFile.name}" is staged, but saving it to the question bank needs the backend wired up first.`
    );
  });

  /* ============================ MANUAL ENTRY ============================ */

  function addOptionRow(en = "", ar = "") {
    const row = el("div", { class: "option-row" }, [
      el("input", { class: "logic-control", type: "text", placeholder: "Option (English)", value: en }),
      el("input", { class: "logic-control", type: "text", placeholder: "Option (Arabic)", value: ar, dir: "auto" }),
      el(
        "button",
        {
          type: "button",
          class: "btn-icon is-danger",
          "aria-label": "Remove this option",
          onClick: () => row.remove(),
        },
        [icon("i-x")]
      ),
    ]);
    dom.optionRows.append(row);
  }

  function syncOptionsVisibility() {
    const isChoice = CHOICE_TYPES.has(dom.answerType.value);
    dom.optionsField.hidden = !isChoice;
    if (isChoice && !dom.optionRows.children.length) {
      addOptionRow();
      addOptionRow();
    }
  }

  function readOptionRows() {
    const en = [];
    const ar = [];
    $$(".option-row", dom.optionRows).forEach((row) => {
      const inputs = $$("input", row);
      const enVal = inputs[0].value.trim();
      const arVal = inputs[1].value.trim();
      if (!enVal) return; // an option needs at least its English label
      en.push(enVal);
      ar.push(arVal);
    });
    return { en, ar };
  }

  function clearOptionRows() {
    clear(dom.optionRows);
  }

  dom.answerType.addEventListener("change", syncOptionsVisibility);
  dom.btnAddOption.addEventListener("click", () => addOptionRow());
  syncOptionsVisibility();

  function resetForm() {
    dom.form.reset();
    clearOptionRows();
    syncOptionsVisibility();
  }

  dom.form.addEventListener("submit", (event) => {
    event.preventDefault();

    const sectionEn = dom.sectionEn.value.trim();
    const questionEn = dom.questionEn.value.trim();
    const answerType = dom.answerType.value;
    const { en: optionsEn, ar: optionsAr } = readOptionRows();

    const errors = [];
    if (!sectionEn) errors.push("Section (English) is required.");
    if (!questionEn) errors.push("Question (English) is required.");
    if (CHOICE_TYPES.has(answerType) && optionsEn.length < 2) {
      errors.push("A choice question needs at least 2 answer options (English).");
    }
    if (errors.length) {
      showAlert(dom.manualAlert, errors.join(" "));
      return;
    }
    showAlert(dom.manualAlert, null);

    state.pending.push({
      id: `local-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      section_en: sectionEn,
      section_ar: dom.sectionAr.value.trim(),
      question_en: questionEn,
      question_ar: dom.questionAr.value.trim(),
      answer_type: answerType,
      options_en: optionsEn,
      options_ar: optionsAr,
      notes: dom.questionNotes.value.trim(),
    });
    savePending();
    renderPending();

    toast("success", "Added to pending list", "Keep adding questions, then submit them all together.");
    resetForm();
    dom.sectionEn.focus();
  });

  /* ============================= PENDING LIST ============================= */

  function removePending(id) {
    state.pending = state.pending.filter((q) => q.id !== id);
    savePending();
    renderPending();
  }

  function renderPending() {
    clear(dom.pendingList);

    dom.pendingCount.textContent = String(state.pending.length);
    dom.pendingCount.classList.toggle("is-zero", state.pending.length === 0);
    dom.pendingFoot.hidden = state.pending.length === 0;

    if (!state.pending.length) {
      dom.pendingList.append(
        el("div", { class: "state state-sm" }, [
          el("div", { class: "state-icon" }, [icon("i-inbox")]),
          el("p", { class: "state-title", text: "No pending questions yet" }),
          el("p", { class: "state-text", text: "Questions you add manually above will be listed here." }),
        ])
      );
      return;
    }

    state.pending.forEach((q, index) => {
      const options = q.options_en || [];
      dom.pendingList.append(
        el("li", { class: "pending-item" }, [
          el("span", { class: "pending-index", text: String(index + 1) }),
          el("div", { class: "pending-item-body" }, [
            el("p", { class: "pending-item-text", text: q.question_en }),
            el("p", {
              class: "pending-item-meta",
              text: `${q.section_en} · ${TYPE_LABELS[q.answer_type] || q.answer_type}`,
            }),
            options.length
              ? el(
                  "div",
                  { class: "pending-item-choices choices-list" },
                  options.map((choice) => el("span", { class: "choice", text: choice }))
                )
              : null,
          ]),
          el(
            "button",
            {
              type: "button",
              class: "btn-icon is-danger",
              "aria-label": `Remove pending question ${index + 1}`,
              onClick: () => removePending(q.id),
            },
            [icon("i-x")]
          ),
        ])
      );
    });
  }

  dom.btnClearPending.addEventListener("click", () => {
    if (!state.pending.length) return;
    const count = state.pending.length;
    state.pending = [];
    savePending();
    renderPending();
    toast("info", "Pending list cleared", `${plural(count, "question")} removed.`);
  });

  dom.btnSubmitPending.addEventListener("click", () => {
    toast(
      "info",
      "Not connected to the database yet",
      `${plural(state.pending.length, "question")} ready, but saving needs the backend wired up first.`
    );
  });

  /* ================================ INIT ================================ */

  selectTab(state.tab);
  renderPending();
  window.amelUser.then((me) => {
    storageKey = `${PENDING_STORAGE_KEY}:${me.username}`;
    state.pending = [...loadPending(), ...state.pending]; // plus any added before this was known
    savePending();
    renderPending();
  });
})();
