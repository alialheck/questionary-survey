"""Where the app keeps what it saves: accounts and sign-ins (auth.py) and the
Scoring page's saved Excel and typed scores (kobo_scoring.py).

Locally that's SQLite and files under backend/data, as before. Set
MONGODB_URI (a secret - never commit it) and everything goes to MongoDB
instead, so a cloud container can be rebuilt without losing anything; see
DEPLOYMENT.md. The question bank isn't stored here: it's rebuilt from the
bundled workbook on start.
"""

import threading
from typing import Optional

from .config import MONGODB_DB, MONGODB_URI

_lock = threading.Lock()
_database = None
_override = None


class StorageError(Exception):
    """The database can't be reached."""


def using_mongo() -> bool:
    return _override is not None or bool(MONGODB_URI)


def database():
    """The MongoDB database, connecting on first use. Only call when
    using_mongo() is true."""
    global _database
    if _override is not None:
        return _override
    with _lock:
        if _database is None:
            from pymongo import MongoClient

            client = MongoClient(
                MONGODB_URI,
                appname="amel-survey-toolkit",
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=20000,
                # One client for the whole process (connections are reused);
                # a small pool suits one worker on 0.2 vCPU / 512 MB.
                maxPoolSize=10,
                maxIdleTimeMS=300000,
            )
            _database = client[MONGODB_DB]
        return _database


def use_database(db) -> None:
    """Tests: store everything in this database (e.g. mongomock's), or None
    to go back to the configured storage."""
    global _override
    _override = db


def next_id(name: str) -> int:
    """A new number for `name` (users, password_resets), like SQLite's
    AUTOINCREMENT - ids stay small integers, as the API has always had them."""
    from pymongo import ReturnDocument

    counter = database()["counters"].find_one_and_update(
        {"_id": name}, {"$inc": {"seq": 1}}, upsert=True, return_document=ReturnDocument.AFTER
    )
    return int(counter["seq"])


def ping() -> Optional[str]:
    """None when the storage works, otherwise what's wrong (for /health/ready).
    Never includes the connection string."""
    if not using_mongo():
        return None
    try:
        database().command("ping")
        return None
    except Exception as error:  # any driver error means "not ready"
        return type(error).__name__
