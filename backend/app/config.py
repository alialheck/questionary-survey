import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Local settings and secrets (backend/.env, never committed - copy
# backend/.env.example). Real environment variables win over the file.
load_dotenv(BASE_DIR / ".env")


def env(name: str, default: str = "") -> str:
    """A setting from the environment; empty counts as not set, so a blank
    line copied from .env.example falls back to the default."""
    value = (os.environ.get(name) or "").strip()
    return value or default


# Bundled copy of the reference workbook (kept inside the repo so the API
# doesn't depend on a path in the user's personal Downloads folder).
# Override with the EXCEL_FILE_PATH env var to point at a different file.
DEFAULT_EXCEL_PATH = BASE_DIR / "data" / "beneficiary selection.xlsx"
EXCEL_FILE_PATH = Path(env(
    "EXCEL_FILE_PATH", str(DEFAULT_EXCEL_PATH)))

# Reference workbook for the Question Bank (sectors -> indicator groups ->
# questions used by the questionnaire builder). This bilingual AR/EN bank
# replaced "beneficiary selection.xlsx" as that feature's source of truth;
# the beneficiary selection workbook above is still used for the separate
# Basic/TVET/Farmers scoring forms, which this file doesn't contain.
DEFAULT_QUESTION_BANK_PATH = BASE_DIR / "data" / "Question_Bank_AR_EN - بنك_الأسئلة.xlsx"
QUESTION_BANK_EXCEL_PATH = Path(env(
    "QUESTION_BANK_EXCEL_PATH", str(DEFAULT_QUESTION_BANK_PATH)))

# SQLite mirror of the workbook above. The Excel file stays the one a human
# edits; the app reads the question bank from this database instead of
# re-parsing the workbook on every request. See question_bank_db.py.
QUESTION_BANK_DB_PATH = Path(env(
    "QUESTION_BANK_DB_PATH", str(BASE_DIR / "data" / "question_bank.sqlite3")))

# Other sites allowed to call the API from a browser. The app serves its own
# pages, so none are needed; list origins (comma-separated) only if a
# separate frontend must call it. Sign-in cookies are never shared with "*".
CORS_ALLOW_ORIGINS = [origin.strip() for origin in env("CORS_ALLOW_ORIGINS", "").split(",") if origin.strip()]

# Where the Scoring Calculation page's uploaded Answer/Score reference
# workbook is persisted, so it survives page reloads and doesn't need to
# be re-uploaded before every calculation - uploading a new one replaces it.
SCORING_REFERENCE_DIR = BASE_DIR / "data" / "scoring_reference"
SCORING_REFERENCE_FILE = SCORING_REFERENCE_DIR / "reference.xlsx"
SCORING_REFERENCE_META = SCORING_REFERENCE_DIR / "reference.meta.json"
# The answers typed into the page's Add Score popup, kept apart from the
# uploaded workbook above so that one is never rewritten.
SCORING_ADDED_FILE = SCORING_REFERENCE_DIR / "added_scores.json"

# Sign-in: user accounts, access requests and sessions (see auth.py).
USERS_DB_PATH = Path(env(
    "USERS_DB_PATH", str(BASE_DIR / "data" / "auth" / "users.sqlite3")))

# "production" in the cloud (see DEPLOYMENT.md): API docs off, and the
# secrets below have to come from the environment instead of dev defaults.
APP_ENV = env("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"

# The admin account, created only when the users database has no admin yet
# (first start): ADMIN_USERNAME plus ADMIN_PASSWORD (a secret, hashed with
# Argon2id on start) or a ready ADMIN_PASSWORD_HASH from
# `python -m scripts.hash_password`. There is no default password: with no
# admin and neither of these, the app refuses to start. Once the admin
# exists these are never used again (a restart never overwrites it), so the
# password secret can be removed.
ADMIN_USERNAME = env("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = env("ADMIN_PASSWORD", "")
ADMIN_PASSWORD_HASH = env("ADMIN_PASSWORD_HASH", "")

# How long a sign-in lasts before the user has to sign in again.
SESSION_DAYS = int(env("SESSION_DAYS", "7"))

# Sign-in cookie only over HTTPS: "auto" follows the request (the cloud's
# proxy says it was HTTPS), "true"/"false" force it.
COOKIE_SECURE = env("COOKIE_SECURE", "auto").strip().lower()

# MongoDB, for the cloud (see storage.py). Empty = SQLite and files here.
MONGODB_URI = env("MONGODB_URI", "").strip()
MONGODB_DB = env("MONGODB_DB", "amel_survey").strip() or "amel_survey"

# Encrypts the KoboToolbox API keys people save (see kobo_accounts.py): a
# long random secret, required in production to link accounts. Changing it
# means everyone links their account again. Local use makes its own.
KOBO_LINK_KEY = env("KOBO_LINK_KEY", "")

# Uploads: biggest file accepted, and most files in one request.
MAX_UPLOAD_MB = float(env("MAX_UPLOAD_MB", "15"))
MAX_UPLOAD_FILES = int(env("MAX_UPLOAD_FILES", "10"))

# AI actions (separate forms / translate) one person can start per minute.
AI_USER_REQUESTS_PER_MINUTE = int(env("AI_USER_REQUESTS_PER_MINUTE", "6"))


def production_problems() -> list:
    """Settings that would make production unsafe (the app refuses to start).
    Whether an admin can be created is checked at start-up against the
    database (auth.init_db): it's only needed while there is no admin."""
    problems = []
    if IS_PRODUCTION and COOKIE_SECURE in ("false", "0", "no"):
        problems.append("COOKIE_SECURE=false would send the sign-in cookie without HTTPS - remove it")
    if IS_PRODUCTION and "*" in CORS_ALLOW_ORIGINS:
        problems.append('CORS_ALLOW_ORIGINS="*" lets any website call the API - list the exact origins or leave it empty')
    return problems


def production_warnings() -> list:
    """What works but probably isn't meant (logged on start)."""
    warnings = []
    if IS_PRODUCTION and not MONGODB_URI:
        warnings.append("MONGODB_URI isn't set - accounts and saved scores live on the container's disk "
                        "and are lost on redeploy unless a persistent volume is mounted at backend/data")
    if IS_PRODUCTION and not KOBO_LINK_KEY:
        warnings.append("KOBO_LINK_KEY isn't set - nobody can link a KoboToolbox account or submit forms to one")
    return warnings
