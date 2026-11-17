"""KoboToolbox API connection, shared by every feature that talks to Kobo:

- submit_xlsform(): submits a generated XLSForm straight into the user's
  KoboToolbox account as a new draft project, instead of just downloading
  the .xlsx. KoboToolbox's "imports" API creates a Library block (not a
  project) unless the upload targets an existing asset via `destination` -
  so this creates an empty "survey" asset first, then imports the XLSForm
  into it. KoboToolbox renames that asset to the form's own title as part
  of the import.
- list_questionnaires() / get_form_questions() / get_submissions(): read
  back a deployed form's structure and submitted answers, used by the
  Scoring Calculation page to pull in real Kobo data.
"""

import os
import re
import time

import requests

from .config import env  # also loads backend/.env

BASE_URL = env("KOBO_SERVER", "https://eu.kobotoolbox.org").rstrip("/")
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_POLL_INTERVAL_SECONDS = 1
_POLL_MAX_ATTEMPTS = 20


class KoboError(Exception):
    """Raised when KoboToolbox rejects the token/upload, or the import fails or times out."""


def _headers() -> dict:
    token = os.environ.get("KOBO_TOKEN")
    if not token:
        raise KoboError("KOBO_TOKEN is not set - add it to backend/.env (see backend/.env.example).")
    return {"Authorization": f"Token {token}"}


def _create_empty_project(name: str) -> str:
    """Creates an empty "survey" asset (a project, not a Library item) and
    returns its API url, used as the import destination below."""
    response = requests.post(
        f"{BASE_URL}/api/v2/assets/",
        headers=_headers(),
        json={"asset_type": "survey", "name": name},
        timeout=15,
    )
    if response.status_code != 201:
        raise KoboError(f"KoboToolbox rejected the project creation (HTTP {response.status_code}): {response.text[:300]}")
    return response.json()["url"]


def submit_xlsform(xlsx_bytes: bytes, filename: str) -> dict:
    """Uploads `xlsx_bytes` as a new KoboToolbox project and waits for the
    import to finish. Returns {"asset_uid": ..., "url": <KoboToolbox web
    link>}. Raises KoboError (with KoboToolbox's own message) on failure."""
    destination = _create_empty_project(filename)

    files = {"file": (filename, xlsx_bytes, _XLSX_MEDIA_TYPE)}
    response = requests.post(
        f"{BASE_URL}/api/v2/imports/",
        headers=_headers(),
        files=files,
        data={"destination": destination},
        timeout=30,
    )
    if response.status_code != 201:
        raise KoboError(f"KoboToolbox rejected the upload (HTTP {response.status_code}): {response.text[:300]}")

    status_url = response.json()["url"]

    for _ in range(_POLL_MAX_ATTEMPTS):
        status_response = requests.get(status_url, headers=_headers(), timeout=15)
        status_response.raise_for_status()
        data = status_response.json()
        status = data.get("status")

        if status == "complete":
            updated = data.get("messages", {}).get("updated") or []
            if not updated:
                raise KoboError("KoboToolbox finished the import but reported no updated project.")
            asset_uid = updated[0]["uid"]
            return {"asset_uid": asset_uid, "url": f"{BASE_URL}/#/forms/{asset_uid}/landing"}

        if status == "error":
            raise KoboError(f"KoboToolbox could not import the form: {data.get('messages', {}).get('error')}")

        time.sleep(_POLL_INTERVAL_SECONDS)

    raise KoboError("Timed out waiting for KoboToolbox to finish importing the form.")


_USERNAME = re.compile(r"^[\w.@+-]+$")


def share_asset(asset_uid: str, username: str) -> None:
    """Gives another KoboToolbox user "Edit form" rights (change_asset) on a
    project - Kobo grants "View form" along with it. The project's owner (the
    KOBO_TOKEN account) can always edit it, so sharing is only needed when
    someone else should edit too."""
    username = (username or "").strip().lstrip("@")
    if not _USERNAME.match(username):
        raise KoboError(f'"{username}" is not a valid KoboToolbox username.')
    response = requests.post(
        f"{BASE_URL}/api/v2/assets/{asset_uid}/permission-assignments/",
        headers=_headers(),
        json={
            "user": f"{BASE_URL}/api/v2/users/{username}/",
            "permission": f"{BASE_URL}/api/v2/permissions/change_asset/",
        },
        timeout=15,
    )
    if response.status_code not in (200, 201):
        raise KoboError(f'Could not give "{username}" edit access (HTTP {response.status_code}): {response.text[:300]}')


