/* ==========================================================================
   Pre/Post page — upload one or more existing Excel/Word/PDF files and turn
   them straight into KoboToolbox forms: download them as XLSForms, or submit
   them directly. With several files, each starts as its own form. Nothing
   here is ever saved - each button re-sends the same in-browser File
   objects (plus whatever reordering/skip-logic edits were made in the
   browser) to a stateless backend endpoint that parses them, builds the
   forms, and discards everything once the response is sent.
   The preview list mirrors the main Questionnaire Builder's "preview &
   logic" list (js/app.js): reorder arrows, a skip-logic/"Other" editor per
   question, and the parsed answer choices shown under each question.
   The EN / AR / EN+AR buttons work like the Livelihood builder's: they set
   what the preview shows and which language(s) the generated form has.
   "Separate forms with AI" asks the AI model (via the backend: Gemma 4 on OpenRouter) to
   split a file holding several questionnaires - e.g. women's and girls'
   pre- and post-tests - into separate forms, which are then downloaded as
   one XLSForm each (in a ZIP) or submitted as separate KoboToolbox
   projects. When the file has an English and an Arabic version of the same
   questionnaire, each English question is paired with its Arabic twin into
   one bilingual question (state.translations). The split is only a
   suggestion: questions can be moved, forms renamed or merged.
   Uses js/common.js for $, $$, el, icon, clear, plural, toast, request.
   ========================================================================== */

