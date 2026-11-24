"""Kobo Export: turns one or more KoboToolbox form links (draft or deployed,
or public Enketo web-form links) into bilingual XLSForms - one .xlsx per form
with label::English (en) / label::Arabic (ar) columns side by side - either
zipped for download, or imported straight into the KOBO_TOKEN account as
draft projects (optionally shared with edit rights to another Kobo user).

The files hold only the standard survey / choices / settings sheets, so
KoboToolbox can deploy them AND open them in the form builder. Extra sheets
(merged title banners, readable tables) and Kobo's internal keys
(kobo--lock_all, kobo--locking-profile, $kuid...) are kept out: the form
builder stores whatever it imports, and those are what made imported forms
deploy fine but refuse to open for editing. Styling is colour, widths,
banding and group indentation only.
"""

from __future__ import annotations

import re
import zipfile
from io import BytesIO

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from . import enketo_form
from . import excel_style as xs
from . import kobo
from .kobo import BASE_URL, KoboError, _headers
from .xlsform_export import XLSFormValidationError, choice_list_errors, prune_cascade_columns

# XLSForm sheets: row colours on the survey sheet, by question kind.
_GROUP_FILL = "FFDBEAFE"  # begin/end group - blue
_REPEAT_FILL = "FFEDE9FE"  # begin/end repeat - purple
_NOTE_FILL = xs.TINT_AMBER  # notes - amber
_SELECT_FILL = xs.TINT_GREEN  # select_one / select_multiple - green
_CALC_FILL = "FFFCE7F3"  # calculate / hidden - pink
_META_FILL = "FFF1F5F9"  # start/end/today/deviceid... - gray
_META_TYPES = {"start", "end", "today", "deviceid", "username", "phonenumber", "simserial", "subscriberid", "audit"}

# Preferred XLSForm column order; anything else the form uses is appended after.
_SURVEY_ORDER = [
    "type", "name", "label", "hint", "required", "required_message", "relevant",
    "constraint", "constraint_message", "appearance", "calculation", "default",
    "choice_filter", "parameters", "repeat_count", "read_only", "media::image",
    "media::audio", "media::video",
]
_CHOICES_ORDER = ["list_name", "name", "label"]
_SETTINGS_ORDER = ["form_title", "form_id", "version", "default_language", "style"]
_XLSFORM_WIDTHS = {
    "type": 26, "name": 24, "label": 50, "hint": 36, "required": 11,
    "relevant": 32, "constraint": 28, "constraint_message": 30, "appearance": 18,
    "calculation": 32, "list_name": 22,
}

_ARABIC = re.compile(r"[\u0600-\u06FF]")
_UID_PATTERNS = [r"/forms/([A-Za-z0-9]{10,})", r"/assets/([A-Za-z0-9]{10,})", r"^([A-Za-z0-9]{10,})$"]


def extract_asset_uid(link: str) -> str:
    link = (link or "").strip()
    for pattern in _UID_PATTERNS:
        match = re.search(pattern, link)
        if match:
            return match.group(1)
    raise KoboError("That doesn't look like a form link (expected https://enketo.../x/<id> or .../#/forms/<id>/...).")


def fetch_asset(asset_uid: str) -> dict:
    response = requests.get(f"{BASE_URL}/api/v2/assets/{asset_uid}/", headers=_headers(kobo.server_account()), timeout=20)
    if response.status_code == 404:
        raise KoboError("Form not found - check the link, and that it belongs to the account in KOBO_TOKEN.")
    if response.status_code != 200:
        raise KoboError(f"Could not load the form (HTTP {response.status_code}): {response.text[:300]}")
    return response.json()


def _pick(value, index: int) -> str:
    """One language's text from a Kobo translated field (a list, one entry
    per language), falling back to another language rather than a blank."""
    if isinstance(value, list):
        if index < len(value) and value[index]:
            return str(value[index]).strip()
        return next((str(v).strip() for v in value if v), "")
    return str(value).strip() if value else ""