# Survey rows that aren't answerable questions - skipped when reading a
# form's structure (metadata, note text, and group/repeat markers).
_SKIP_TYPES = {
    "start", "end", "today", "deviceid", "note",
    "begin_group", "end_group", "begin_repeat", "end_repeat",
    "calculate", "hidden",
}


def list_questionnaires() -> list:
    """Every deployed KoboToolbox project the token can see, newest first -
    for the Scoring Calculation page's questionnaire picker."""
    response = requests.get(f"{BASE_URL}/api/v2/assets/?ordering=-date_created", headers=_headers(), timeout=15)
    if response.status_code != 200:
        raise KoboError(f"Could not list KoboToolbox projects (HTTP {response.status_code}): {response.text[:300]}")
    return [
        {
            "uid": a["uid"],
            "name": a["name"],
            "submission_count": a.get("deployment__submission_count") or 0,
            "deployed": bool(a.get("has_deployment")),
        }
        for a in response.json().get("results", [])
        if a.get("asset_type") == "survey"
    ]


def _question_label(row: dict) -> str:
    label = row.get("label")
    if isinstance(label, list):
        label = next((l for l in label if l), None)
    return label or row.get("name") or ""


def _choice_label(choice: dict) -> str:
    label = choice.get("label")
    if isinstance(label, list):
        label = next((l for l in label if l), None)
    return label or choice.get("name") or ""


def _all_labels(item: dict) -> list:
    """Every translation of a question's / choice's label (Kobo keeps one
    per form language), so a scoring file in any of them can match."""
    label = item.get("label")
    labels = label if isinstance(label, list) else [label]
    return [l for l in labels if l]


def _build_choice_translations(content: dict) -> dict:
    """{list_name: {choice name: [label in every language]}}."""
    translations: dict = {}
    for choice in content.get("choices", []) or []:
        if choice.get("list_name") and choice.get("name") is not None:
            translations.setdefault(choice["list_name"], {})[str(choice["name"])] = _all_labels(choice)
    return translations


def _build_choice_lists(content: dict) -> dict:
    """Kobo submissions store select_one/select_multiple answers as the
    choice's internal `name` (e.g. "elderly"), never its human-readable
    label ("Elderly people") - and a select_multiple answer is a single
    space-separated string of every selected name, with no separator the
    scoring reference could match against. Returns {list_name: {choice
    name: label}} so callers can translate raw submitted values back to
    the labels the scoring reference is written in terms of."""
    choice_lists: dict = {}
    for choice in content.get("choices", []) or []:
        list_name = choice.get("list_name")
        name = choice.get("name")
        if not list_name or name is None:
            continue
        choice_lists.setdefault(list_name, {})[str(name)] = _choice_label(choice)
    return choice_lists


def get_form_questions(asset_uid: str) -> list:
    """The answerable questions in a deployed form's current version, in
    form order: [{"name", "label", "type", "choices"}, ...]. `name` is
    what submissions are keyed by. `type` is "select_one"/"select_multiple"
    (or None for every other question type), and `choices` is that
    question's {choice name: label} map (empty for non-select types) -
    both needed to translate raw select answers back to labels before
    matching them against the scoring reference."""
    response = requests.get(f"{BASE_URL}/api/v2/assets/{asset_uid}/", headers=_headers(), timeout=15)
    if response.status_code != 200:
        raise KoboError(f"Could not load the form (HTTP {response.status_code}): {response.text[:300]}")
    content = response.json().get("content", {})
    survey = content.get("survey", [])
    choice_lists = _build_choice_lists(content)
    choice_translations = _build_choice_translations(content)

    questions = []
    for row in survey:
        if not row.get("name") or row.get("type") in _SKIP_TYPES:
            continue

        raw_type = row.get("type") or ""
        list_name = row.get("select_from_list_name")
        base_type = raw_type
        if not list_name and " " in raw_type:
            base_type, _, list_name = raw_type.partition(" ")
        question_type = base_type if base_type in ("select_one", "select_multiple") else None

        questions.append({
            "name": row["name"],
            "label": _question_label(row),
            "type": question_type,
            "choices": choice_lists.get(list_name, {}) if question_type else {},
            "labels": _all_labels(row),
            "choice_labels": choice_translations.get(list_name, {}) if question_type else {},
        })
    return questions


def get_submissions(asset_uid: str) -> list:
    """Every submitted response to a deployed form, as raw Kobo JSON
    objects (one dict per respondent, keyed by question name)."""
    response = requests.get(f"{BASE_URL}/api/v2/assets/{asset_uid}/data/", headers=_headers(), timeout=30)
    if response.status_code != 200:
        raise KoboError(f"Could not load submissions (HTTP {response.status_code}): {response.text[:300]}")
    return response.json().get("results", [])
