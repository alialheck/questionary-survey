"""Sign-in for the whole app: user accounts, access requests and sessions,
kept in data/auth/users.sqlite3 - or MongoDB when MONGODB_URI is set (see
storage.py / auth_store.py; the rules here are the same either way).

Anyone can ask for access with a username and a password; the request
waits as "pending" until the admin approves (or declines) it on the Access
Requests page, and only approved accounts can sign in. The admin account is
created on first start from ADMIN_USERNAME and ADMIN_PASSWORD (or
ADMIN_PASSWORD_HASH) - see config.py.

Passwords are stored as salted PBKDF2-SHA256 hashes. A session is a random
token in an HttpOnly cookie; the database keeps only its SHA-256, so a
copy of the database can't be used to sign in.
"""

import hashlib
import hmac
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from .auth_store import DuplicateUsername, open_store
from .config import ADMIN_PASSWORD, ADMIN_PASSWORD_HASH, ADMIN_USERNAME, SESSION_DAYS, USERS_DB_PATH

SESSION_COOKIE = "amel_session"

_ITERATIONS = 390_000
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 200

# Too many wrong passwords from one address - or for one username, since an
# address behind a proxy can be faked - locks it out for a while.
_MAX_FAILURES = 8
_FAILURE_WINDOW_SECONDS = 15 * 60

# An approved reset has to be used within this many days.
RESET_DAYS = 3


class AuthError(Exception):
    """A sign-in, sign-up or admin action that can't go ahead; the message
    is shown to the user as is."""


class TooManyAttempts(AuthError):
    """Sign-in refused because of too many recent wrong passwords."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


_ready = False
_ready_lock = threading.Lock()
_store = None


def init_db():
    """Opens the storage, creating the tables/indexes and the admin account
    if they don't exist yet. Returns the store."""
    global _ready, _store
    with _ready_lock:
        if not _ready:
            store = open_store(USERS_DB_PATH)
            store.setup()
            if not store.admin_exists():
                store.add_user(
                    username=ADMIN_USERNAME,
                    password_hash=hash_password(ADMIN_PASSWORD) if ADMIN_PASSWORD else ADMIN_PASSWORD_HASH,
                    role="admin", status="approved",
                    requested_at=_now().isoformat(), decided_at=_now().isoformat(), decided_by="setup",
                )
            _store, _ready = store, True
        return _store


# ---------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, expected = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