# ---- XLSForm sheets (survey / choices / settings) -------------------------

def _translation_suffixes(content: dict) -> list:
    """One column suffix per form language: "" for an untranslated form,
    "::English (en)" etc. otherwise. The form builder won't edit a form that
    mixes an unnamed language with named ones, so a nameless one is named
    after its script: Arabic text -> "Arabic (ar)", anything else -> "English (en)"."""
    translations = list(content.get("translations") or [None])
    if len(translations) == 1 and not translations[0]:
        return [""]
    taken = {t for t in translations if t}
    for i, translation in enumerate(translations):
        if translation:
            continue
        sample = " ".join(
            str(row["label"][i]) for row in content.get("survey") or []
            if isinstance(row.get("label"), list) and i < len(row["label"]) and row["label"][i]
        )
        name = "Arabic (ar)" if _ARABIC.search(sample) else "English (en)"
        translations[i] = name if name not in taken else f"Language {i + 1}"
        taken.add(translations[i])
    return [f"::{t}" for t in translations]


def _is_internal(key: str) -> bool:
    """Kobo-only keys that must not travel in an XLSForm: $kuid, $autoname,
    kobo--lock_all, kobo--locking-profile... (lock keys block editing)."""
    return key.startswith("$") or key.startswith("kobo--")


def _flatten_rows(rows: list, content: dict, *, survey: bool) -> list:
    """Kobo's JSON rows -> flat {xlsform column: value} dicts. Translated
    fields (label, hint, ...) come back as lists, one entry per language,
    and become one label::<lang> column each. A text missing in one language
    borrows another's, so no question shows up blank in Kobo."""
    suffixes = _translation_suffixes(content)
    translated = set(content.get("translated") or ["label", "hint"])
    flat_rows = []
    for row in rows:
        out = {}
        # Kobo keeps auto-generated names only under $autoname / $autovalue.
        auto_name = row.get("$autoname") or row.get("$autovalue")
        if auto_name and not row.get("name"):
            out["name"] = auto_name
        for key, value in row.items():
            if _is_internal(key) or key == "select_from_list_name":
                continue
            if key in translated and isinstance(value, list):
                if any(value):
                    for index, suffix in enumerate(suffixes):
                        out[f"{key}{suffix}"] = _pick(value, index)
                continue
            if isinstance(value, bool):
                value = "true" if value else ("false" if key == "required" else None)
            if isinstance(value, (list, dict)):
                value = str(value)
            if value not in (None, ""):
                out[key] = value
        if survey and row.get("select_from_list_name"):
            out["type"] = f"{row.get('type')} {row['select_from_list_name']}"
        flat_rows.append(out)
    return flat_rows


def _ordered_columns(rows: list, order: list) -> list:
    present = []
    for row in rows:
        for key in row:
            if key not in present:
                present.append(key)

    def rank(col):
        base = col.split("::", 1)[0]
        # Ties (one column per language) keep the form's own language order.
        if col in order:
            return (order.index(col), present.index(col))
        if base in order:
            return (order.index(base), present.index(col))
        return (len(order), present.index(col))

    return sorted(present, key=rank)


def _write_table(ws: Worksheet, columns: list, rows: list) -> None:
    for c, col in enumerate(columns, start=1):
        ws.cell(row=1, column=c, value=col)
    for r, row in enumerate(rows, start=2):
        for c, col in enumerate(columns, start=1):
            cell = ws.cell(row=r, column=c, value=xs.clean_value(row.get(col)))
            cell.font = xs.body_font(size=10)
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = xs.THIN_BORDER

    last_col = max(len(columns), 1)
    xs.style_header_row(ws, 1, last_col, height=24)
    for c in range(1, last_col + 1):
        ws.cell(row=1, column=c).border = xs.THIN_BORDER
    for c, col in enumerate(columns, start=1):
        base = col.split("::", 1)[0]
        ws.column_dimensions[get_column_letter(c)].width = _XLSFORM_WIDTHS.get(base, 18)
    ws.freeze_panes = "C2" if len(columns) > 2 else "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(last_col)}{len(rows) + 1}"
    ws.sheet_view.zoomScale = 110


