"""Copies what the app saved locally into MongoDB, for the cloud:

- accounts, access requests, sign-ins and password resets
  (backend/data/auth/users.sqlite3)
- the Scoring page's saved Excel and typed scores
  (backend/data/scoring_reference/)

Run from backend/, with MONGODB_URI set (and MONGODB_DB if not the default):

    python -m scripts.migrate_to_mongo --dry-run   # shows what it would copy
    python -m scripts.migrate_to_mongo             # copies

Nothing is deleted - not locally, not in MongoDB. A record already in
MongoDB is left as it is (run it twice and nothing changes the second
time). Ids stay the same, so the Access Requests page shows the same people.
The question bank isn't copied: the app rebuilds it from the bundled Excel.
"""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):  # run as a file: make "app" importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402

USER_FIELDS = ("username", "password_hash", "role", "status", "requested_at", "decided_at", "decided_by")
RESET_FIELDS = ("user_id", "code_hash", "status", "requested_at", "decided_at", "decided_by")


def _rows(conn, table):
    try:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
    except sqlite3.OperationalError:  # table not there (older database)
        return []


def _raise_counter(db, name, value, dry_run):
    if dry_run or not value:
        return
    db["counters"].update_one({"_id": name}, {"$max": {"seq": int(value)}}, upsert=True)


def migrate(db, sqlite_path: Path, scoring_dir: Path, dry_run: bool = False) -> dict:
    """Copies everything; returns {what: {"copied", "skipped"}, ...} and
    "problems" (records it couldn't copy, with the reason)."""
    report = {name: {"copied": 0, "skipped": 0} for name in ("users", "sessions", "password_resets", "scoring")}
    report["problems"] = []
    now = datetime.now(timezone.utc).isoformat()

    if sqlite_path.exists():
        with closing(sqlite3.connect(sqlite_path)) as conn:
            conn.row_factory = sqlite3.Row
            users, sessions, resets = _rows(conn, "users"), _rows(conn, "sessions"), _rows(conn, "password_resets")

        known_ids = set()
        for user in users:
            key = user["username"].lower()
            existing = db["users"].find_one({"$or": [{"_id": user["id"]}, {"username_key": key}]})
            if existing:
                if existing["_id"] != user["id"] or existing.get("username_key") != key:
                    report["problems"].append(
                        f'user "{user["username"]}" (id {user["id"]}) clashes with "{existing.get("username")}" '
                        f'(id {existing["_id"]}) already in MongoDB - not copied')
                    continue
                report["users"]["skipped"] += 1
                known_ids.add(user["id"])
                continue
            if not dry_run:
                db["users"].insert_one({"_id": user["id"], "username_key": key, **{f: user.get(f) for f in USER_FIELDS}})
            report["users"]["copied"] += 1
            known_ids.add(user["id"])
        _raise_counter(db, "users", max((u["id"] for u in users), default=0), dry_run)

        for session in sessions:
            if session["expires_at"] <= now or session["user_id"] not in known_ids:
                report["sessions"]["skipped"] += 1
                continue
            if db["sessions"].find_one({"_id": session["token_hash"]}, {"_id": 1}):
                report["sessions"]["skipped"] += 1
                continue
            if not dry_run:
                db["sessions"].insert_one({
                    "_id": session["token_hash"], "user_id": session["user_id"],
                    "created_at": session["created_at"], "expires_at": session["expires_at"],
                })
            report["sessions"]["copied"] += 1

        for reset in resets:
            if reset["user_id"] not in known_ids or db["password_resets"].find_one(
                {"$or": [{"_id": reset["id"]}, {"user_id": reset["user_id"]}]}, {"_id": 1}
            ):
                report["password_resets"]["skipped"] += 1
                continue
            if not dry_run:
                db["password_resets"].insert_one({"_id": reset["id"], **{f: reset.get(f) for f in RESET_FIELDS}})
            report["password_resets"]["copied"] += 1
        _raise_counter(db, "password_resets", max((r["id"] for r in resets), default=0), dry_run)

    reference = scoring_dir / "reference.xlsx"
    if reference.exists():
        if db["scoring"].find_one({"_id": "reference"}, {"_id": 1}):
            report["scoring"]["skipped"] += 1
        else:
            meta_path = scoring_dir / "reference.meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
            if not dry_run:
                db["scoring"].insert_one({
                    "_id": "reference", "file": reference.read_bytes(),
                    "original_filename": meta.get("original_filename") or "reference.xlsx",
                    "uploaded_at": meta.get("uploaded_at") or now,
                })
            report["scoring"]["copied"] += 1

    added = scoring_dir / "added_scores.json"
    if added.exists():
        if db["scoring"].find_one({"_id": "added_scores"}, {"_id": 1}):
            report["scoring"]["skipped"] += 1
        else:
            if not dry_run:
                db["scoring"].insert_one({"_id": "added_scores", "rows": json.loads(added.read_text(encoding="utf-8"))})
            report["scoring"]["copied"] += 1

    if not dry_run:
        db["users"].create_index("username_key", unique=True)
        db["sessions"].create_index("user_id")
        db["password_resets"].create_index("user_id", unique=True)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Copy local accounts and saved scores into MongoDB.")
    parser.add_argument("--dry-run", action="store_true", help="only report what would be copied")
    parser.add_argument("--sqlite", type=Path, default=config.USERS_DB_PATH, help="the local users database")
    parser.add_argument("--scoring-dir", type=Path, default=config.SCORING_REFERENCE_DIR, help="the local saved scores folder")
    args = parser.parse_args(argv)

    if not config.MONGODB_URI:
        print("Set MONGODB_URI first (see DEPLOYMENT.md). Nothing was copied.")
        return 2
    from pymongo import MongoClient

    client = MongoClient(config.MONGODB_URI, serverSelectionTimeoutMS=10000)
    db = client[config.MONGODB_DB]
    db.command("ping")
    report = migrate(db, args.sqlite, args.scoring_dir, dry_run=args.dry_run)
    print(("DRY RUN - nothing written. " if args.dry_run else "") + f"Database: {config.MONGODB_DB}")
    for name in ("users", "sessions", "password_resets", "scoring"):
        print(f"  {name}: {report[name]['copied']} copied, {report[name]['skipped']} already there or not needed")
    for problem in report["problems"]:
        print("  PROBLEM:", problem)
    return 1 if report["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
