/* ==========================================================================
   Scoring Calculation page

   Workflow: upload the responses Excel (one row per respondent, e.g. a
   KoboToolbox export) -> add the scores (typed into the Add Score popup,
   and/or an Excel file) -> calculate -> download the results.
   Done saves them server-side (backend/data/scoring_reference/), so they're
   still there on the next visit. The two are kept apart: the Excel stays
   exactly as uploaded, typed answers have their own file, and a typed answer
   wins where both have it.
     POST   /api/scoring/responses-preview (multipart: file - read for the preview, not saved)
     GET    /api/scoring/reference     (restores the saved Excel + typed answers on load)
     POST   /api/scoring/rules-preview (multipart: file - shown in the popup, not saved)
     POST   /api/scoring/save      (multipart: added, optional file / remove_file)
     DELETE /api/scoring/reference (the Excel only)
     DELETE /api/scoring/added     (the typed answers only)
     POST   /api/scoring/calculate     (multipart: file - the responses)
   ========================================================================== */

(function () {
  "use strict";

  const state = {
    responsesFile: null, // the uploaded responses Excel, once it reads fine
    file: null, // the saved Excel: {filename, rules: [{answer, score, question?}]}
    added: [], // the saved typed answers: [{answer, score}]
    draft: [], // the popup's typed rows while it's open: [{answer, score}], all strings
    draftFile: null, // the popup's Excel: state.file, or a new one with its File in `upload`
    isCalculating: false,
    result: null, // full /api/scoring/calculate response
  };

  const dom = {
    submissionCountBadge: $("#submissionCountBadge"),
    btnUploadResponses: $("#btnUploadResponses"),
    responsesFileInput: $("#responsesFileInput"),
    responsesFile: $("#responsesFile"),
    responsesFileName: $("#responsesFileName"),
    responsesFileMeta: $("#responsesFileMeta"),
    btnRemoveResponses: $("#btnRemoveResponses"),
    questionnaireAlert: $("#questionnaireAlert"),
    submissionsSection: $("#submissionsPreviewSection"),
    submissionsTable: $("#submissionsTable"),

    btnAddScore: $("#btnAddScore"),
    addedFile: $("#addedFile"),
    addedFileMeta: $("#addedFileMeta"),
    btnRemoveAdded: $("#btnRemoveAdded"),
    uploadFile: $("#uploadFile"),
    uploadFileName: $("#uploadFileName"),
    uploadFileMeta: $("#uploadFileMeta"),
    btnRemoveFile: $("#btnRemoveFile"),
    rulesAlert: $("#rulesAlert"),

    scoreModalOverlay: $("#scoreModalOverlay"),
    scoreModalAlert: $("#scoreModalAlert"),
    scoreTableScroll: $("#scoreTableScroll"),
    scoreRows: $("#scoreRows"),
    scoreFileSection: $("#scoreFileSection"),
    scoreFileName: $("#scoreFileName"),
    scoreFileMeta: $("#scoreFileMeta"),
    scoreFileNote: $("#scoreFileNote"),
    scoreFileRows: $("#scoreFileRows"),
    btnScoreFileRemove: $("#btnScoreFileRemove"),
    btnAddScoreRow: $("#btnAddScoreRow"),
    btnCloseScoreModal: $("#btnCloseScoreModal"),
    btnScoreExcel: $("#btnScoreExcel"),
    rulesFileInput: $("#rulesFileInput"),
    btnScoreDone: $("#btnScoreDone"),

    btnCalculate: $("#btnCalculate"),
    btnCalculateLabel: $("#btnCalculateLabel"),
    calculateAlert: $("#calculateAlert"),
    calculateHint: $("#calculateHint"),

    resultsPanel: $("#resultsPanel"),
    statRespondents: $("#statRespondents"),
    statQuestions: $("#statQuestions"),
    statMatched: $("#statMatched"),
    statUnmatched: $("#statUnmatched"),
    statUnmatchedTile: $("#statUnmatchedTile"),
    alreadyScoredNote: $("#alreadyScoredNote"),
    unmatchedSection: $("#unmatchedSection"),
    unmatchedTable: $("#unmatchedTable"),
    resultsTable: $("#resultsTable"),
    btnDownload: $("#btnDownloadResults"),

    resultsModalOverlay: $("#resultsModalOverlay"),
    resultsModalSub: $("#resultsModalSub"),
    btnCloseResultsModal: $("#btnCloseResultsModal"),
    btnViewResults: $("#btnViewResults"),
    btnModalDownload: $("#btnModalDownload"),
  };

  /* ============================ ALERTS ============================ */

  function showAlert(container, message) {
    clear(container);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    container.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }

  /* ============================ TABLES ============================ */

  function renderTable(table, columns, rows, { limit, emptyText } = {}) {
    clear(table);
    if (!columns.length || !rows.length) {
      table.append(el("caption", { class: "muted", style: "caption-side:bottom;padding:var(--sp-3);text-align:left" }, emptyText || "Nothing to show yet."));
      return;
    }
    const thead = el("thead", {}, [el("tr", {}, columns.map((c) => el("th", { text: c })))]);
    const shown = limit ? rows.slice(0, limit) : rows;
    const tbody = el(
      "tbody",
      {},
      shown.map((row) =>
        el(
          "tr",
          {},
          columns.map((col) => {
            const value = row[col];
            const isScoreCol = col === "Total Score" || typeof value === "number";
            const isUnmatched = typeof value === "string" && value.startsWith("Unmatched");
            const text = value === null || value === undefined || value === "" ? "—" : String(value);
            return el("td", {
              class: isUnmatched ? "is-unmatched" : isScoreCol ? "is-score" : value === null ? "is-empty" : "",
              text,
            });
          })
        )
      )
    );
    table.append(thead, tbody);
  }

  /* ==================== 1. RESPONSES UPLOAD ==================== */
  /* The responses file (one row per respondent) stays in the browser and */
  /* is sent with each calculation; the server only reads it for a preview. */

  async function handleResponsesFile(file) {
    if (!file) return;
    state.responsesFile = null;
    resetResults();
    dom.responsesFile.hidden = false;
    dom.responsesFileName.textContent = file.name;
    dom.responsesFileMeta.textContent = "Reading…";
    dom.submissionsSection.hidden = true;
    dom.submissionCountBadge.hidden = true;
    showAlert(dom.questionnaireAlert, null);
    updateCalculateAvailability();

    const formData = new FormData();
    formData.append("file", file);
    try {
      const res = await request("/api/scoring/responses-preview", { method: "POST", body: formData });
      const data = await res.json();
      state.responsesFile = file;
      dom.responsesFileMeta.textContent = `${plural(data.respondents, "respondent")} · ${plural(data.columns.length, "question")}`;
      dom.submissionCountBadge.hidden = false;
      dom.submissionCountBadge.textContent = plural(data.respondents, "respondent");
      dom.submissionsSection.hidden = false;
      renderTable(dom.submissionsTable, data.columns, data.rows, { limit: 10 });
      toast("success", "Responses loaded", `${plural(data.respondents, "respondent")} ready to score.`);
    } catch (error) {
      dom.responsesFileMeta.textContent = "Could not read this file.";
      showAlert(dom.questionnaireAlert, error.message);
      toast("error", "Could not read the responses file", error.message);
    } finally {
      updateCalculateAvailability();
    }
  }

  dom.btnUploadResponses.addEventListener("click", () => dom.responsesFileInput.click());

  dom.responsesFileInput.addEventListener("change", (event) => {
    const file = event.target.files[0];
    event.target.value = ""; // lets the same filename be re-chosen later
    handleResponsesFile(file);
  });

  dom.btnRemoveResponses.addEventListener("click", () => {
    state.responsesFile = null;
    resetResults();
    dom.responsesFile.hidden = true;
    dom.submissionsSection.hidden = true;
    dom.submissionCountBadge.hidden = true;
    showAlert(dom.questionnaireAlert, null);
    updateCalculateAvailability();
  });

  /* ==================== 2. ADD SCORE POPUP ==================== */
  /* Two separate things: the answers the user types, and an Excel file    */
  /* shown read-only. Nothing is saved until Done, and Done leaves a saved */
  /* Excel exactly as it was unless the user replaced or removed it.       */

  function hasScores() {
    return Boolean(state.file) || state.added.length > 0;
  }

  /** The rows that count: not left completely empty. */
  function filledRows(rows) {
    return rows.filter((row) => row.answer.trim() || row.score.trim());
  }

  function toTableRows(added) {
    return added.map((row) => ({ answer: row.answer, score: String(row.score) }));
  }

  function matchKey(text) {
    return text.trim().split(/\s+/).join(" ").toLowerCase();
  }

  function scoreRow(row) {
    const answer = el("input", {
      class: "logic-control",
      type: "text",
      dir: "auto",
      placeholder: "Answer",
      "aria-label": "Answer",
      value: row.answer,
      onInput: () => {
        row.answer = answer.value;
        answer.classList.remove("is-invalid");
        showAlert(dom.scoreModalAlert, null);
        renderFileRows();
      },
      onKeydown: (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          score.focus();
        }
      },
    });
    const score = el("input", {
      class: "logic-control",
      type: "number",
      step: "any",
      placeholder: "0",
      "aria-label": "Score",
      value: row.score,
      onInput: () => {
        row.score = score.value;
        score.classList.remove("is-invalid");
        showAlert(dom.scoreModalAlert, null);
      },
      onKeydown: (event) => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        const next = tr.nextElementSibling;
        if (next) next.querySelector("input").focus();
        else addScoreRow();
      },
    });
    const tr = el("tr", {}, [
      el("td", {}, [answer]),
      el("td", {}, [score]),
      el("td", {}, [
        el(
          "button",
          {
            type: "button",
            class: "btn btn-ghost btn-sm",
            "aria-label": "Remove this answer",
            onClick: () => {
              state.draft.splice(state.draft.indexOf(row), 1);
              tr.remove();
              renderFileRows();
            },
          },
          [icon("i-x")]
        ),
      ]),
    ]);
    tr.row = row;
    tr.answerInput = answer;
    tr.scoreInput = score;
    return tr;
  }

  function renderScoreRows() {
    clear(dom.scoreRows);
    dom.scoreRows.append(...state.draft.map(scoreRow));
  }

  function addScoreRow() {
    const row = { answer: "", score: "" };
    state.draft.push(row);
    const tr = scoreRow(row);
    dom.scoreRows.append(tr);
    tr.answerInput.focus();
  }

  /** The Excel's rows, read-only - struck through where a typed answer replaces them. */
  function renderFileRows() {
    const file = state.draftFile;
    dom.scoreFileSection.hidden = !file;
    if (!file) return;
    dom.scoreFileName.textContent = file.filename;
    const replaces = file.replaces ? ` · replaces ${file.replaces} when you press Done` : "";
    dom.scoreFileMeta.textContent =
      plural(file.rules.length, "scored answer") +
      (file.upload ? replaces || " · saved when you press Done" : " · original file, unchanged");
    const warnings = file.warnings || [];
    const more = warnings.length > 1 ? ` (+${warnings.length - 1} more like this)` : "";
    dom.scoreFileNote.hidden = !warnings.length;
    dom.scoreFileNote.textContent = warnings.length ? warnings[0] + more : "";
    const typed = new Set(state.draft.map((row) => matchKey(row.answer)));
    clear(dom.scoreFileRows);
    dom.scoreFileRows.append(
      ...file.rules.map((rule) =>
        el("tr", { class: typed.has(matchKey(rule.answer)) ? "is-replaced" : "" }, [
          el("td", {}, [
            el("p", { class: "score-row-answer", dir: "auto", text: rule.answer }),
            rule.question ? el("p", { class: "score-row-question", dir: "auto", text: rule.question }) : null,
          ]),
          el("td", { class: "score-row-score", text: String(rule.score) }),
        ])
      )
    );
  }

  function openScoreModal() {
    state.draft = toTableRows(state.added);
    if (!state.draft.length) state.draft.push({ answer: "", score: "" });
    state.draftFile = state.file;
    renderScoreRows();
    renderFileRows();
    showAlert(dom.scoreModalAlert, null);
    dom.scoreModalOverlay.hidden = false;
    dom.scoreTableScroll.scrollTop = 0;
    dom.scoreRows.querySelector("input").focus();
  }

  /** Closing without Done keeps what was saved - so ask first if anything changed. */
  function closeScoreModal() {
    const changed =
      state.draftFile !== state.file ||
      JSON.stringify(filledRows(state.draft)) !== JSON.stringify(toTableRows(state.added));
    if (changed && !window.confirm("Close without saving? Press Done to keep your changes.")) return;
    dom.scoreModalOverlay.hidden = true;
  }

  /** Takes in what the server says is saved, and shows it under the upload buttons. */
  function applySavedScores(data) {
    state.file = data.file;
    state.added = data.added;
    dom.uploadFile.hidden = !state.file;
    if (state.file) {
      dom.uploadFileName.textContent = state.file.filename;
      dom.uploadFileMeta.textContent = `${plural(state.file.rules.length, "scored answer")} · original Excel file`;
    }
    dom.addedFile.hidden = !state.added.length;
    dom.addedFileMeta.textContent =
      plural(state.added.length, "scored answer") + (state.file ? " · used instead of the Excel file where they overlap" : "");
    resetResults(); // any results on the page came from the old scores
    updateCalculateAvailability();
  }

  async function handleScoreFile(file) {
    if (!file) return;
    const formData = new FormData();
    formData.append("file", file);
    dom.btnScoreExcel.disabled = true;
    showAlert(dom.scoreModalAlert, null);
    try {
      const res = await request("/api/scoring/rules-preview", { method: "POST", body: formData });
      const data = await res.json();
      state.draftFile = {
        filename: file.name,
        rules: data.rules,
        warnings: data.warnings,
        upload: file,
        replaces: state.draftFile ? state.draftFile.filename : null,
      };
      renderFileRows();
      dom.scoreFileSection.scrollIntoView({ block: "start" });
    } catch (error) {
      showAlert(dom.scoreModalAlert, error.message);
    } finally {
      dom.btnScoreExcel.disabled = false;
    }
  }

  async function saveScores() {
    const rows = filledRows(state.draft);
    let firstInvalid = null;
    Array.from(dom.scoreRows.children).forEach((tr) => {
      if (!rows.includes(tr.row)) return;
      const missing = [
        [tr.answerInput, !tr.row.answer.trim()],
        [tr.scoreInput, !tr.row.score.trim()],
      ];
      missing.forEach(([input, isMissing]) => {
        input.classList.toggle("is-invalid", isMissing);
        if (isMissing && !firstInvalid) firstInvalid = input;
      });
    });
    if (firstInvalid) {
      showAlert(dom.scoreModalAlert, "Every answer needs a score - fill in the marked boxes, or remove those rows.");
      firstInvalid.focus();
      return;
    }

    const formData = new FormData();
    formData.append("added", JSON.stringify(rows));
    if (state.draftFile && state.draftFile.upload) formData.append("file", state.draftFile.upload);
    if (!state.draftFile && state.file) formData.append("remove_file", "true");

    dom.btnScoreDone.disabled = true;
    showAlert(dom.scoreModalAlert, null);
    try {
      const res = await request("/api/scoring/save", { method: "POST", body: formData });
      applySavedScores(await res.json());
      dom.scoreModalOverlay.hidden = true;
      if (hasScores()) toast("success", "Scores saved", "Ready to calculate.");
    } catch (error) {
      showAlert(dom.scoreModalAlert, error.message);
    } finally {
      dom.btnScoreDone.disabled = false;
    }
  }

  dom.btnAddScore.addEventListener("click", openScoreModal);
  dom.btnAddScoreRow.addEventListener("click", addScoreRow);
  dom.btnCloseScoreModal.addEventListener("click", closeScoreModal);
  dom.btnScoreDone.addEventListener("click", saveScores);
  dom.btnScoreExcel.addEventListener("click", () => dom.rulesFileInput.click());
  dom.btnScoreFileRemove.addEventListener("click", () => {
    state.draftFile = null;
    renderFileRows();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !dom.scoreModalOverlay.hidden) closeScoreModal();
  });

  dom.rulesFileInput.addEventListener("change", (event) => {
    const file = event.target.files[0];
    event.target.value = ""; // lets the same filename be re-chosen later
    handleScoreFile(file);
  });

  async function removeSaved(path, question) {
    if (!window.confirm(question)) return;
    try {
      const res = await request(path, { method: "DELETE" });
      applySavedScores(await res.json());
      showAlert(dom.rulesAlert, null);
    } catch (error) {
      toast("error", "Could not remove the saved scores", error.message);
    }
  }

  dom.btnRemoveFile.addEventListener("click", () =>
    removeSaved("/api/scoring/reference", `Remove the Excel file ${state.file.filename}? Your typed answers stay.`)
  );
  dom.btnRemoveAdded.addEventListener("click", () =>
    removeSaved("/api/scoring/added", `Remove your ${plural(state.added.length, "typed answer")}? The Excel file stays.`)
  );

  /** Restores the saved Excel and typed answers (if any) on page load, so
   * they don't have to be added again every visit. */
  async function loadPersistedReference() {
    try {
      const res = await request("/api/scoring/reference");
      applySavedScores(await res.json());
    } catch (error) {
      /* The server's unreachable - not fatal, the page's usual errors will say so on upload. */
    }
  }

  /* ==================== 3. CALCULATE ==================== */

  function updateCalculateAvailability() {
    const missing = [];
    if (!state.responsesFile) missing.push("upload the responses Excel");
    if (!hasScores()) missing.push("add the scores");

    dom.btnCalculate.disabled = missing.length > 0 || state.isCalculating;
    dom.calculateHint.textContent =
      missing.length && !state.isCalculating ? `First ${missing.join(", then ")}.` : "";
  }

  function paintCalculateButton() {
    clear(dom.btnCalculate);
    if (state.isCalculating) {
      dom.btnCalculate.append(el("span", { class: "spinner" }), el("span", { text: "Calculating…" }));
    } else {
      dom.btnCalculate.append(icon("i-calculator"), el("span", { id: "btnCalculateLabel", text: "Calculate Scores" }));
    }
  }

  function resetResults() {
    state.result = null;
    dom.resultsPanel.hidden = true;
    dom.resultsModalOverlay.hidden = true;
  }

  dom.btnCalculate.addEventListener("click", async () => {
    if (dom.btnCalculate.disabled) return;
    state.isCalculating = true;
    dom.btnCalculate.disabled = true;
    paintCalculateButton();
    showAlert(dom.calculateAlert, null);

    const formData = new FormData();
    formData.append("file", state.responsesFile);

    try {
      const res = await request("/api/scoring/calculate", { method: "POST", body: formData });
      const data = await res.json();
      state.result = data;
      renderResults(data);
      openResultsModal(data);
      toast("success", "Scores calculated", `${plural(data.summary.respondents, "respondent")} processed.`);
    } catch (error) {
      showAlert(dom.calculateAlert, error.message);
      toast("error", "Could not calculate scores", error.message);
    } finally {
      state.isCalculating = false;
      paintCalculateButton();
      updateCalculateAvailability();
    }
  });

  /* ==================== 4. RESULTS ==================== */

  function renderResults(data) {
    dom.resultsPanel.hidden = false;
    dom.statRespondents.textContent = data.summary.respondents;
    dom.statQuestions.textContent = data.summary.questions;
    dom.statMatched.textContent = data.summary.matched;
    dom.statUnmatched.textContent = data.summary.unmatched;
    dom.statUnmatchedTile.classList.toggle("is-warn", data.summary.unmatched > 0);

    // Which columns were already scores, so a quantity that slipped in shows.
    const already = data.summary.already_scored || [];
    dom.alreadyScoredNote.hidden = !already.length;
    dom.alreadyScoredNote.textContent = already.length
      ? `Already scored in your file (0 to 3), added to the total as they are: ${already.join(" · ")}`
      : "";

    dom.unmatchedSection.hidden = data.unmatched.length === 0;
    renderTable(
      dom.unmatchedTable,
      ["Respondent #", "Question", "Answer"],
      data.unmatched.map((u) => ({ "Respondent #": u.respondent, Question: u.question, Answer: u.answer }))
    );

    renderTable(dom.resultsTable, data.columns, data.rows_preview, { limit: 20 });
  }

  function downloadResults() {
    if (!state.result) return;
    const byteChars = atob(state.result.xlsx_base64);
    const bytes = new Uint8Array(byteChars.length);
    for (let i = 0; i < byteChars.length; i++) bytes[i] = byteChars.charCodeAt(i);
    const blob = new Blob([bytes], {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    const url = URL.createObjectURL(blob);
    const link = el("a", { href: url, download: state.result.filename });
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    toast("success", "Results downloaded", state.result.filename);
  }

  dom.btnDownload.addEventListener("click", downloadResults);

  /* ---- Results popup: shown right after a successful calculation, ---- */
  /* ---- offering a quick "view the in-page preview" or "download". ---- */

  function openResultsModal(data) {
    dom.resultsModalSub.textContent =
      `${plural(data.summary.respondents, "respondent")} scored - ` +
      `${plural(data.summary.matched, "matched answer")}` +
      (data.summary.unmatched > 0 ? `, ${plural(data.summary.unmatched, "unmatched answer")}` : "") +
      ".";
    dom.resultsModalOverlay.hidden = false;
  }

  function closeResultsModal() {
    dom.resultsModalOverlay.hidden = true;
  }

  dom.btnCloseResultsModal.addEventListener("click", closeResultsModal);
  dom.btnModalDownload.addEventListener("click", downloadResults);
  dom.btnViewResults.addEventListener("click", () => {
    closeResultsModal();
    dom.resultsPanel.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  dom.resultsModalOverlay.addEventListener("click", (event) => {
    if (event.target === dom.resultsModalOverlay) closeResultsModal();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !dom.resultsModalOverlay.hidden) closeResultsModal();
  });

  /* ==================== INIT ==================== */

  paintCalculateButton();
  updateCalculateAvailability();
  loadPersistedReference();
})();