def _row_fill(type_value: str):
    base = (type_value or "").split(" ", 1)[0]
    if base in ("begin_group", "end_group", "begin group", "end group"):
        return _GROUP_FILL, True
    if base in ("begin_repeat", "end_repeat"):
        return _REPEAT_FILL, True
    if base == "note":
        return _NOTE_FILL, False
    if base in ("select_one", "select_multiple", "select_one_from_file", "select_multiple_from_file", "rank"):
        return _SELECT_FILL, False
    if base in ("calculate", "hidden"):
        return _CALC_FILL, False
    if base in _META_TYPES:
        return _META_FILL, False
    return None, False


def _style_survey(ws: Worksheet, columns: list, rows: list) -> None:
    label_cols = [i for i, c in enumerate(columns, start=1) if c.split("::", 1)[0] == "label"]
    depth = 0
    for r, row in enumerate(rows, start=2):
        type_value = str(row.get("type") or "")
        base = type_value.split(" ", 1)[0]
        if base in ("end_group", "end_repeat"):
            depth = max(depth - 1, 0)

        color, bold = _row_fill(type_value)
        for c in range(1, len(columns) + 1):
            cell = ws.cell(row=r, column=c)
            if color:
                cell.fill = xs.fill(color)
            if bold:
                cell.font = xs.body_font(size=10, bold=True, color=xs.NAVY_DARK)
        # Visual nesting only - indentation is formatting, not cell text.
        for c in label_cols + [2]:
            cell = ws.cell(row=r, column=c)
            cell.alignment = Alignment(vertical="top", wrap_text=True, indent=min(depth * 2, 15))
        ws.cell(row=r, column=1).font = Font(name=xs.FONT_NAME, size=10, bold=True, color=xs.NAVY)

        if base in ("begin_group", "begin_repeat"):
            depth += 1
        label = next((str(row.get(columns[c - 1]) or "") for c in label_cols), "")
        ws.row_dimensions[r].height = xs.estimate_wrapped_height(label, 50, line_height_pt=14, max_lines=6)


def _style_choices(ws: Worksheet, columns: list, rows: list) -> None:
    """Alternates a soft tint per choice list, so each list reads as one block."""
    shade = False
    previous = None
    for r, row in enumerate(rows, start=2):
        list_name = row.get("list_name")
        if list_name != previous:
            shade = not shade
            previous = list_name
            ws.cell(row=r, column=1).font = xs.body_font(size=10, bold=True, color=xs.NAVY)
        if shade:
            for c in range(1, len(columns) + 1):
                ws.cell(row=r, column=c).fill = xs.fill(xs.TINT_BLUE)


