"""Sign-in for the whole app: user accounts, access requests and sessions,
kept in data/auth/users.sqlite3 - or MongoDB when MONGODB_URI is set (see
storage.py / auth_store.py; the rules here are the same either way).

Anyone can ask for access with a username and a password; the request
waits as "pending" until the admin approves (or declines) it on the Access
Requests page, and only approved accounts can sign in. Sign-up always makes
a "user" - the only admin is the one created from ADMIN_USERNAME and
ADMIN_PASSWORD (or ADMIN_PASSWORD_HASH) when the database has no admin yet;
nothing is created or overwritten once one exists (see init_db).

Passwords are stored as Argon2id hashes. Older PBKDF2-SHA256 hashes still
sign in and are upgraded to Argon2id at that sign-in. A session is a random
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

from collections import deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from .auth_store import DuplicateUsername, open_store
from .config import ADMIN_PASSWORD, ADMIN_PASSWORD_HASH, ADMIN_USERNAME, SESSION_DAYS, USERS_DB_PATH

SESSION_COOKIE = "amel_session"

# Argon2id with OWASP's recommended minimum (19 MiB, 2 passes, 1 lane):
# about 20 ms on one core, so it stays quick on a 0.2 vCPU container.
_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
# At most this many hashes at once, so a burst of sign-ins can't use more
# than ~40 MiB (512 MB containers).
_HASH_SLOTS = threading.BoundedSemaphore(2)

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200

# Sign-ups (access requests) one address can send per hour, and everyone together.
_SIGNUPS_PER_ADDRESS = 5
_SIGNUPS_PER_HOUR = 30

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


class SetupError(Exception):
    """There's no admin account and nothing to create one from (or what's
    given can't be used). The app refuses to start until it's fixed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


_ready = False
_ready_lock = threading.Lock()
_store = None
admin_created = False  # this process made the admin account (first start)


def init_db():
    """Opens the storage, creating the tables/indexes - and, only when there
    is no admin at all yet, the admin account from ADMIN_USERNAME and
    ADMIN_PASSWORD / ADMIN_PASSWORD_HASH. An existing admin is never changed,
    so restarts with other values leave it alone. Raises SetupError when an
    admin is needed and can't be made. Returns the store."""
    global _ready, _store
    with _ready_lock:
        if not _ready:
            store = open_store(USERS_DB_PATH)
            store.setup()
            if not store.admin_exists():
                _create_admin(store)
            _store, _ready = store, True
        return _store


def _create_admin(store) -> None:
    username = ADMIN_USERNAME.strip()
    if not username:
        raise SetupError("ADMIN_USERNAME is empty - set the admin's username.")
    if ADMIN_PASSWORD:
        if len(ADMIN_PASSWORD) < MIN_PASSWORD_LENGTH:
            raise SetupError(f"ADMIN_PASSWORD needs at least {MIN_PASSWORD_LENGTH} characters.")
        password_hash = hash_password(ADMIN_PASSWORD)
    elif ADMIN_PASSWORD_HASH:
        if not is_password_hash(ADMIN_PASSWORD_HASH):
            raise SetupError("ADMIN_PASSWORD_HASH isn't a hash this app makes - create one with "
                             "python -m scripts.hash_password.")
        password_hash = ADMIN_PASSWORD_HASH
    else:
        raise SetupError("There is no admin account yet: set ADMIN_PASSWORD (or ADMIN_PASSWORD_HASH) as a "
                         "runtime environment variable to create it. Once the admin exists it can be removed.")
    global admin_created
    try:
        store.add_user(
            username=username, password_hash=password_hash, role="admin", status="approved",
            requested_at=_now().isoformat(), decided_at=_now().isoformat(), decided_by="setup",
        )
    except DuplicateUsername:
        raise SetupError(f'A non-admin account is already called "{username}" - choose another ADMIN_USERNAME.')
    admin_created = True


# ---------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    """An Argon2id hash ($argon2id$v=19$m=19456,t=2,p=1$...)."""
    with _HASH_SLOTS:
        return _HASHER.hash(password)


def _verify_pbkdf2(password: str, stored: str) -> bool:
    """Hashes made before Argon2id: pbkdf2_sha256$iterations$salt$digest."""
    try:
        algorithm, iterations, salt, expected = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), expected)


def verify_password(password: str, stored: str) -> bool:
    if not isinstance(stored, str):
        return False
    with _HASH_SLOTS:
        if stored.startswith("$argon2"):
            try:
                return _HASHER.verify(stored, password)
            except (VerificationError, InvalidHashError):
                return False
        return _verify_pbkdf2(password, stored)


def needs_rehash(stored: str) -> bool:
    """True for an older PBKDF2 hash, or an Argon2 one with weaker settings."""
    if not stored.startswith("$argon2"):
        return True
    try:
        return _HASHER.check_needs_rehash(stored)
    except InvalidHashError:
        return True


def is_password_hash(value: str) -> bool:
    """A hash verify_password can read (for ADMIN_PASSWORD_HASH)."""
    if value.startswith("$argon2id$"):
        try:
            _HASHER.check_needs_rehash(value)
            return True
        except InvalidHashError:
            return False
    parts = value.split("$")
    return len(parts) == 4 and parts[0] == "pbkdf2_sha256" and parts[1].isdigit()


def _check_new_password(password: str, label: str = "The password") -> None:
    if len(password or "") < MIN_PASSWORD_LENGTH:
        raise AuthError(f"{label} needs at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError(f"{label} can't be longer than {MAX_PASSWORD_LENGTH} characters.")


# Checked against when the username doesn't exist, so a wrong username takes
# as long as a wrong password and the two can't be told apart by timing.
# Made on first use, not at import, to keep start-up quick.
_dummy_hash = None


def _dummy() -> str:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_hex(8))
    return _dummy_hash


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


_signups = {}  # "ip:<address>" or "*" (everyone) -> times of recent sign-ups


def _check_signup_rate(address: str) -> None:
    """Stops one address - and everyone together - from flooding the admin
    with access requests."""
    cutoff = time.monotonic() - 3600
    keys = ((f"ip:{address}", _SIGNUPS_PER_ADDRESS), ("*", _SIGNUPS_PER_HOUR))
    with _failures_lock:
        for key, limit in keys:
            times = _signups.setdefault(key, deque())
            while times and times[0] < cutoff:
                times.popleft()
            if len(times) >= limit:
                raise TooManyAttempts("Too many access requests right now. Try again in an hour.")
        for key, _ in keys:
            _signups[key].append(time.monotonic())


# ---------------------------------------------------------------- accounts

def _public(user: dict) -> dict:
    return {key: user[key] for key in ("id", "username", "role", "status", "requested_at", "decided_at", "decided_by")}


def _name(username: Optional[str]) -> str:
    return (username or "").strip()[:64]


def request_access(username: str, password: str, address: str = "unknown") -> dict:
    """Sign-up: stores a pending "user" account for the admin to approve.
    The role and status are fixed here - nothing in the request sets them."""
    store = init_db()
    username = (username or "").strip()
    password = password or ""
    if not _USERNAME_RE.match(username):
        raise AuthError("The username needs 3 to 32 letters, numbers, dots, dashes or underscores, with no spaces.")
    _check_new_password(password)
    _check_signup_rate(address)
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
    if not verify_password(password, user["password_hash"] if user else _dummy()) or user is None:
        _record_failure(address, username)
        raise AuthError("Wrong username or password.")
    _clear_failures(address, username)
    if needs_rehash(user["password_hash"]):
        store.update_user(user["id"], password_hash=hash_password(password))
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