def _check_new_password(password: str, label: str = "The password") -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AuthError(f"{label} needs at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"{label} can't be longer than {MAX_PASSWORD_LENGTH} characters.")


# Checked against when the username doesn't exist, so a wrong username takes
# as long as a wrong password and the two can't be told apart by timing.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


# ---------------------------------------------------------------- lockout

_failures = {}
_failures_lock = threading.Lock()


def _keys(address: str, username: str) -> List[str]:
    keys = [f"ip:{address}"]
    if username:
        keys.append(f"user:{username.strip().lower()}")
    return keys


def _recent_failures(key: str) -> List[float]:
    cutoff = time.monotonic() - _FAILURE_WINDOW_SECONDS
    kept = [t for t in _failures.get(key, []) if t > cutoff]
    _failures[key] = kept
    return kept


def _check_lockout(address: str, username: str = "") -> None:
    with _failures_lock:
        if any(len(_recent_failures(key)) >= _MAX_FAILURES for key in _keys(address, username)):
            raise TooManyAttempts("Too many wrong attempts. Wait 15 minutes and try again.")


def _record_failure(address: str, username: str = "") -> None:
    with _failures_lock:
        for key in _keys(address, username):
            _recent_failures(key).append(time.monotonic())


def _clear_failures(address: str, username: str = "") -> None:
    with _failures_lock:
        for key in _keys(address, username):
            _failures.pop(key, None)


# ---------------------------------------------------------------- accounts

def _public(user: dict) -> dict:
    return {key: user[key] for key in ("id", "username", "role", "status", "requested_at", "decided_at", "decided_by")}


def _name(username: Optional[str]) -> str:
    return (username or "").strip()[:64]


def request_access(username: str, password: str) -> dict:
    """Sign-up: stores a pending account for the admin to approve."""
    store = init_db()
    username = (username or "").strip()
    password = password or ""
    if not _USERNAME_RE.match(username):
        raise AuthError("The username needs 3 to 32 letters, numbers, dots, dashes or underscores, with no spaces.")
    _check_new_password(password)
    try:
        user = store.add_user(
            username=username, password_hash=hash_password(password), role="user", status="pending",
            requested_at=_now().isoformat(),
        )
    except DuplicateUsername:
        raise AuthError("That username is already taken. Choose another one.")
    return _public(user)


def login(username: str, password: str, address: str) -> str:
    """Checks the username and password and returns a new session token."""
    store = init_db()
    username = _name(username)
    _check_lockout(address, username)
    user = store.user_by_name(username) if username else None
    password = (password or "")[:MAX_PASSWORD_LENGTH]
    if not verify_password(password, user["password_hash"] if user else _DUMMY_HASH) or user is None:
        _record_failure(address, username)
        raise AuthError("Wrong username or password.")
    _clear_failures(address, username)
    if user["status"] == "pending":
        raise AuthError("Your access request is waiting for the admin's approval.")
    if user["status"] == "declined":
        raise AuthError("Your access request was declined. Contact the admin if you think this is a mistake.")

    token = secrets.token_urlsafe(32)
    store.add_session(
        _token_hash(token), user["id"], _now().isoformat(),
        (_now() + timedelta(days=SESSION_DAYS)).isoformat(), now=_now().isoformat(),
    )
    return token


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def user_for_session(token: Optional[str]) -> Optional[dict]:
    """The signed-in, still approved user for a session cookie, or None."""
    if not token or len(token) > 200:
        return None
    user = init_db().session_user(_token_hash(token), _now().isoformat())
    return _public(user) if user else None


def logout(token: Optional[str]) -> None:
    if not token or len(token) > 200:
        return
    init_db().delete_session(_token_hash(token))


def change_password(token: Optional[str], current: str, new: str) -> None:
    """Changes the signed-in user's password after checking the current
    one, and signs that account out everywhere else."""
    user = user_for_session(token)
    if user is None:
        raise AuthError("Please sign in again.")
    _check_new_password(new, "The new password")
    store = init_db()
    stored = store.user_by_id(user["id"])
    if not verify_password((current or "")[:MAX_PASSWORD_LENGTH], stored["password_hash"]):
        raise AuthError("The current password is wrong.")
    store.update_user(user["id"], password_hash=hash_password(new))
    store.delete_sessions(user["id"], keep=_token_hash(token))


# ---------------------------------------------------------------- forgot password

def request_reset(username: str, address: str) -> str:
    """Asks the admin to let this account choose a new password. Returns the
    reset code the person needs once it's approved; asking again replaces
    an earlier request (and its code)."""
    store = init_db()
    username = _name(username)
    _check_lockout(address)
    user = store.user_by_name(username) if username else None
    if user is None or user["status"] != "approved":
        _record_failure(address)
        raise AuthError("There's no approved account with that username.")
    if user["role"] == "admin":
        raise AuthError("The admin password can't be reset from here.")
    code = secrets.token_hex(4).upper()
    store.replace_reset(user["id"], _token_hash(code), _now().isoformat())
    return code


def complete_reset(username: str, code: str, new_password: str, address: str) -> None:
    """Sets the new password once the admin has approved the request, for
    the person holding its code. Signs the account out everywhere."""
    store = init_db()
    username = _name(username)
    _check_lockout(address, username)
    reset = store.reset_for_username(username) if username else None
    if reset is None or not hmac.compare_digest(reset["code_hash"], _token_hash((code or "").strip().upper()[:32])):
        _record_failure(address, username)
        raise AuthError("That username and reset code don't match a request.")
    if reset["status"] == "pending":
        raise AuthError("Your request is still waiting for the admin's approval.")
    if reset["status"] == "declined":
        raise AuthError("Your request was declined. Contact the admin.")
    if datetime.fromisoformat(reset["decided_at"]) + timedelta(days=RESET_DAYS) < _now():
        raise AuthError("The approval has expired. Send a new request.")
    _check_new_password(new_password, "The new password")
    _clear_failures(address, username)
    store.finish_reset(reset, hash_password(new_password))


def list_resets() -> List[dict]:
    return [
        {key: reset[key] for key in ("id", "username", "status", "requested_at", "decided_at", "decided_by")}
        for reset in init_db().list_resets()
    ]


def decide_reset(reset_id: int, status: str, admin: str) -> None:
    if status not in ("approved", "declined"):
        raise AuthError("Unknown status.")
    if not init_db().update_reset(reset_id, status=status, decided_at=_now().isoformat(), decided_by=admin):
        raise AuthError("That request doesn't exist anymore.")


# ---------------------------------------------------------------- admin

def list_users() -> List[dict]:
    return [_public(user) for user in init_db().list_users()]


def pending_count() -> int:
    """Access requests plus password reset requests waiting for the admin."""
    store = init_db()
    return store.count_users("pending") + store.count_resets("pending")


def _target(store, user_id: int) -> dict:
    user = store.user_by_id(user_id)
    if user is None:
        raise AuthError("That account doesn't exist anymore.")
    if user["role"] == "admin":
        raise AuthError("The admin account can't be changed here.")
    return user


def set_status(user_id: int, status: str, admin: str) -> dict:
    """Approves or declines a request. Declining an approved account also
    signs it out everywhere."""
    if status not in ("approved", "declined"):
        raise AuthError("Unknown status.")
    store = init_db()
    _target(store, user_id)
    store.update_user(user_id, status=status, decided_at=_now().isoformat(), decided_by=admin)
    if status == "declined":
        store.delete_sessions(user_id)
    return _public(store.user_by_id(user_id))


def delete_user(user_id: int) -> None:
    store = init_db()
    _target(store, user_id)
    store.delete_user(user_id)