def build_xlsform(asset: dict) -> bytes:
    """A deployable, form-builder-editable XLSForm with every form language
    (English and Arabic) side by side: survey, choices and settings only.

    Cascading choice lists keep only the parent column their choice_filter
    reads (see prune_cascade_columns); raises XLSFormValidationError if a
    list still has two parent columns or a choice name has spaces, since
    KoboToolbox's form builder can't load either."""
    content = asset.get("content") or {}
    survey_rows = _flatten_rows(content.get("survey") or [], content, survey=True)
    choice_rows = prune_cascade_columns(survey_rows, _flatten_rows(content.get("choices") or [], content, survey=False))
    errors = choice_list_errors(choice_rows)
    if errors:
        raise XLSFormValidationError(errors)

    settings = {k: v for k, v in (content.get("settings") or {}).items() if v not in (None, "") and not _is_internal(k)}
    settings.setdefault("form_title", asset.get("name") or "Form")
    languages = [suffix[2:] for suffix in _translation_suffixes(content) if suffix]
    if languages and settings.get("default_language") not in languages:
        settings["default_language"] = languages[0]
    elif not languages:
        settings.pop("default_language", None)
    settings_rows = [{k: (str(v) if isinstance(v, (list, dict)) else v) for k, v in settings.items()}]

    wb = Workbook()
    ws_survey = wb.active
    ws_survey.title = "survey"
    survey_cols = _ordered_columns(survey_rows, _SURVEY_ORDER)
    _write_table(ws_survey, survey_cols, survey_rows)
    _style_survey(ws_survey, survey_cols, survey_rows)

    ws_choices = wb.create_sheet("choices")
    choice_cols = _ordered_columns(choice_rows, _CHOICES_ORDER) or _CHOICES_ORDER
    _write_table(ws_choices, choice_cols, choice_rows)
    _style_choices(ws_choices, choice_cols, choice_rows)

    ws_settings = wb.create_sheet("settings")
    settings_cols = _ordered_columns(settings_rows, _SETTINGS_ORDER)
    _write_table(ws_settings, settings_cols, settings_rows)
    for c in range(1, len(settings_cols) + 1):
        ws_settings.column_dimensions[get_column_letter(c)].width = 28
    ws_settings.freeze_panes = "A2"

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def fetch_from_link(link: str) -> dict:
    if enketo_form.parse_link(link):
        return enketo_form.fetch_asset(link)  # public web-form link: no Kobo account needed
    return fetch_asset(extract_asset_uid(link))


def _safe_name(name: str, fallback: str = "kobo-form") -> str:
    safe = re.sub(r"[^\w\- ]+", "", name or "").strip().replace(" ", "_")
    return (safe or fallback)[:60]


def _clean_links(links: list) -> list:
    links = list(dict.fromkeys(link.strip() for link in links if link and link.strip()))
    if not links:
        raise KoboError("Paste at least one form link.")
    return links


def export_links(links: list) -> tuple[bytes, str, list]:
    """Every link -> one bilingual .xlsx in a ZIP. Returns (zip bytes, filename,
    [(link, error)] for links that failed); raises KoboError only when none worked."""
    buffer = BytesIO()
    failures, names = [], []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for link in _clean_links(links):
            try:
                asset = fetch_from_link(link)
                data = build_xlsform(asset)
            except (KoboError, XLSFormValidationError) as error:
                failures.append((link, str(error)))
                continue
            base = name = _safe_name(asset.get("name"))
            n = 2
            while name in names:  # two links to forms with the same name
                name, n = f"{base}_{n}", n + 1
            names.append(name)
            zf.writestr(f"{name}.xlsx", data)
        if not names:
            raise KoboError(" | ".join(f"{link}: {error}" for link, error in failures))
        if failures:
            zf.writestr("errors.txt", "\n".join(f"{link}\n  {error}\n" for link, error in failures))

    filename = f"{names[0]}.zip" if len(names) == 1 else f"kobo-forms-{len(names)}.zip"
    return buffer.getvalue(), filename, failures


def import_links(links: list, share_with: str = "") -> list:
    """Every link -> a new draft project in the KOBO_TOKEN account, which
    opens straight in the form builder for editing. With `share_with` (a
    KoboToolbox username) that user also gets edit rights to it. Returns one
    {"link", "name", "url", "asset_uid", "share_error"?} or {"link", "error"}
    per link."""
    results = []
    for link in _clean_links(links):
        try:
            asset = fetch_from_link(link)
            name = asset.get("name") or "Form"
            created = kobo.submit_xlsform(kobo.server_account(), build_xlsform(asset), f"{_safe_name(name)}.xlsx")
        except (KoboError, XLSFormValidationError) as error:
            results.append({"link": link, "error": str(error)})
            continue
        result = {"link": link, "name": name, **created}
        if share_with:
            try:
                kobo.share_asset(created["asset_uid"], share_with)
            except KoboError as error:
                result["share_error"] = str(error)
        results.append(result)
    return results
