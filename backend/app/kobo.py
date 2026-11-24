"""KoboToolbox API connection, shared by every feature that talks to Kobo:

- submit_xlsform(): submits a generated XLSForm straight into a
  KoboToolbox account as a new draft project, instead of just downloading
  the .xlsx. KoboToolbox's "imports" API creates a Library block (not a
  project) unless the upload targets an existing asset via `destination` -
  so this creates an empty "survey" asset first, then imports the XLSForm
  into it. KoboToolbox renames that asset to the form's own title as part
  of the import.

Every call says whose account it is for (Account): on the website, the one
the signed-in person linked (kobo_accounts.py).
"""

import os
import re
import time
from dataclasses import dataclass, field

import requests

from .config import env  # also loads backend/.env

BASE_URL = env("KOBO_SERVER", "https://eu.kobotoolbox.org").rstrip("/")
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_POLL_INTERVAL_SECONDS = 1
_POLL_MAX_ATTEMPTS = 20
_UNREACHABLE = "KoboToolbox can't be reached right now - try again in a moment."

# The servers people can link an account on. A fixed list: the API key is
# sent there, so it is never an address someone typed.
SERVERS = {
    "https://eu.kobotoolbox.org": "European Union server (eu.kobotoolbox.org)",
    "https://kf.kobotoolbox.org": "Global server (kf.kobotoolbox.org)",
}
SERVERS.setdefault(BASE_URL, BASE_URL.split("://")[-1])


@dataclass(frozen=True)
class Account:
    server: str
    token: str = field(repr=False)


class KoboError(Exception):
    """Raised when KoboToolbox rejects the token/upload, or the import fails or times out."""


def server_account() -> Account:
    """The KOBO_TOKEN account - only for kobo_form_export's scripts; the
    website always uses the signed-in person's own account."""
    token = os.environ.get("KOBO_TOKEN")
    if not token:
        raise KoboError("KOBO_TOKEN is not set - add it to backend/.env (see backend/.env.example).")
    return Account(BASE_URL, token)


def _headers(account: Account) -> dict:
    return {"Authorization": f"Token {account.token}"}


def account_username(account: Account) -> str:
    """Whose API key this is. Raises KoboError when KoboToolbox refuses it."""
    if not re.fullmatch(r"[A-Za-z0-9]{20,100}", account.token):
        raise KoboError("That doesn't look like a KoboToolbox API key - copy it from Account settings > Security.")
    try:
        response = requests.get(
            f"{account.server}/me/?format=json", headers=_headers(account), timeout=15, allow_redirects=False
        )
        username = response.json().get("username") if response.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError) as error:
        raise KoboError(_UNREACHABLE) from error
    if response.status_code in (401, 403):
        raise KoboError("KoboToolbox didn't accept this API key - check the key and the server.")
    if not username:
        raise KoboError(f"KoboToolbox didn't confirm the account (HTTP {response.status_code}) - try again.")
    return username


def _refused(response, what: str) -> KoboError:
    if response.status_code == 401:
        return KoboError("KoboToolbox no longer accepts your saved API key - link your account again "
                         "(profile menu > Kobo account).")
    return KoboError(f"KoboToolbox rejected the {what} (HTTP {response.status_code}): {response.text[:300]}")


def _create_empty_project(account: Account, name: str) -> str:
    """Creates an empty "survey" asset (a project, not a Library item) and
    returns its API url, used as the import destination below."""
    response = requests.post(
        f"{account.server}/api/v2/assets/",
        headers=_headers(account),
        json={"asset_type": "survey", "name": name},
        timeout=15,
    )
    if response.status_code != 201:
        raise _refused(response, "project creation")
    return response.json()["url"]


def submit_xlsform(account: Account, xlsx_bytes: bytes, filename: str) -> dict:
    """Uploads `xlsx_bytes` as a new project in `account` and waits for the
    import to finish. Returns {"asset_uid": ..., "url": <KoboToolbox web
    link>}. Raises KoboError (with KoboToolbox's own message) on failure."""
    try:
        return _submit(account, xlsx_bytes, filename)
    except requests.RequestException as error:
        raise KoboError(_UNREACHABLE) from error


def _submit(account: Account, xlsx_bytes: bytes, filename: str) -> dict:
    destination = _create_empty_project(account, filename)

    files = {"file": (filename, xlsx_bytes, _XLSX_MEDIA_TYPE)}
    response = requests.post(
        f"{account.server}/api/v2/imports/",
        headers=_headers(account),
        files=files,
        data={"destination": destination},
        timeout=30,
    )
    if response.status_code != 201:
        raise _refused(response, "upload")

    status_url = response.json()["url"]

    for _ in range(_POLL_MAX_ATTEMPTS):
        status_response = requests.get(status_url, headers=_headers(account), timeout=15)
        status_response.raise_for_status()
        data = status_response.json()
        status = data.get("status")

        if status == "complete":
            updated = data.get("messages", {}).get("updated") or []
            if not updated:
                raise KoboError("KoboToolbox finished the import but reported no updated project.")
            asset_uid = updated[0]["uid"]
            return {"asset_uid": asset_uid, "url": f"{account.server}/#/forms/{asset_uid}/landing"}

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
        headers=_headers(server_account()),
        json={
            "user": f"{BASE_URL}/api/v2/users/{username}/",
            "permission": f"{BASE_URL}/api/v2/permissions/change_asset/",
        },
        timeout=15,
    )
    if response.status_code not in (200, 201):
        raise KoboError(f'Could not give "{username}" edit access (HTTP {response.status_code}): {response.text[:300]}')
