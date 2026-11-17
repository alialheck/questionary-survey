"""SQLite mirror of the "Questions - الأسئلة" sheet in the Question Bank
workbook (Question_Bank_AR_EN - بنك_الأسئلة.xlsx).

The Excel file stays the one a human edits. This module reads it and
upserts every row into data/question_bank.sqlite3, keyed by the sheet's
own "#" column, so the app can read the question bank from SQL instead of
re-parsing the workbook on every request. `sync_if_changed()` only pays
the parsing cost when the workbook's mtime/size moved since the last
sync, which is what makes an edit - including a brand new row - show up:
new "#" numbers are inserted, existing ones are updated in place, and
nothing already stored is deleted just because a row disappeared from
the sheet (a conservative default: the database only ever grows or
updates, never silently loses rows from an in-progress edit).
"""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import openpyxl

from .config import QUESTION_BANK_DB_PATH, QUESTION_BANK_EXCEL_PATH

SHEET_NAME = "Questions - الأسئلة"
HEADER_ROW = 3  # row 3 holds the column titles; data starts on row 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    num INTEGER PRIMARY KEY,
    section_en TEXT,
    section_ar TEXT,
    question_en TEXT NOT NULL,
    question_ar TEXT,
    options_en TEXT,
    options_ar TEXT,
    qtype TEXT,
    used_in TEXT,
    status TEXT,
    notes TEXT,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    file_mtime REAL NOT NULL,
    file_size INTEGER NOT NULL,
    last_synced_at TEXT NOT NULL
);
"""


@dataclass
class _QuestionRow:
    num: int
    section_en: Optional[str]
    section_ar: Optional[str]
    question_en: str
    question_ar: Optional[str]
    options_en: Optional[str]
    options_ar: Optional[str]
    qtype: Optional[str]
    used_in: Optional[str]
    status: Optional[str]
    notes: Optional[str]


def _connect() -> sqlite3.Connection:
    QUESTION_BANK_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(QUESTION_BANK_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _norm(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).replace("\r", "\n").strip()
    return text or None


def _content_hash(row: _QuestionRow) -> str:
    payload = "\x1f".join(
        field or ""
        for field in (
            row.section_en, row.section_ar, row.question_en, row.question_ar,
            row.options_en, row.options_ar, row.qtype, row.used_in, row.status, row.notes,
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_rows_from_excel(path: Path) -> List[_QuestionRow]:
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[SHEET_NAME]

    rows: List[_QuestionRow] = []
    seen_nums = set()
    next_auto_num = 1
    for raw in ws.iter_rows(min_row=HEADER_ROW + 1, values_only=True):
        question_en = _norm(raw[3] if len(raw) > 3 else None)
        if not question_en:
            continue  # blank row

        num_cell = raw[0] if len(raw) > 0 else None
        num = int(num_cell) if isinstance(num_cell, (int, float)) else None
        if num is None or num in seen_nums:
            # A newly added row with no "#" filled in yet (or a duplicate
            # number) still needs a stable, unique key to upsert by.
            num = next_auto_num
            while num in seen_nums:
                num += 1
        seen_nums.add(num)
        next_auto_num = max(next_auto_num, num + 1)

        rows.append(
            _QuestionRow(
                num=num,
                section_en=_norm(raw[1] if len(raw) > 1 else None),
                section_ar=_norm(raw[2] if len(raw) > 2 else None),
                question_en=question_en,
                question_ar=_norm(raw[4] if len(raw) > 4 else None),
                options_en=_norm(raw[5] if len(raw) > 5 else None),
                options_ar=_norm(raw[6] if len(raw) > 6 else None),
                qtype=_norm(raw[7] if len(raw) > 7 else None),
                used_in=_norm(raw[8] if len(raw) > 8 else None),
                status=_norm(raw[9] if len(raw) > 9 else None),
                notes=_norm(raw[10] if len(raw) > 10 else None),
            )
        )
    return rows


def sync_from_excel(path: Optional[Path] = None) -> int:
    """Re-reads the workbook and upserts every row into SQLite, keyed by
    the sheet's own "#" column. Returns how many rows were inserted or
    changed (rows whose content is identical to what's already stored are
    left untouched)."""
    excel_path = Path(path) if path else QUESTION_BANK_EXCEL_PATH
    if not excel_path.exists():
        raise FileNotFoundError(f"Question bank workbook not found at '{excel_path}'.")

    rows = _read_rows_from_excel(excel_path)
    now = datetime.now(timezone.utc).isoformat()
    changed = 0

    with closing(_connect()) as conn:
        for row in rows:
            content_hash = _content_hash(row)
            cur = conn.execute(
                """
                INSERT INTO questions (
                    num, section_en, section_ar, question_en, question_ar,
                    options_en, options_ar, qtype, used_in, status, notes,
                    content_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(num) DO UPDATE SET
                    section_en = excluded.section_en,
                    section_ar = excluded.section_ar,
                    question_en = excluded.question_en,
                    question_ar = excluded.question_ar,
                    options_en = excluded.options_en,
                    options_ar = excluded.options_ar,
                    qtype = excluded.qtype,
                    used_in = excluded.used_in,
                    status = excluded.status,
                    notes = excluded.notes,
                    content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at
                WHERE questions.content_hash IS NOT excluded.content_hash
                """,
                (
                    row.num, row.section_en, row.section_ar, row.question_en, row.question_ar,
                    row.options_en, row.options_ar, row.qtype, row.used_in, row.status, row.notes,
                    content_hash, now,
                ),
            )
            changed += cur.rowcount

        stat = excel_path.stat()
        conn.execute(
            """
            INSERT INTO sync_meta (id, file_mtime, file_size, last_synced_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                file_mtime = excluded.file_mtime,
                file_size = excluded.file_size,
                last_synced_at = excluded.last_synced_at
            """,
            (stat.st_mtime, stat.st_size, now),
        )
        conn.commit()

    return changed


def sync_if_changed(path: Optional[Path] = None) -> bool:
    """Syncs only if the workbook's mtime/size moved since the last sync
    (or nothing has been synced yet). Returns whether a sync ran."""
    excel_path = Path(path) if path else QUESTION_BANK_EXCEL_PATH
    if not excel_path.exists():
        return False
    stat = excel_path.stat()

    with closing(_connect()) as conn:
        meta = conn.execute("SELECT file_mtime, file_size FROM sync_meta WHERE id = 1").fetchone()

    if meta is not None and meta["file_mtime"] == stat.st_mtime and meta["file_size"] == stat.st_size:
        return False

    sync_from_excel(excel_path)
    return True


def fetch_all() -> List[sqlite3.Row]:
    """Every question bank row, in sheet order, straight from SQLite."""
    with closing(_connect()) as conn:
        return conn.execute("SELECT * FROM questions ORDER BY num").fetchall()
