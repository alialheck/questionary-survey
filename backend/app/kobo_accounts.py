"""Each person's own KoboToolbox account: the API key they saved on the Kobo
account page, so the forms they submit go to their account and nobody
else's. There is no shared fallback - without a linked account, submitting
is refused.

The key is checked with KoboToolbox before it is saved, kept encrypted
(Fernet, with a key from KOBO_LINK_KEY that isn't in the database), and
never sent back to the browser.
"""

import base64
import hashlib
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

from . import auth, config, kobo

_MIN_KEY_LENGTH = 32


class NotLinked(Exception):
    """This person has no usable KoboToolbox account linked."""


class NotSetUp(Exception):
    """The server has no usable KOBO_LINK_KEY to encrypt API keys with."""


def _secret() -> str:
    if config.KOBO_LINK_KEY:
        if len(config.KOBO_LINK_KEY) < _MIN_KEY_LENGTH:
            raise NotSetUp(f"KOBO_LINK_KEY needs at least {_MIN_KEY_LENGTH} characters - tell the administrator.")
        return config.KOBO_LINK_KEY
    if config.IS_PRODUCTION:
        raise NotSetUp("Linking KoboToolbox accounts isn't set up yet - the administrator has to set KOBO_LINK_KEY.")
    # Local use: made once, next to the accounts database.
    path = auth.USERS_DB_PATH.parent / "kobo_link.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="ascii") as file:
                file.write(Fernet.generate_key().decode())
        except FileExistsError:
            pass
    return path.read_text(encoding="ascii").strip()


def _cipher() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(_secret().encode("utf-8")).digest()))


def status(user_id: int) -> dict:
    """What the page shows - never the API key."""
    row = auth.init_db().kobo_account(user_id)
    return {
        "linked": row is not None,
        "server": row["server"] if row else None,
        "username": row["username"] if row else None,
        "linked_at": row["linked_at"] if row else None,
        "servers": [{"url": url, "name": name} for url, name in kobo.SERVERS.items()],
    }


def link(user_id: int, server: str, api_key: str) -> None:
    """Checks the key with KoboToolbox, then saves it (replacing any other)."""
    if server not in kobo.SERVERS:
        raise kobo.KoboError("Choose one of the KoboToolbox servers in the list.")
    cipher = _cipher()  # before asking Kobo, in case it isn't set up
    account = kobo.Account(server, api_key.strip())
    username = kobo.account_username(account)
    auth.init_db().save_kobo_account(
        user_id, server=server, username=username,
        token=cipher.encrypt(account.token.encode("utf-8")).decode("ascii"),
        linked_at=datetime.now(timezone.utc).isoformat(),
    )


def unlink(user_id: int) -> None:
    auth.init_db().delete_kobo_account(user_id)


def account_for(user_id: int) -> kobo.Account:
    row = auth.init_db().kobo_account(user_id)
    if row is None:
        raise NotLinked("Link your KoboToolbox account first: profile menu > Kobo account.")
    try:
        token = _cipher().decrypt(row["token"].encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise NotLinked("Your KoboToolbox account has to be linked again: profile menu > Kobo account.") from None
    return kobo.Account(row["server"], token)