(function () {
  "use strict";

  const TYPE_LABELS = {
    single_choice: "Single choice",
    multi_choice: "Multiple choice",
    numeric: "Numeric",
    text: "Free text",
    date: "Date",
    datetime: "Date and time",
    time: "Time",
  };

  const state = {
    files: [], // the selected File objects, in order - re-read by every action, never uploaded ahead of time
    order: [], // question ids, in display/output order
    byId: new Map(), // id -> question object from the preview API
    logic: new Map(), // id -> { skip, validation, otherSpecify }
    logicOpen: null, // id of the question whose logic editor is expanded
    isBusy: false,
    language: "en", // "en" | "ar" | "both" - whatever the file contains, until a button is clicked
    languagePicked: false, // true once EN / AR / EN+AR was clicked - then a new file doesn't override it
    forms: [], // [{key, title}] once split into several forms; empty = one form
    formOf: new Map(), // question id -> form key (only while split)
    nextFormKey: 1,
    translations: new Map(), // English question id -> its Arabic twin's id, after pairing
    ai: new Map(), // question id -> what the AI translated for it: {text, text_ar, choices, choices_ar}
    aiSections: new Map(), // section title -> its AI translation
  };

  const LANGUAGE_NAMES = { en: "English", ar: "Arabic", both: "English + Arabic" };

  const dom = {
    uploadAlert: $("#uploadAlert"),
    dropzone: $("#fileDropzone"),
    fileInput: $("#fileInput"),
    fileList: $("#fileList"),
    btnPreview: $("#btnPreview"),
    btnPreviewLabel: $("#btnPreviewLabel"),

    previewPanel: $("#previewPanel"),
    previewCount: $("#previewCount"),
    previewList: $("#previewList"),
    languageFilter: $("#languageFilter"),
    bulkOtherSpecify: $("#previewPanel [data-bulk-other-specify]"),
    splitLabel: $("#splitLabel"),
    btnSplit: $("#btnSplit"),
    btnMerge: $("#btnMerge"),

    actionPanel: $("#actionPanel"),
    btnGenerate: $("#btnGenerate"),
    btnGenerateLabel: $("#btnGenerateLabel"),
    btnSubmitKobo: $("#btnSubmitKobo"),
    btnSubmitKoboLabel: $("#btnSubmitKoboLabel"),
  };

  /* ============================== ALERTS ============================== */

  function showAlert(message) {
    clear(dom.uploadAlert);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    dom.uploadAlert.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }


  function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  /* ========================== FILE SELECTION ========================== */

  function resetDownstream() {
    dom.previewPanel.hidden = true;
    dom.actionPanel.hidden = true;
    state.order = [];
    state.byId = new Map();
    state.logic = new Map();
    state.logicOpen = null;
    clearForms();
    state.translations = new Map();
    state.ai = new Map();
    state.aiSections = new Map();
  }

  /** Adds files to the list (the same file twice is ignored). Any change
   * to the list means previewing again, so what's below is cleared. */
  function addFiles(fileList) {
    const picked = [...(fileList || [])];
    if (!picked.length || state.isBusy) return;
    const supported = picked.filter((file) => /\.(xlsx|xls|docx|pptx|pdf)$/i.test(file.name));
    const skipped = picked.length - supported.length;
    showAlert(
      skipped
        ? `${plural(skipped, "file")} skipped - choose Excel (.xlsx/.xls), Word (.docx), PowerPoint (.pptx) or PDF files.`
        : null
    );
    const known = new Set(state.files.map((file) => `${file.name}|${file.size}|${file.lastModified}`));
    supported.forEach((file) => {
      const key = `${file.name}|${file.size}|${file.lastModified}`;
      if (!known.has(key)) {
        known.add(key);
        state.files.push(file);
      }
    });
    renderFiles();
    resetDownstream();
  }

  function removeFile(index) {
    if (state.isBusy) return;
    state.files.splice(index, 1);
    showAlert(null);
    renderFiles();
    resetDownstream();
  }

  function renderFiles() {
    clear(dom.fileList);
    dom.fileList.hidden = !state.files.length;
    state.files.forEach((file, index) =>
      dom.fileList.append(
        el("div", { class: "upload-file" }, [
          icon("i-sheet"),
          el("div", { class: "upload-file-info" }, [
            el("p", { class: "upload-file-name", text: file.name }),
            el("p", { class: "upload-file-meta", text: `${formatBytes(file.size)} · not uploaded yet` }),
          ]),
          el(
            "button",
            {
              type: "button",
              class: "btn btn-ghost btn-sm",
              "aria-label": `Remove ${file.name}`,
              onClick: () => removeFile(index),
            },
            [icon("i-x")]
          ),
        ])
      )
    );
    setButtonBusy(dom.btnPreview, null, "", false, previewLabel());
    dom.btnPreview.disabled = !state.files.length;
  }

  /** Every selected file goes with every request, under "files". */
  function appendFiles(form) {
    state.files.forEach((file) => form.append("files", file));
  }

  dom.dropzone.addEventListener("click", () => dom.fileInput.click());
  dom.dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      dom.fileInput.click();
    }
  });
  dom.dropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    dom.dropzone.classList.add("is-dragover");
  });
  dom.dropzone.addEventListener("dragleave", () => dom.dropzone.classList.remove("is-dragover"));
  dom.dropzone.addEventListener("drop", (event) => {
    event.preventDefault();
    dom.dropzone.classList.remove("is-dragover");
    addFiles(event.dataTransfer.files);
  });
  dom.fileInput.addEventListener("change", (event) => {
    addFiles(event.target.files);
    event.target.value = ""; // so picking the same file again after removing it still fires
  });

  /* ======================= SKIP LOGIC & "OTHER" ======================= */
  // Ported from js/app.js so this preview behaves exactly like the main
  // Questionnaire Builder's: skip logic stays a manual, per-question
  // choice, but "Other" specify has one master switch for every eligible
  // question at once. Rows are grouped by their section (the closest
  // equivalent here to the builder's indicator group) so a skip condition
  // can only depend on a question written earlier in the form.

  const isChoice = (q) => q.answer_type === "single_choice" || q.answer_type === "multi_choice";

  const OTHER_CHOICE_RE = /other|أخرى|اخرى/i;
  const hasOtherChoice = (q) =>
    isChoice(q) && [...(q.choices || []), ...(q.choices_ar || [])].some((c) => OTHER_CHOICE_RE.test(c));

  // Uploaded files rarely carry a real EN/AR pair (see the parsers in
  // pre_post_export.py), so the language toggle alone can't tell us which
  // rows read right-to-left - a question's own text does.
  const RTL_RE = /[؀-ۿݐ-ݿ]/;

  /** The question with the AI's translations filling whatever the file
   * left empty - the file's own text always wins. */
  function view(q) {
    const ai = state.ai.get(q.id) || {};
    const has = (list) => (list || []).length > 0;
    return {
      ...q,
      text: q.text || ai.text || "",
      text_ar: q.text_ar || ai.text_ar || "",
      choices: has(q.choices) ? q.choices : ai.choices || [],
      choices_ar: has(q.choices_ar) ? q.choices_ar : ai.choices_ar || [],
      indicator: q.indicator || state.aiSections.get(q.indicator_ar) || "",
      indicator_ar: q.indicator_ar || state.aiSections.get(q.indicator) || "",
    };
  }

  /** One question's text in the chosen language - the other side when the
   * file doesn't have it, both (English first) for EN+AR. Same rules as
   * pickText() in js/app.js and the backend's localization.pick(). */
  function displayLines(q) {
    q = view(q);
    const en = q.text || "";
    const ar = q.text_ar || "";
    if (state.language === "ar") return [ar || en];
    if (state.language === "both") {
      const both = [en, ar].filter(Boolean);
      return both.length ? both : [""];
    }
    return [en || ar];
  }

  function displayChoices(q) {
    q = view(q);
    const en = q.choices || [];
    const ar = q.choices_ar || [];
    if (state.language === "ar") return ar.length ? ar : en;
    if (state.language === "both" && en.length && ar.length === en.length) {
      return en.map((choice, i) => (ar[i] && ar[i] !== choice ? `${choice} / ${ar[i]}` : choice));
    }
    return en.length ? en : ar;
  }

  const SKIP_OPERATORS = {
    single_choice: [["=", "is"], ["!=", "is not"]],
    multi_choice: [["selected", "includes"], ["not_selected", "does not include"]],
    numeric: [["=", "="], ["!=", "≠"], [">", ">"], [">=", "≥"], ["<", "<"], ["<=", "≤"]],
    text: [["=", "is"], ["!=", "is not"]],
  };

  /* ---------- several forms (after "Separate forms with AI") ---------- */

  const isSplit = () => state.forms.length > 1;
  const formKeyOf = (id) => (isSplit() ? state.formOf.get(id) : 0);
  const sameForm = (a, b) => formKeyOf(a) === formKeyOf(b);
  const idsOfForm = (key) => state.order.filter((id) => formKeyOf(id) === key);

  function clearForms() {
    state.forms = [];
    state.formOf = new Map();
  }

  /** Forms that lost their last question go; one form left means not split any more. */
  function pruneForms() {
    state.forms = state.forms.filter((form) => idsOfForm(form.key).length);
    if (state.forms.length < 2) clearForms();
  }

  /** Skip conditions can only depend on a question in the same form. */
  function dropCrossFormSkips() {
    let dropped = 0;
    for (const [id, rules] of state.logic) {
      if (rules.skip && rules.skip.question_id && !sameForm(id, rules.skip.question_id)) {
        rules.skip = null;
        dropped += 1;
      }
    }
    if (dropped) {
      toast("info", "Skip logic removed", `${plural(dropped, "condition")} depended on a question now in another form.`);
    }
  }

  /** English question + its Arabic twin (from the file's Arabic version) ->
   * one bilingual question under the English id; the twin leaves the list,
   * and skip conditions that pointed at it point at the English question. */
  function applyTranslations(translations) {
    const twinOf = new Map();
    Object.entries(translations || {}).forEach(([enId, arId]) => {
      const en = state.byId.get(enId);
      const ar = state.byId.get(arId);
      if (!en || !ar || enId === arId) return;
      state.byId.set(enId, {
        ...en,
        text_ar: en.text_ar || ar.text_ar || ar.text,
        choices_ar: (en.choices_ar || []).length ? en.choices_ar : (ar.choices_ar || []).length ? ar.choices_ar : ar.choices || [],
      });
      state.byId.delete(arId);
      state.logic.delete(arId);
      state.formOf.delete(arId);
      state.translations.set(enId, arId);
      twinOf.set(arId, enId);
    });
    if (!twinOf.size) return 0;
    state.order = state.order.filter((id) => !twinOf.has(id));
    for (const rules of state.logic.values()) {
      if (rules.skip && twinOf.has(rules.skip.question_id)) rules.skip.question_id = twinOf.get(rules.skip.question_id);
    }
    if (state.logicOpen && twinOf.has(state.logicOpen)) state.logicOpen = null;
    return twinOf.size;
  }

  /** The pairs for these questions, for the backend - {englishId: arabicId}. */
  function translationsFor(ids) {
    const pairs = {};
    ids.forEach((id) => {
      if (state.translations.has(id)) pairs[id] = state.translations.get(id);
    });
    return pairs;
  }

  function applySplit(forms) {
    forms.forEach((form) => applyTranslations(form.translations));
    state.forms = forms.map((form) => ({
      key: state.nextFormKey++,
      title: form.title,
      title_ar: form.title_ar || "", // used as the form title for an Arabic-only export, until the title is edited
      language: form.language,
    }));
    state.formOf = new Map();
    forms.forEach((form, i) => form.question_ids.forEach((id) => state.formOf.set(id, state.forms[i].key)));
    // Questions the split didn't mention (removed since?) stay with the first form.
    state.order.forEach((id) => {
      if (!state.formOf.has(id)) state.formOf.set(id, state.forms[0].key);
    });
    // Keep each form's questions together, in the order they were already in.
    state.order = state.forms.flatMap((form) => state.order.filter((id) => state.formOf.get(id) === form.key));
    pruneForms();
    dropCrossFormSkips();
  }

  function moveToForm(id, key) {
    if (key === "new") {
      key = state.nextFormKey++;
      state.forms.push({ key, title: `Form ${state.forms.length + 1}` });
    }
    key = Number(key);
    const ids = idsOfForm(key);
    state.formOf.set(id, key);
    state.order.splice(state.order.indexOf(id), 1);
    const after = ids.length ? state.order.indexOf(ids[ids.length - 1]) + 1 : state.order.length;
    state.order.splice(after, 0, id);
    pruneForms();
    dropCrossFormSkips();
    renderPreview();
  }

  function writtenOrder() {
    const byGroup = new Map();
    state.order.forEach((id) => {
      const q = state.byId.get(id);
      if (!q) return;
      const group = `${formKeyOf(id)}|${q.section}`; // sections never span two forms
      if (!byGroup.has(group)) byGroup.set(group, []);
      byGroup.get(group).push(id);
    });
    return [...byGroup.values()].flat();
  }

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

  function otherSpecifyEligible() {
    return state.order.map((id) => state.byId.get(id)).filter((q) => q && hasOtherChoice(q));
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

  function renderBulkOtherSpecify() {
    const eligible = otherSpecifyEligible();
    if (!dom.bulkOtherSpecify) return;
    if (!eligible.length) {
      dom.bulkOtherSpecify.hidden = true;
      return;
    }
    const on = allOtherSpecifyOn(eligible);
    dom.bulkOtherSpecify.hidden = false;
    $(".bulk-action-label", dom.bulkOtherSpecify).textContent = `"Other" specify, ${plural(eligible.length, "question")}`;
    $(".logic-switch", dom.bulkOtherSpecify).setAttribute("aria-checked", on ? "true" : "false");
  }

  function logicPayload() {
    const payload = {};
    for (const [id, rules] of state.logic) {
      if (!state.byId.has(id)) continue;
      const entry = {};
      if (skipIsSet(rules.skip)) entry.skip = { ...rules.skip, value: String(rules.skip.value) };
      if (validationIsSet(rules.validation)) entry.validation = rules.validation;
      if (rules.otherSpecify) entry.other_specify = true;
      if (Object.keys(entry).length) payload[id] = entry;
    }
    return payload;
  }

  /** The question's number as shown - counted within its own form once split. */
  function previewNumber(id) {
    return (isSplit() ? idsOfForm(formKeyOf(id)) : state.order).indexOf(id) + 1;
  }

  function logicBadges(id) {
    const rules = state.logic.get(id);
    if (!rules) return [];
    const badges = [];
    if (skipIsSet(rules.skip)) {
      const written = writtenOrder();
      const ok = sameForm(rules.skip.question_id, id) && written.indexOf(rules.skip.question_id) < written.indexOf(id);
      const parent = state.byId.get(rules.skip.question_id);
      const opLabel = parent ? (SKIP_OPERATORS[parent.answer_type].find(([op]) => op === rules.skip.operator) || [])[1] || "" : "";
      const valueLabel = parent && isChoice(parent) ? displayChoices(parent)[Number(rules.skip.value)] : rules.skip.value;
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

  function paintLogicBadges(id) {
    document.querySelectorAll(`[data-logic-badges="${CSS.escape(id)}"]`).forEach((holder) => {
      clear(holder);
      logicBadges(id).forEach((badge) => holder.append(badge));
    });
  }

  function buildLogicEditor(q) {
    const rules = getLogic(q.id);
    const written = writtenOrder();
    const earlier = written
      .slice(0, written.indexOf(q.id))
      .filter((id) => sameForm(id, q.id))
      .map((id) => state.byId.get(id))
      .filter((p) => SKIP_OPERATORS[p.answer_type]); // no skip conditions on dates/times

    const parent = rules.skip ? state.byId.get(rules.skip.question_id) : null;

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
            const p = state.byId.get(parentId);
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
            text: `Q${previewNumber(p.id)}. ${displayLines(p)[0].split("\n")[0]}`,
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
            displayChoices(parent).map((choice, i) =>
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

  /* ============================== PREVIEW ============================== */

  /** Up/down - within the question's own form once split. */
  function moveQuestion(id, delta) {
    const index = state.order.indexOf(id);
    let target = index + delta;
    while (target >= 0 && target < state.order.length && !sameForm(state.order[target], id)) target += delta;
    if (index < 0 || target < 0 || target >= state.order.length) return;
    [state.order[index], state.order[target]] = [state.order[target], state.order[index]];
    renderPreview();
  }

  function removeQuestion(id) {
    const index = state.order.indexOf(id);
    if (index === -1) return;
    state.order.splice(index, 1);
    state.byId.delete(id);
    state.logic.delete(id);
    state.formOf.delete(id);
    if (state.logicOpen === id) state.logicOpen = null;
    pruneForms();
    renderPreview();
  }

  /** The question text in the chosen language (see displayLines) - one
   * line, or English then Arabic for EN+AR. */
  function buildTextLines(q) {
    return displayLines(q).map((value) => el("p", { class: "preview-text", text: value }));
  }

  /** The section title in the chosen language (translated if need be). */
  function sectionLabel(q) {
    const v = view(q);
    if (state.language === "ar") return v.indicator_ar || q.section;
    if (state.language === "en") return v.indicator || q.section;
    return [...new Set([v.indicator, v.indicator_ar].filter(Boolean))].join(" / ") || q.section;
  }

  /** "translated by AI" on a row whose shown text came from the model. */
  function aiNote(q) {
    const ai = state.ai.get(q.id);
    if (!ai) return "";
    const sides = state.language === "both" ? ["", "_ar"] : state.language === "ar" ? ["_ar"] : [""];
    const used = sides.some(
      (side) => (ai[`text${side}`] && !q[`text${side}`]) || ((ai[`choices${side}`] || []).length && !(q[`choices${side}`] || []).length)
    );
    return used ? "translated by AI" : "";
  }

  /** "Form: [Women ▾]" under a question once split - moves it to another form. */
  function buildFormSelect(id) {
    return el(
      "select",
      {
        class: "logic-control form-move",
        "aria-label": "Move this question to another form",
        onChange: (event) => moveToForm(id, event.target.value),
      },
      [
        ...state.forms.map((form, i) =>
          el("option", { value: String(form.key), selected: form.key === formKeyOf(id), text: `Form: ${form.title || `Form ${i + 1}`}` })
        ),
        el("option", { value: "new", text: "Move to a new form" }),
      ]
    );
  }

  function buildPreviewItem(id, index, count) {
    const q = state.byId.get(id);
    if (!q) return null;
    const choices = displayChoices(q);
    const choiceSummary = choices.length
      ? `${TYPE_LABELS[q.answer_type] || q.answer_type} · ${plural(choices.length, "choice")}`
      : TYPE_LABELS[q.answer_type] || q.answer_type;
    // What a Word form table added: a scale, a 0-10 score, a pre-filled answer, an optional box.
    const extras = [
      q.appearance === "likert" ? "rating scale" : null,
      q.range ? `score ${[q.range[0] ?? "", q.range[1] ?? ""].join("–")}` : null,
      q.default ? `pre-filled: ${q.default}` : null,
      q.required === false ? "optional" : null,
    ].filter(Boolean);

    const isOpen = state.logicOpen === id;
    // Right-to-left when everything shown is Arabic (AR, or a file with no English for this question).
    const isRtlRow = displayLines(q).every((line) => RTL_RE.test(line));

    return el("li", { class: `preview-item${isOpen ? " is-editing" : ""}${isRtlRow ? " is-rtl-row" : ""}` }, [
      el("span", { class: "preview-index", text: String(index + 1) }),
      el("div", { class: "preview-body" }, [
        ...buildTextLines(q),
        el("p", { class: "preview-meta", text: [sectionLabel(q), choiceSummary, ...extras, aiNote(q)].filter(Boolean).join(" · ") }),
        isSplit() ? buildFormSelect(id) : null,
        el("div", { class: "logic-badges", dataset: { logicBadges: id } }, logicBadges(id)),
      ]),
      el("div", { class: "preview-actions" }, actionButtons(isRtlRow, isOpen, id, index, count)),
      isOpen ? buildLogicEditor(q) : null,
    ]);
  }

  /** The row's 4 action icons - Remove/Up/Down/Skip-logic for Arabic rows
   * (reads right-to-left, so this order reads first-to-last), reversed for
   * English/mixed rows (which read left-to-right the other way). */
  function actionButtons(isRtlRow, isOpen, id, index, count) {
    const buttons = [
      el(
        "button",
        {
          type: "button",
          class: "btn-icon is-danger",
          title: "Remove",
          "aria-label": `Remove question ${index + 1}`,
          onClick: () => removeQuestion(id),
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
          disabled: index === count - 1,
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

  function buildFormHead(form, number, count) {
    return el("li", { class: "preview-form-head" }, [
      el("input", {
        class: "logic-control",
        type: "text",
        value: form.title,
        placeholder: `Form ${number} title`,
        "aria-label": `Title of form ${number}`,
        // Only the title and the "Form:" dropdowns change - no re-render, so the
        // page doesn't jump while (or after) the title is being edited.
        onInput: (event) => {
          form.title = event.target.value;
          form.title_ar = "";
          paintActionLabels();
          renameFormOptions(form, number);
        },
      }),
      el("span", {
        class: "badge badge-count",
        text: `${plural(count, "question")}${FORM_LANGUAGE_BADGE[form.language] ? ` · ${FORM_LANGUAGE_BADGE[form.language]}` : ""}`,
        title: form.title_ar || "",
      }),
    ]);
  }

  function renderSplitBar() {
    dom.btnMerge.hidden = !isSplit();
    dom.splitLabel.textContent = isSplit()
      ? `${plural(state.forms.length, "form")} - check which questions went where, then generate or submit`
      : "One form - or separate it if the file holds several questionnaires (e.g. women and men)";
  }

  /** The "Form: …" option of `form` in every question's dropdown, renamed in place. */
  function renameFormOptions(form, number) {
    dom.previewList.querySelectorAll(`.form-move option[value="${form.key}"]`).forEach((option) => {
      option.textContent = `Form: ${form.title || `Form ${number}`}`;
    });
  }

  function renderPreview() {
    // Rebuilding the list empties it for a moment, which would scroll the page
    // (and the list) back up - keep both where the person was.
    const pageScroll = window.scrollY;
    const listScroll = dom.previewList.scrollTop;
    renderBulkOtherSpecify();
    renderSplitBar();
    paintActionLabels();
    clear(dom.previewList);
    dom.previewCount.textContent = String(state.order.length);
    dom.previewCount.classList.toggle("is-zero", state.order.length === 0);
    const blocks = isSplit() ? state.forms.map((form) => ({ form, ids: idsOfForm(form.key) })) : [{ form: null, ids: state.order }];
    blocks.forEach(({ form, ids }, formIndex) => {
      if (form) dom.previewList.append(buildFormHead(form, formIndex + 1, ids.length));
      ids.forEach((id, index) => {
        const item = buildPreviewItem(id, index, ids.length);
        if (item) dom.previewList.append(item);
      });
    });
    dom.previewList.scrollTop = listScroll;
    if (window.scrollY !== pageScroll) window.scrollTo({ top: pageScroll });
  }

  /* -------- button labels: one form, or N forms -------- */

  const FORM_LANGUAGE_BADGE = { both: "EN + AR", en: "English", ar: "Arabic" };

  function formsPayload() {
    return state.forms.map((form, i) => {
      const ids = idsOfForm(form.key);
      const title = (state.language === "ar" && form.title_ar) || form.title.trim() || `Form ${i + 1}`;
      return { title, question_ids: ids, translations: translationsFor(ids) };
    });
  }

  const generateLabel = () => (isSplit() ? `Generate ${state.forms.length} XLSForms (ZIP)` : "Generate XLSForm");
  const submitLabel = () => (isSplit() ? `Submit ${state.forms.length} forms to KoboToolbox` : "Submit to KoboToolbox");

  function paintActionLabels() {
    if (state.isBusy) return;
    setButtonBusy(dom.btnGenerate, null, "", false, generateLabel());
    setButtonBusy(dom.btnSubmitKobo, null, "", false, submitLabel());
  }

  const previewLabel = () => (state.files.length > 1 ? `Preview ${state.files.length} files` : "Preview questions");

  function setButtonBusy(button, labelNode, busyText, isBusy, idleText) {
    clear(button);
    if (isBusy) {
      button.append(el("span", { class: "spinner" }), el("span", { text: busyText }));
    } else {
      const iconId = button === dom.btnPreview ? "i-clipboard" : button === dom.btnGenerate ? "i-download" : "i-external";
      button.append(icon(iconId), el("span", { text: idleText }));
    }
    button.disabled = isBusy;
  }

  async function runPreview() {
    if (state.isBusy || !state.files.length) return;
    state.isBusy = true;
    dom.btnGenerate.disabled = true;
    dom.btnSubmitKobo.disabled = true;
    setButtonBusy(dom.btnPreview, dom.btnPreviewLabel, state.files.length > 1 ? "Reading files…" : "Reading file…", true, previewLabel());
    showAlert(null);

    try {
      const form = new FormData();
      appendFiles(form);
      const res = await request("/api/pre-post/preview", { method: "POST", body: form });
      const data = await res.json();
      const incoming = data.questions || [];
      const incomingIds = new Set(incoming.map((q) => q.id));

      // Re-previewing (e.g. a language switch) keeps whatever reordering and
      // skip-logic edits are still valid, instead of throwing them away.
      const keptOrder = state.order.filter((id) => incomingIds.has(id));
      const keptIds = new Set(keptOrder);
      state.order = [...keptOrder, ...incoming.map((q) => q.id).filter((id) => !keptIds.has(id))];
      state.byId = new Map(incoming.map((q) => [q.id, q]));
      clearForms();
      state.translations = new Map();
      if (!state.languagePicked) setLanguage(data.language || "en");
      for (const id of [...state.logic.keys()]) {
        if (!state.byId.has(id)) state.logic.delete(id);
      }
      const files = data.files || [];
      if (files.length > 1) {
        // Several files: each starts as its own form, named after the file.
        applySplit(
          files
            .map((file, index) => ({ title: file.title, question_ids: incoming.filter((q) => q.file === index).map((q) => q.id) }))
            .filter((form) => form.question_ids.length)
        );
      }
      if (state.logicOpen && !state.byId.has(state.logicOpen)) state.logicOpen = null;

      renderPreview();
      dom.previewPanel.hidden = false;
      dom.actionPanel.hidden = false;
      // A language picked before reading the file: translate once this preview is done.
      if (state.languagePicked) window.setTimeout(translateMissing, 0);
      toast(
        "success",
        `${plural(state.order.length, "question")} found${files.length > 1 ? ` in ${plural(files.length, "file")} - one form each` : ""}`,
        state.languagePicked
          ? `Language: ${LANGUAGE_NAMES[state.language]}. ${missingLanguageNote() || "Review them below, then generate or submit."}`
          : `Language: ${LANGUAGE_NAMES[state.language]} (from the file) - change it with EN / AR / EN+AR, then generate or submit.`
      );
    } catch (error) {
      dom.previewPanel.hidden = true;
      dom.actionPanel.hidden = true;
      showAlert(error.message);
      toast("error", state.files.length > 1 ? "Could not read the files" : "Could not read that file", error.message);
    } finally {
      state.isBusy = false;
      setButtonBusy(dom.btnPreview, dom.btnPreviewLabel, "", false, previewLabel());
      dom.btnGenerate.disabled = false;
      dom.btnSubmitKobo.disabled = false;
    }
  }

  /* ============================== LANGUAGE ============================== */

  function setLanguage(language) {
    state.language = language;
    $$("button", dom.languageFilter).forEach((b) =>
      b.setAttribute("aria-pressed", String(b.dataset.lang === state.language))
    );
  }

  /** Warns when the chosen language isn't in the file - the form then
   * falls back to the side that is there, so nothing comes out blank. */
  function missingLanguageNote() {
    const questions = state.order.map((id) => state.byId.get(id)).filter(Boolean).map(view);
    const hasEn = questions.some((q) => q.text);
    const hasAr = questions.some((q) => q.text_ar);
    if (state.language !== "en" && !hasAr) return "This file has no Arabic text - the Arabic labels will repeat the English.";
    if (state.language !== "ar" && !hasEn) return "This file has no English text - the English labels will repeat the Arabic.";
    return "";
  }

  dom.languageFilter.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-lang]");
    if (!button) return;
    state.languagePicked = true;
    if (button.dataset.lang === state.language && button.getAttribute("aria-pressed") === "true") return;
    if (state.isBusy) return;
    setLanguage(button.dataset.lang);
    if (!state.order.length) return; // nothing previewed yet - the pick is used once a file is read
    renderPreview();
    translateMissing().then((translated) => {
      if (translated) return;
      const note = missingLanguageNote();
      toast(
        note ? "info" : "success",
        `Form language: ${LANGUAGE_NAMES[state.language]}`,
        note || "The preview and the generated form use this language."
      );
    });
  });

  /* ================== TRANSLATE THE MISSING LANGUAGE (AI) ================== */

  /** What the file is missing in the chosen language, as {en: [items], ar: [items]} -
   * one item per question ("q:<id>") and per section title ("s:<title>"). */
  function missingItems() {
    const targets = state.language === "both" ? ["en", "ar"] : [state.language];
    const wanted = { en: [], ar: [] };
    const sections = { en: new Set(), ar: new Set() };
    state.order.forEach((id) => {
      const raw = state.byId.get(id);
      if (!raw) return;
      const q = view(raw);
      targets.forEach((target) => {
        const [from, to] = target === "ar" ? ["", "_ar"] : ["_ar", ""];
        const text = q[`text${to}`] ? "" : q[`text${from}`];
        const choices = (q[`choices${to}`] || []).length ? [] : q[`choices${from}`] || [];
        if (text || choices.length) wanted[target].push({ key: `q:${id}`, text, choices });
        const source = target === "ar" ? q.indicator : q.indicator_ar;
        const present = target === "ar" ? q.indicator_ar : q.indicator;
        if (source && !present) sections[target].add(source);
      });
    });
    targets.forEach((target) =>
      sections[target].forEach((title) => wanted[target].push({ key: `s:${title}`, text: title, choices: [] }))
    );
    return wanted;
  }

  /** Asks the AI for whatever is missing, fills it in, and redraws. Resolves
   * to true when there was something to translate (it reports that itself). */
  async function translateMissing() {
    const wanted = missingItems();
    const total = wanted.en.length + wanted.ar.length;
    if (!total || state.isBusy) return false;
    state.isBusy = true;
    const buttons = [dom.btnPreview, dom.btnGenerate, dom.btnSubmitKobo, dom.btnSplit, ...$$("button", dom.languageFilter)];
    buttons.forEach((b) => (b.disabled = true));
    const into = wanted.ar.length && wanted.en.length ? "English and Arabic" : wanted.ar.length ? "Arabic" : "English";
    toast("info", `Translating into ${into} with AI…`, `${total} questions and titles - this can take a minute or two.`);
    let failed = 0;
    let done = 0;
    try {
      for (const target of ["ar", "en"]) {
        if (!wanted[target].length) continue;
        const res = await request("/api/pre-post/translate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ target, items: wanted[target] }),
        });
        const data = await res.json();
        failed += data.failed || 0;
        const side = target === "ar" ? "_ar" : "";
        Object.entries(data.items || {}).forEach(([key, result]) => {
          done += 1;
          if (key.startsWith("s:")) {
            state.aiSections.set(key.slice(2), result.text);
            return;
          }
          const id = key.slice(2);
          const entry = { ...(state.ai.get(id) || {}) };
          if (result.text) entry[`text${side}`] = result.text;
          if ((result.choices || []).length) entry[`choices${side}`] = result.choices;
          state.ai.set(id, entry);
        });
      }
      renderPreview();
      toast(
        failed ? "info" : "success",
        `Translated into ${into}`,
        failed
          ? `${plural(done, "item")} translated. ${plural(failed, "item")} could not be and stay in the file's language - click the language button again to retry.`
          : `${plural(done, "item")} translated by AI. Check them in the preview before generating.`
      );
    } catch (error) {
      toast("error", "Could not translate", error.message);
    } finally {
      state.isBusy = false;
      buttons.forEach((b) => (b.disabled = false));
      setButtonBusy(dom.btnPreview, dom.btnPreviewLabel, "", false, previewLabel());
    }
    return true;
  }

  /** The AI's translations for these questions, for the backend to fill the
   * same gaps when it builds the form - {id: {text_ar, choices_ar, indicator_ar, ...}}. */
  function filledFor(ids) {
    const filled = {};
    ids.forEach((id) => {
      const q = state.byId.get(id);
      if (!q) return;
      const entry = { ...(state.ai.get(id) || {}) };
      const v = view(q);
      if (!q.indicator && v.indicator) entry.indicator = v.indicator;
      if (!q.indicator_ar && v.indicator_ar) entry.indicator_ar = v.indicator_ar;
      if (Object.keys(entry).length) filled[id] = entry;
    });
    return filled;
  }

  dom.btnPreview.addEventListener("click", runPreview);

  /* ======================= SEPARATE FORMS (AI) ======================= */

  async function runSplit() {
    if (state.isBusy || !state.files.length) return;
    state.isBusy = true;
    [dom.btnPreview, dom.btnGenerate, dom.btnSubmitKobo, dom.btnMerge].forEach((b) => (b.disabled = true));
    clear(dom.btnSplit);
    dom.btnSplit.append(el("span", { class: "spinner" }), el("span", { text: "Analysing with AI… (up to a minute)" }));
    dom.btnSplit.disabled = true;

    try {
      const form = new FormData();
      appendFiles(form);
      const res = await request("/api/pre-post/split", { method: "POST", body: form });
      const data = await res.json();
      const forms = (data.forms || []).filter((f) => (f.question_ids || []).length);
      (data.notes || []).forEach((note) => toast("info", "English and Arabic not paired", note));
      if (forms.length < 2) {
        const paired = forms.length ? applyTranslations(forms[0].translations) : 0;
        renderPreview();
        toast(
          "info",
          "One questionnaire found",
          paired
            ? `The English and Arabic versions were combined into one bilingual form (${plural(paired, "question")} paired).`
            : `${data.model || "The model"} didn't find separate groups (like women and girls, or pre and post) in this file.`
        );
        return;
      }
      applySplit(forms);
      state.logicOpen = null;
      renderPreview();
      const bilingual = state.forms.filter((f) => f.language === "both").length;
      toast(
        "success",
        `Separated into ${plural(state.forms.length, "form")}`,
        state.forms.map((f) => f.title).join(" · ") +
          (bilingual ? ` - ${plural(bilingual, "form")} with English and Arabic paired.` : "")
      );
    } catch (error) {
      toast("error", "Could not separate the forms", error.message);
    } finally {
      state.isBusy = false;
      [dom.btnPreview, dom.btnGenerate, dom.btnSubmitKobo, dom.btnMerge].forEach((b) => (b.disabled = false));
      clear(dom.btnSplit);
      dom.btnSplit.append(icon("i-sparkle"), el("span", { text: isSplit() ? "Separate again" : "Separate forms with AI" }));
      dom.btnSplit.disabled = false;
      paintActionLabels();
    }
  }

  dom.btnSplit.addEventListener("click", runSplit);
  dom.btnMerge.addEventListener("click", () => {
    clearForms();
    renderPreview();
    clear(dom.btnSplit);
    dom.btnSplit.append(icon("i-sparkle"), el("span", { text: "Separate forms with AI" }));
    toast("info", "Merged into one form", `${plural(state.order.length, "question")} in a single form again.`);
  });
  if (dom.bulkOtherSpecify) {
    $(".logic-switch", dom.bulkOtherSpecify).addEventListener("click", toggleOtherSpecifyForAll);
  }

  /* ========================= GENERATE / SUBMIT ========================= */

  function triggerDownload(url, filename) {
    const link = el("a", { href: url, download: filename });
    document.body.append(link);
    link.click();
    link.remove();
  }

  function appendEdits(form) {
    form.append("order", JSON.stringify(state.order));
    form.append("logic", JSON.stringify(logicPayload()));
    form.append("language", state.language);
    form.append("translations", JSON.stringify(translationsFor(state.order)));
    form.append("filled", JSON.stringify(filledFor(state.order)));
  }

  async function runGenerate() {
    if (state.isBusy || !state.files.length) return;
    state.isBusy = true;
    dom.btnPreview.disabled = true;
    dom.btnSubmitKobo.disabled = true;
    const split = isSplit();
    setButtonBusy(dom.btnGenerate, dom.btnGenerateLabel, "Generating…", true, generateLabel());

    try {
      const form = new FormData();
      appendFiles(form);
      appendEdits(form);
      if (split) form.append("forms", JSON.stringify(formsPayload()));
      const res = await request(split ? "/api/pre-post/generate-xlsforms" : "/api/pre-post/generate-xlsform", {
        method: "POST",
        body: form,
      });
      const blob = await res.blob();
      const disposition = res.headers.get("Content-Disposition") || "";
      const match = disposition.match(/filename="?([^";]+)"?/i);
      const filename = match ? match[1] : split ? "xlsforms.zip" : "xlsform.xlsx";

      const url = URL.createObjectURL(blob);
      triggerDownload(url, filename);
      // outlives the toast (which pauses while hovered) by a wide margin, so
      // "Download again" still has something to hand back.
      window.setTimeout(() => URL.revokeObjectURL(url), 60000);

      toast(
        "success",
        split ? `${state.forms.length} XLSForms generated` : "XLSForm generated",
        split
          ? `${filename} · one XLSForm per form (${state.forms.map((f) => f.title).join(", ")}) · ${LANGUAGE_NAMES[state.language]}.`
          : `${filename} · ${plural(state.order.length, "question")} · ${LANGUAGE_NAMES[state.language]} · not saved anywhere.`,
        { label: "Download again", iconId: "i-download", onClick: () => triggerDownload(url, filename) }
      );
    } catch (error) {
      toast("error", "Could not generate the XLSForm", error.message);
    } finally {
      state.isBusy = false;
      dom.btnPreview.disabled = false;
      dom.btnSubmitKobo.disabled = false;
      setButtonBusy(dom.btnGenerate, dom.btnGenerateLabel, "", false, generateLabel());
    }
  }

  async function runSubmitKobo() {
    if (state.isBusy || !state.files.length) return;
    state.isBusy = true;
    dom.btnPreview.disabled = true;
    dom.btnGenerate.disabled = true;
    const split = isSplit();
    setButtonBusy(dom.btnSubmitKobo, dom.btnSubmitKoboLabel, split ? `Submitting ${state.forms.length} forms…` : "Submitting…", true, submitLabel());

    try {
      const form = new FormData();
      appendFiles(form);
      appendEdits(form);
      if (split) {
        form.append("forms", JSON.stringify(formsPayload()));
        const res = await request("/api/pre-post/submit-kobo-forms", { method: "POST", body: form });
        const { results } = await res.json();
        results.forEach((r) => {
          if (r.error) toast("error", `Could not submit "${r.title}"`, r.error);
          else toast("success", `Submitted "${r.title}"`, "New draft project in KoboToolbox.", { label: "Open in KoboToolbox", iconId: "i-external", href: r.url });
        });
        return;
      }
      const res = await request("/api/pre-post/submit-kobo", { method: "POST", body: form });
      const data = await res.json();

      toast(
        "success",
        "Submitted to KoboToolbox",
        `${plural(state.order.length, "question")} in ${LANGUAGE_NAMES[state.language]} submitted as a new draft project - not saved anywhere else.`,
        data && data.url ? { label: "Open in KoboToolbox", iconId: "i-external", href: data.url } : null
      );
    } catch (error) {
      toast("error", "Could not submit to KoboToolbox", error.message,
        error.status === 409 ? { label: "Link Kobo account", iconId: "i-external", href: "kobo-account.html" } : null);
    } finally {
      state.isBusy = false;
      dom.btnPreview.disabled = false;
      dom.btnGenerate.disabled = false;
      setButtonBusy(dom.btnSubmitKobo, dom.btnSubmitKoboLabel, "", false, submitLabel());
    }
  }

  dom.btnGenerate.addEventListener("click", runGenerate);
  dom.btnSubmitKobo.addEventListener("click", runSubmitKobo);
})();
