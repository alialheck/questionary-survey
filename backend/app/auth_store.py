"""The two places auth.py can keep accounts, sign-ins and password resets:
SQLite (data/auth/users.sqlite3, the local default) or MongoDB (when
MONGODB_URI is set, see storage.py). Both keep the same fields; auth.py
holds all the rules and only asks these for rows.

Users and resets come back as plain dicts with an integer "id". Dates are
ISO-8601 UTC strings in both, so they compare correctly as text.
"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import List, Optional

from . import storage

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'declined')),
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions (expires_at);

-- "Forgot password": one request per account at a time. The code goes to
-- the person who asked (only its hash is kept), so once the admin approves,
-- only they can choose the new password.
CREATE TABLE IF NOT EXISTS password_resets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'declined')),
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT
);

-- Each person's own KoboToolbox account (token: their API key, encrypted by
-- kobo_accounts.py).
CREATE TABLE IF NOT EXISTS kobo_accounts (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    server TEXT NOT NULL,
    username TEXT NOT NULL,
    token TEXT NOT NULL,
    linked_at TEXT NOT NULL
);
"""

USER_FIELDS = ("id", "username", "password_hash", "role", "status", "requested_at", "decided_at", "decided_by")
RESET_FIELDS = ("id", "user_id", "code_hash", "status", "requested_at", "decided_at", "decided_by")


class DuplicateUsername(Exception):
    pass


class SqliteStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _one(self, sql: str, args=()) -> Optional[dict]:
        with closing(self._connect()) as conn:
            row = conn.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args=()) -> List[dict]:
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute(sql, args).fetchall()]

    def _run(self, *statements) -> int:
        """Runs (sql, args) pairs in one transaction; returns the last rowcount."""
        count = 0
        with closing(self._connect()) as conn, conn:
            for sql, args in statements:
                count = conn.execute(sql, args).rowcount
        return count

    def setup(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)

    # users
    def admin_exists(self) -> bool:
        return self._one("SELECT 1 AS x FROM users WHERE role = 'admin'") is not None

    def add_user(self, **fields) -> dict:
        columns = [key for key in USER_FIELDS if key != "id" and key in fields]
        try:
            with closing(self._connect()) as conn, conn:
                cursor = conn.execute(
                    f"INSERT INTO users ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                    [fields[key] for key in columns],
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError as error:
            raise DuplicateUsername() from error
        return self.user_by_id(user_id)

    def user_by_name(self, username: str) -> Optional[dict]:
        return self._one("SELECT * FROM users WHERE username = ?", (username,))

    def user_by_id(self, user_id: int) -> Optional[dict]:
        return self._one("SELECT * FROM users WHERE id = ?", (user_id,))

    def list_users(self) -> List[dict]:
        return self._all("SELECT * FROM users ORDER BY requested_at DESC")

    def count_users(self, status: str) -> int:
        return self._one("SELECT COUNT(*) AS n FROM users WHERE status = ?", (status,))["n"]

    def update_user(self, user_id: int, **fields) -> None:
        sets = ", ".join(f"{key} = ?" for key in fields)
        self._run((f"UPDATE users SET {sets} WHERE id = ?", [*fields.values(), user_id]))

    def delete_user(self, user_id: int) -> None:
        self._run(
            ("DELETE FROM sessions WHERE user_id = ?", (user_id,)),
            ("DELETE FROM password_resets WHERE user_id = ?", (user_id,)),
            ("DELETE FROM kobo_accounts WHERE user_id = ?", (user_id,)),
            ("DELETE FROM users WHERE id = ?", (user_id,)),
        )

    # sessions
    def add_session(self, token_hash: str, user_id: int, created_at: str, expires_at: str, now: str) -> None:
        self._run(
            ("DELETE FROM sessions WHERE expires_at < ?", (now,)),
            ("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
             (token_hash, user_id, created_at, expires_at)),
        )

    def session_user(self, token_hash: str, now: str) -> Optional[dict]:
        return self._one(
            "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id"
            " WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.status = 'approved'",
            (token_hash, now),
        )

    def delete_session(self, token_hash: str) -> None:
        self._run(("DELETE FROM sessions WHERE token_hash = ?", (token_hash,)))

    def delete_sessions(self, user_id: int, keep: Optional[str] = None) -> None:
        self._run(("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep or "")))

    # password resets
    def replace_reset(self, user_id: int, code_hash: str, requested_at: str) -> None:
        self._run(
            ("DELETE FROM password_resets WHERE user_id = ?", (user_id,)),
            ("INSERT INTO password_resets (user_id, code_hash, status, requested_at) VALUES (?, ?, 'pending', ?)",
             (user_id, code_hash, requested_at)),
        )

    def reset_for_username(self, username: str) -> Optional[dict]:
        return self._one(
            "SELECT password_resets.* FROM password_resets JOIN users ON users.id = password_resets.user_id"
            " WHERE users.username = ?",
            (username,),
        )

    def list_resets(self) -> List[dict]:
        return self._all(
            "SELECT password_resets.*, users.username FROM password_resets JOIN users ON users.id = password_resets.user_id"
            " ORDER BY password_resets.requested_at DESC"
        )

    def count_resets(self, status: str) -> int:
        return self._one("SELECT COUNT(*) AS n FROM password_resets WHERE status = ?", (status,))["n"]

    def update_reset(self, reset_id: int, **fields) -> bool:
        sets = ", ".join(f"{key} = ?" for key in fields)
        return self._run((f"UPDATE password_resets SET {sets} WHERE id = ?", [*fields.values(), reset_id])) > 0

    def finish_reset(self, reset: dict, password_hash: str) -> None:
        """New password in, every session and the reset itself out - together."""
        self._run(
            ("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, reset["user_id"])),
            ("DELETE FROM sessions WHERE user_id = ?", (reset["user_id"],)),
            ("DELETE FROM password_resets WHERE id = ?", (reset["id"],)),
        )

    # KoboToolbox accounts
    def kobo_account(self, user_id: int) -> Optional[dict]:
        return self._one("SELECT * FROM kobo_accounts WHERE user_id = ?", (user_id,))

    def save_kobo_account(self, user_id: int, server: str, username: str, token: str, linked_at: str) -> None:
        self._run((
            "INSERT OR REPLACE INTO kobo_accounts (user_id, server, username, token, linked_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, server, username, token, linked_at),
        ))

    def delete_kobo_account(self, user_id: int) -> None:
        self._run(("DELETE FROM kobo_accounts WHERE user_id = ?", (user_id,)))


class MongoStore:
    """Collections users, sessions, password_resets (and counters for the
    integer ids). Usernames match whatever the case, as with SQLite's
    COLLATE NOCASE, through a lowercase copy with a unique index."""

    def __init__(self, db):
        self.db = db
        self.users = db["users"]
        self.sessions = db["sessions"]
        self.resets = db["password_resets"]
        self.kobo_accounts = db["kobo_accounts"]  # _id: the user's id

    @staticmethod
    def _user(doc: Optional[dict]) -> Optional[dict]:
        if not doc:
            return None
        return {key: doc.get("_id") if key == "id" else doc.get(key) for key in USER_FIELDS}

    @staticmethod
    def _reset(doc: Optional[dict]) -> Optional[dict]:
        if not doc:
            return None
        return {key: doc.get("_id") if key == "id" else doc.get(key) for key in RESET_FIELDS}

    def setup(self) -> None:
        # Every query above has an index: sign-in by username, the session on
        # each request (its _id), the admin check, the pending counts and the
        # clean-up of expired sessions. create_index is a no-op when it exists.
        self.users.create_index("username_key", unique=True)
        self.users.create_index("role")
        self.users.create_index("status")
        self.sessions.create_index("user_id")
        self.sessions.create_index("expires_at")
        self.resets.create_index("user_id", unique=True)
        self.resets.create_index("status")

    # users
    def admin_exists(self) -> bool:
        return self.users.find_one({"role": "admin"}, {"_id": 1}) is not None

    def add_user(self, **fields) -> dict:
        from pymongo.errors import DuplicateKeyError

        doc = {key: fields.get(key) for key in USER_FIELDS if key != "id"}
        doc["username_key"] = doc["username"].lower()
        if self.users.find_one({"username_key": doc["username_key"]}, {"_id": 1}):
            raise DuplicateUsername()
        doc["_id"] = fields.get("id") or storage.next_id("users")
        try:
            self.users.insert_one(doc)
        except DuplicateKeyError as error:
            raise DuplicateUsername() from error
        return self._user(doc)

    def user_by_name(self, username: str) -> Optional[dict]:
        return self._user(self.users.find_one({"username_key": username.lower()}))

    def user_by_id(self, user_id: int) -> Optional[dict]:
        return self._user(self.users.find_one({"_id": user_id}))

    def list_users(self) -> List[dict]:
        return [self._user(doc) for doc in self.users.find().sort("requested_at", -1)]

    def count_users(self, status: str) -> int:
        return self.users.count_documents({"status": status})

    def update_user(self, user_id: int, **fields) -> None:
        self.users.update_one({"_id": user_id}, {"$set": fields})

    def delete_user(self, user_id: int) -> None:
        self.sessions.delete_many({"user_id": user_id})
        self.resets.delete_many({"user_id": user_id})
        self.kobo_accounts.delete_one({"_id": user_id})
        self.users.delete_one({"_id": user_id})

    # sessions
    def add_session(self, token_hash: str, user_id: int, created_at: str, expires_at: str, now: str) -> None:
        self.sessions.delete_many({"expires_at": {"$lt": now}})
        self.sessions.insert_one({"_id": token_hash, "user_id": user_id, "created_at": created_at, "expires_at": expires_at})

    def session_user(self, token_hash: str, now: str) -> Optional[dict]:
        session = self.sessions.find_one({"_id": token_hash, "expires_at": {"$gt": now}})
        if not session:
            return None
        return self._user(self.users.find_one({"_id": session["user_id"], "status": "approved"}))

    def delete_session(self, token_hash: str) -> None:
        self.sessions.delete_one({"_id": token_hash})

    def delete_sessions(self, user_id: int, keep: Optional[str] = None) -> None:
        self.sessions.delete_many({"user_id": user_id, "_id": {"$ne": keep or ""}})

    # password resets
    def replace_reset(self, user_id: int, code_hash: str, requested_at: str) -> None:
        self.resets.delete_many({"user_id": user_id})
        self.resets.insert_one({
            "_id": storage.next_id("password_resets"), "user_id": user_id, "code_hash": code_hash,
            "status": "pending", "requested_at": requested_at, "decided_at": None, "decided_by": None,
        })

    def reset_for_username(self, username: str) -> Optional[dict]:
        user = self.users.find_one({"username_key": username.lower()}, {"_id": 1})
        return self._reset(self.resets.find_one({"user_id": user["_id"]})) if user else None

    def list_resets(self) -> List[dict]:
        names = {doc["_id"]: doc["username"] for doc in self.users.find({}, {"username": 1})}
        resets = []
        for doc in self.resets.find().sort("requested_at", -1):
            if doc["user_id"] in names:
                resets.append({**self._reset(doc), "username": names[doc["user_id"]]})
        return resets

    def count_resets(self, status: str) -> int:
        return self.resets.count_documents({"status": status})

    def update_reset(self, reset_id: int, **fields) -> bool:
        return self.resets.update_one({"_id": reset_id}, {"$set": fields}).matched_count > 0

    def finish_reset(self, reset: dict, password_hash: str) -> None:
        self.users.update_one({"_id": reset["user_id"]}, {"$set": {"password_hash": password_hash}})
        self.sessions.delete_many({"user_id": reset["user_id"]})
        self.resets.delete_one({"_id": reset["id"]})

    # KoboToolbox accounts
    def kobo_account(self, user_id: int) -> Optional[dict]:
        return self.kobo_accounts.find_one({"_id": user_id})

    def save_kobo_account(self, user_id: int, server: str, username: str, token: str, linked_at: str) -> None:
        self.kobo_accounts.replace_one(
            {"_id": user_id},
            {"_id": user_id, "server": server, "username": username, "token": token, "linked_at": linked_at},
            upsert=True,
        )

    def delete_kobo_account(self, user_id: int) -> None:
        self.kobo_accounts.delete_one({"_id": user_id})


def open_store(sqlite_path: Path):
    return MongoStore(storage.database()) if storage.using_mongo() else SqliteStore(sqlite_path)
