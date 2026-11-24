import base64
import hashlib
import json
import logging
import re
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime
from io import BytesIO
from typing import List, Optional, Tuple
from urllib.parse import quote, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (
    ai_client,
    auth,
    docx_export,
    excel_loader,
    indicator_bank_loader,
    kobo,
    kobo_accounts,
    kobo_scoring,
    localization,
    ollama_split,
    ollama_translate,
    pre_post_export,
    questionnaire_export,
    scoring,
    storage,
    xlsform_adapter,
)
from .xlsform_export import XLSFormValidationError, build_xlsform_workbook
from .config import (
    ADMIN_PASSWORD,
    ADMIN_PASSWORD_HASH,
    AI_USER_REQUESTS_PER_MINUTE,
    BASE_DIR,
    COOKIE_SECURE,
    CORS_ALLOW_ORIGINS,
    IS_PRODUCTION,
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_MB,
    SESSION_DAYS,
    production_problems,
    production_warnings,
)
from .indicator_models import (
    IndicatorGroupSummary,
    IndicatorQuestion,
    IndicatorSummary,
    QuestionLogic,
    QuestionnaireRequest,
    SectorSummary,
)
from .models import AssessmentResult, AssessmentSubmission, GroupDetail, GroupSummary

log = logging.getLogger("amel")

# The pages and assets the app serves (index.html, css/, js/, img/).
FRONTEND_DIR = BASE_DIR.parent


def _prepare_accounts() -> None:
    """Opens the accounts storage and creates the admin if there is none yet."""
    auth.init_db()
    if auth.admin_created:
        log.warning("Created the admin account %r. You can now remove ADMIN_PASSWORD / ADMIN_PASSWORD_HASH "
                    "from the environment - it is never used again.", auth.ADMIN_USERNAME.strip())
    elif ADMIN_PASSWORD or ADMIN_PASSWORD_HASH:
        log.warning("ADMIN_PASSWORD / ADMIN_PASSWORD_HASH is set but the admin account already exists, so it "
                    "isn't used (an existing admin is never overwritten) - remove it from the environment.")


@asynccontextmanager
async def _lifespan(_app):
    # Unsafe production settings, or no admin and nothing to create one from:
    # refuse to start, with the reason in the log, instead of running half set up.
    problems = production_problems()
    if problems:
        raise RuntimeError("Can't start in production: " + "; ".join(problems))
    for warning in production_warnings():
        log.warning(warning)
    try:
        await run_in_threadpool(_prepare_accounts)
    except auth.SetupError as error:
        raise RuntimeError(f"Can't start: {error}") from None
    except Exception as error:  # the database is down: start anyway, pages answer 503 until it's back
        log.warning("Can't reach the accounts storage at start-up (%s) - retrying on each request.",
                    type(error).__name__)
    yield


app = FastAPI(
    lifespan=_lifespan,
    title="Livelihood Program Survey Management API",
    description="Serves sectors, indicator groups, indicators and questions parsed from the reference workbook, and generates downloadable .xlsx questionnaires from a chosen set of questions.",
    version="1.0.0",
    # No public API explorer in production.
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)

# Only for a separate frontend on another site (none by default - the app
# serves its own pages). Sign-in cookies are never sent to "*".
if CORS_ALLOW_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOW_ORIGINS,
        allow_credentials="*" not in CORS_ALLOW_ORIGINS,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# ---------------------------------------------------------------- sign-in
# Every page and API call needs a signed-in, approved account, except the
# sign-in page itself, what it loads (css/js/img) and the sign-in API.
_PUBLIC_PATHS = {
    "/login.html", "/health", "/health/ready", "/api/auth/login", "/api/auth/signup", "/api/auth/logout",
    "/api/auth/reset-request", "/api/auth/reset-complete",
}
_PUBLIC_PREFIXES = ("/css/", "/js/", "/img/")


def _is_public(path: str) -> bool:
    if ".." in path or "\\" in path:
        return False
    return path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES)


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or (_is_public(path) and path != "/login.html"):
        return await call_next(request)

    try:
        user = await run_in_threadpool(auth.user_for_session, request.cookies.get(auth.SESSION_COOKIE))
    except auth.SetupError as error:
        log.error("Setup incomplete: %s", error)
        return JSONResponse({"detail": "The app isn't set up yet - the administrator has to finish its settings."},
                            status_code=503)
    except Exception:  # the database is down - say so instead of a bare 500
        log.exception("Can't check the session")
        return JSONResponse({"detail": "The database can't be reached right now - try again in a moment."}, status_code=503)
    if path == "/login.html":
        # Already signed in: straight to the app.
        return RedirectResponse("/", status_code=303) if user else await call_next(request)
    if user is None:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Please sign in again."}, status_code=401)
        target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login.html?next={quote(target)}", status_code=303)
    if path.lower() == "/admin.html" and user["role"] != "admin":
        return RedirectResponse("/", status_code=303)
    request.state.user = user
    response = await call_next(request)
    if path == "/" or path.endswith(".html"):
        # Never shown from the browser's cache: after signing out (or as
        # another user) every page has to come back through this check.
        response.headers["Cache-Control"] = "no-store"
    return response


# ---- cross-site request forgery
# The session cookie is SameSite=Lax, and on top of that anything that
# changes data has to come from this site's own pages: a browser always says
# where a cross-site request comes from (Origin, or at least Referer), so one
# naming another site is refused. Requests with neither (scripts, curl) can't
# carry the victim's cookie in the first place.
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _origin_of(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}".lower() if parsed.scheme and parsed.netloc else ""


_TRUSTED_ORIGINS = {_origin_of(origin) for origin in CORS_ALLOW_ORIGINS} | (
    {_origin_of(ai_client.APP_PUBLIC_URL)} if ai_client.APP_PUBLIC_URL else set())


def _from_this_site(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return True
    if source == "null":
        return False
    origin = _origin_of(source)
    hosts = {request.headers.get("host", "").lower(), request.headers.get("x-forwarded-host", "").lower()} - {""}
    return urlparse(origin).netloc in hosts or origin in _TRUSTED_ORIGINS


@app.middleware("http")
async def reject_cross_site(request: Request, call_next):
    if request.method in _UNSAFE_METHODS and not _from_this_site(request):
        return JSONResponse({"detail": "Request blocked: it didn't come from this site's pages."}, status_code=403)
    return await call_next(request)


# ---- content security policy
# Scripts only from this site, plus the small inline scripts the pages carry
# (allowed by hash, read from the pages at start - so editing one keeps
# working after a restart). Fonts come from Google Fonts.
def _inline_script_hashes() -> List[str]:
    hashes = set()
    for page in FRONTEND_DIR.glob("*.html"):
        for body in re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S):
            body = body.replace("\r\n", "\n").replace("\r", "\n")  # as the browser reads it
            hashes.add("'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode() + "'")
    return sorted(hashes)


CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' " + " ".join(_inline_script_hashes()),
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: blob:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


def _cookie_secure(request: Request) -> bool:
    """HTTPS-only sign-in cookie. Behind the cloud's proxy the request says
    https when uvicorn runs with --proxy-headers (see the Dockerfile)."""
    if COOKIE_SECURE in ("true", "1", "yes"):
        return True
    if COOKIE_SECURE in ("false", "0", "no"):
        return False
    return request.url.scheme == "https"


class Credentials(BaseModel):
    username: str = Field("", max_length=200)
    password: str = Field("", max_length=500)


def _require_admin(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user or user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Only the admin can do this.")
    return user


@app.post("/api/auth/login")
def sign_in(credentials: Credentials, request: Request, response: Response):
    address = request.client.host if request.client else "unknown"
    try:
        token = auth.login(credentials.username, credentials.password, address)
    except auth.TooManyAttempts as error:
        raise HTTPException(status_code=429, detail=str(error))
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    response.set_cookie(
        auth.SESSION_COOKIE, token,
        max_age=SESSION_DAYS * 24 * 3600, httponly=True, samesite="lax",
        secure=_cookie_secure(request), path="/",
    )
    # No Clear-Site-Data here: pages are no-store already, and browsers can
    # take up to a minute clearing their whole cache for that header.
    return {"status": "signed-in"}


@app.post("/api/auth/signup", status_code=201)
def request_access(credentials: Credentials, request: Request):
    """Always a pending "user" for the admin to approve - only the username
    and password are read from the request."""
    try:
        auth.request_access(credentials.username, credentials.password, _address(request))
    except auth.TooManyAttempts as error:
        raise HTTPException(status_code=429, detail=str(error))
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"status": "pending"}


@app.post("/api/auth/logout")
def sign_out(request: Request, response: Response):
    auth.logout(request.cookies.get(auth.SESSION_COOKIE))
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"status": "signed-out"}


class PasswordChange(BaseModel):
    current_password: str = Field("", max_length=500)
    new_password: str = Field("", max_length=500)


@app.post("/api/auth/password")
def change_password(change: PasswordChange, request: Request):
    try:
        auth.change_password(request.cookies.get(auth.SESSION_COOKIE), change.current_password, change.new_password)
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"status": "changed"}


class ResetRequest(BaseModel):
    username: str = Field("", max_length=200)


class ResetCompletion(BaseModel):
    username: str = Field("", max_length=200)
    code: str = Field("", max_length=64)
    new_password: str = Field("", max_length=500)


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.post("/api/auth/reset-request")
def request_password_reset(body: ResetRequest, request: Request):
    """Forgot password: asks the admin, returns the code needed afterwards."""
    try:
        code = auth.request_reset(body.username, _address(request))
    except auth.TooManyAttempts as error:
        raise HTTPException(status_code=429, detail=str(error))
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"status": "pending", "code": code}


@app.post("/api/auth/reset-complete")
def complete_password_reset(body: ResetCompletion, request: Request):
    try:
        auth.complete_reset(body.username, body.code, body.new_password, _address(request))
    except auth.TooManyAttempts as error:
        raise HTTPException(status_code=429, detail=str(error))
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"status": "changed"}


@app.get("/api/auth/me")
def who_am_i(request: Request):
    user = request.state.user
    me = {"username": user["username"], "role": user["role"]}
    if user["role"] == "admin":
        me["pending"] = auth.pending_count()
    return me


@app.get("/api/users")
def list_accounts(request: Request):
    _require_admin(request)
    return {"users": auth.list_users(), "resets": auth.list_resets()}


def _decide_reset(request: Request, reset_id: int, status: str) -> dict:
    admin = _require_admin(request)
    try:
        auth.decide_reset(reset_id, status, admin["username"])
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return {"status": status}


@app.post("/api/resets/{reset_id}/approve")
def approve_reset(reset_id: int, request: Request):
    return _decide_reset(request, reset_id, "approved")


@app.post("/api/resets/{reset_id}/decline")
def decline_reset(reset_id: int, request: Request):
    return _decide_reset(request, reset_id, "declined")


def _decide(request: Request, user_id: int, status: str) -> dict:
    admin = _require_admin(request)
    try:
        return auth.set_status(user_id, status, admin["username"])
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))


@app.post("/api/users/{user_id}/approve")
def approve_account(user_id: int, request: Request):
    return _decide(request, user_id, "approved")


@app.post("/api/users/{user_id}/decline")
def decline_account(user_id: int, request: Request):
    return _decide(request, user_id, "declined")


@app.delete("/api/users/{user_id}")
def delete_account(user_id: int, request: Request):
    _require_admin(request)
    try:
        auth.delete_user(user_id)
    except auth.AuthError as error:
        raise HTTPException(status_code=400, detail=str(error))
    kobo_scoring.delete_workspace(user_id)
    return {"status": "deleted"}


# ---------------------------------------------------------------- KoboToolbox account

class KoboLink(BaseModel):
    server: str = Field("", max_length=200)
    api_key: str = Field("", max_length=200)


@app.get("/api/kobo-account")
def kobo_account_status(request: Request):
    return kobo_accounts.status(request.state.user["id"])


@app.put("/api/kobo-account")
def link_kobo_account(body: KoboLink, request: Request):
    """Links the signed-in person's own account; nobody else's can be set."""
    try:
        kobo_accounts.link(request.state.user["id"], body.server, body.api_key)
    except kobo_accounts.NotSetUp as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except kobo.KoboError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return kobo_accounts.status(request.state.user["id"])


@app.delete("/api/kobo-account")
def unlink_kobo_account(request: Request):
    kobo_accounts.unlink(request.state.user["id"])
    return kobo_accounts.status(request.state.user["id"])


def _kobo_account(request: Request) -> kobo.Account:
    """The account this person's forms go to. 409 when none is linked - the
    pages then offer the Kobo account page."""
    try:
        return kobo_accounts.account_for(request.state.user["id"])
    except kobo_accounts.NotLinked as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except kobo_accounts.NotSetUp as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/health")
def health():
    """Liveness: the process answers."""
    return {"status": "ok"}


@app.get("/health/ready")
def ready():
    """Readiness: storage reachable (MongoDB when configured). Says which AI
    is set up, never any secret."""
    problem = storage.ping()
    body = {
        "status": "ok" if problem is None else "unavailable",
        "storage": "mongodb" if storage.using_mongo() else "local",
        "ai": ai_client.describe(),
    }
    if problem is not None:
        body["storage_error"] = problem
        return JSONResponse(body, status_code=503)
    return body


# ---------------------------------------------------------------- uploads

_MAX_UPLOAD_BYTES = int(MAX_UPLOAD_MB * 1024 * 1024)


async def _read_limited(upload: UploadFile) -> bytes:
    """An uploaded file's bytes, refused when it's bigger than MAX_UPLOAD_MB."""
    if upload.size is not None and upload.size > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f'"{upload.filename}" is bigger than {MAX_UPLOAD_MB:g} MB.')
    data = await upload.read(_MAX_UPLOAD_BYTES + 1)
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f'"{upload.filename}" is bigger than {MAX_UPLOAD_MB:g} MB.')
    return data


# ---------------------------------------------------------------- AI requests per person

_ai_windows = {}


def _limit_ai(request: Request) -> None:
    """At most AI_USER_REQUESTS_PER_MINUTE AI actions a minute per person, so
    one person can't use up everyone's free AI requests."""
    user = getattr(request.state, "user", None) or {}
    key = user.get("username") or (request.client.host if request.client else "unknown")
    window = _ai_windows.setdefault(key, ai_client.Window(AI_USER_REQUESTS_PER_MINUTE, 60))
    wait = window.take()
    if wait is not None:
        raise HTTPException(status_code=429, detail=f"Too many AI requests - try again in {int(wait) + 1} seconds.")


def _ai_http_error(error: ai_client.AIError) -> HTTPException:
    status = 429 if isinstance(error, ai_client.AIRateLimited) else 502
    return HTTPException(status_code=status, detail=str(error))


@app.get("/api/groups", response_model=List[GroupSummary])
def list_groups():
    """All beneficiary groups (forms), as parsed from the reference workbook."""
    return excel_loader.get_groups()


@app.get("/api/groups/{group_id}", response_model=GroupDetail)
def get_group(group_id: str):
    """Full detail for one group: its sections, questions, options and vulnerability bands."""
    group = excel_loader.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    return group


@app.post("/api/groups/{group_id}/assess", response_model=AssessmentResult)
def assess_group(group_id: str, submission: AssessmentSubmission):
    """Scores a set of answers against one group's questions."""
    group = excel_loader.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail=f"Group '{group_id}' not found")
    return scoring.compute_assessment(group, submission)


@app.get("/api/sectors", response_model=List[SectorSummary])
def list_sectors():
    """All sectors found in the Question Bank workbook, read from its
    SQLite mirror (see question_bank_db.py)."""
    return indicator_bank_loader.get_sectors()


@app.get("/api/sectors/{sector_id}/indicator-groups", response_model=List[IndicatorGroupSummary])
def list_indicator_groups(sector_id: str):
    """The indicator groups that belong to one sector."""
    if indicator_bank_loader.get_sector(sector_id) is None:
        raise HTTPException(status_code=404, detail=f"Sector '{sector_id}' not found")
    return indicator_bank_loader.get_indicator_groups(sector_id)


@app.get("/api/indicator-groups/{group_id}/questions", response_model=List[IndicatorQuestion])
def list_indicator_questions(group_id: str):
    """The questions in one indicator group, with answer choices parsed from the workbook."""
    if indicator_bank_loader.get_indicator_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Indicator group '{group_id}' not found")
    return indicator_bank_loader.get_questions(group_id)


@app.get("/api/indicator-groups/{group_id}/indicators", response_model=List[IndicatorSummary])
def list_indicators(group_id: str):
    """The distinct indicators within one indicator group."""
    if indicator_bank_loader.get_indicator_group(group_id) is None:
        raise HTTPException(status_code=404, detail=f"Indicator group '{group_id}' not found")
    return indicator_bank_loader.get_indicators(group_id)


@app.get("/api/indicators/{indicator_id}/questions", response_model=List[IndicatorQuestion])
def list_questions_for_indicator(indicator_id: str):
    """The questions for one indicator, each already carrying its suggested answer choices."""
    if indicator_bank_loader.get_indicator(indicator_id) is None:
        raise HTTPException(status_code=404, detail=f"Indicator '{indicator_id}' not found")
    return indicator_bank_loader.get_questions_by_indicator(indicator_id)


def _load_selection(payload: QuestionnaireRequest):
    """Common validation + lookups shared by every /api/questionnaire/generate*
    endpoint: the selected questions (in the order requested) plus sector
    and indicator-group id -> name maps for display, all localized to the
    requested language (English, Arabic, or both) before any export
    builder sees them."""
    if not payload.question_ids:
        raise HTTPException(status_code=400, detail="Select at least one question.")

    questions = indicator_bank_loader.get_questions_by_ids(payload.question_ids)
    if not questions:
        raise HTTPException(status_code=404, detail="None of the selected questions were found.")
    questions = [localization.localize_question(q, payload.language) for q in questions]

    sectors = indicator_bank_loader.get_sectors()
    sector_names = {s.id: localization.pick(s.name, s.name_ar, payload.language) for s in sectors}
    group_names = {
        g.id: localization.pick(g.name, g.name_ar, payload.language)
        for s in sectors
        for g in indicator_bank_loader.get_indicator_groups(s.id)
    }
    return questions, sector_names, group_names


def _load_selection_raw(payload: QuestionnaireRequest):
    """Like _load_selection(), but skips localizing text into one
    language/merged string - used only by the Kobo XLSForm builder, which
    needs English and Arabic kept *separate* so a "both" export can use
    Kobo's own language switcher (see xlsform_adapter.bilingual()) instead
    of showing both languages stacked together in one label."""
    if not payload.question_ids:
        raise HTTPException(status_code=400, detail="Select at least one question.")

    questions = indicator_bank_loader.get_questions_by_ids(payload.question_ids)
    if not questions:
        raise HTTPException(status_code=404, detail="None of the selected questions were found.")

    sectors = indicator_bank_loader.get_sectors()
    group_names = {
        g.id: (g.name, g.name_ar) for s in sectors for g in indicator_bank_loader.get_indicator_groups(s.id)
    }
    return questions, group_names


def _file_response(data: bytes, filename: str, media_type: str) -> StreamingResponse:
    return StreamingResponse(
        BytesIO(data),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@app.post("/api/questionnaire/generate")
def generate_questionnaire(payload: QuestionnaireRequest):
    """Builds a downloadable .xlsx questionnaire from the selected questions.
    A respondent fills out a form in one language at a time, so "both" isn't
    one bilingual workbook here - it's two separate, single-language
    workbooks (English and Arabic), zipped together into one download."""
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"

    if payload.language == "both":
        en_questions, en_sectors, en_groups = _load_selection(payload.model_copy(update={"language": "en"}))
        ar_questions, ar_sectors, ar_groups = _load_selection(payload.model_copy(update={"language": "ar"}))
        en_bytes = questionnaire_export.build_workbook(en_questions, en_sectors, en_groups)
        ar_bytes = questionnaire_export.build_workbook(ar_questions, ar_sectors, ar_groups)

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"questionnaire-english-{stamp}.xlsx", en_bytes)
            zf.writestr(f"questionnaire-arabic-{stamp}.xlsx", ar_bytes)
        return _file_response(buffer.getvalue(), f"questionnaire-{stamp}.zip", "application/zip")

    questions, sector_names, group_names = _load_selection(payload)
    xlsx_bytes = questionnaire_export.build_workbook(questions, sector_names, group_names)
    return _file_response(xlsx_bytes, f"questionnaire-{stamp}.xlsx", _XLSX_MEDIA_TYPE)


def _build_xlsform_bytes(payload: QuestionnaireRequest) -> bytes:
    """Shared by generate-xlsform (download) and submit-kobo (direct
    upload): converts the selected questions into XLSForm bytes, following
    the XLSForm standard (https://xlsform.org)."""
    questions, group_names = _load_selection_raw(payload)
    try:
        nodes = xlsform_adapter.questions_to_xlsform_nodes(
            questions, group_names, logic=payload.logic, language=payload.language
        )
        nodes = xlsform_adapter.with_respondent_name(nodes, payload.language)
        return build_xlsform_workbook(
            nodes,
            form_title="Livelihood Program Survey Management export",
            form_id=f"questionnaire_{datetime.now():%Y%m%d_%H%M%S}",
            version=f"{datetime.now():%Y%m%d%H%M}",
            languages=xlsform_adapter.kobo_languages(payload.language),
        )
    except XLSFormValidationError as error:
        raise HTTPException(status_code=422, detail="; ".join(error.errors)) from error


@app.post("/api/questionnaire/generate-xlsform")
def generate_xlsform(payload: QuestionnaireRequest):
    """Builds a KoboToolbox-importable XLSForm (.xlsx) from the selected
    questions, following the XLSForm standard (https://xlsform.org):
    a "survey" sheet, a "choices" sheet, and a "settings" sheet."""
    xlsx_bytes = _build_xlsform_bytes(payload)
    filename = f"xlsform-{datetime.now():%Y%m%d-%H%M%S}.xlsx"
    return _file_response(xlsx_bytes, filename, _XLSX_MEDIA_TYPE)


@app.post("/api/questionnaire/submit-kobo")
def submit_to_kobo(payload: QuestionnaireRequest, request: Request):
    """Builds the XLSForm from the selected questions and submits it
    directly into the user's KoboToolbox account as a new draft project."""
    account = _kobo_account(request)
    xlsx_bytes = _build_xlsform_bytes(payload)
    filename = f"xlsform-{datetime.now():%Y%m%d-%H%M%S}.xlsx"
    try:
        return kobo.submit_xlsform(account, xlsx_bytes, filename)
    except kobo.KoboError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


@app.post("/api/questionnaire/generate-docx")
def generate_docx(payload: QuestionnaireRequest):
    """Builds a downloadable .docx questionnaire from the selected questions."""
    questions, sector_names, group_names = _load_selection(payload)
    docx_bytes = docx_export.build_document(questions, sector_names, group_names)
    filename = f"questionnaire-{datetime.now():%Y%m%d-%H%M%S}.docx"
    return _file_response(
        docx_bytes, filename, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )


@app.post("/api/questionnaire/generate-pdf")
def generate_pdf(payload: QuestionnaireRequest):
    """Builds a downloadable .pdf questionnaire from the selected questions.
    PDF uses fpdf2's built-in Latin-1-only fonts, which can't render Arabic
    text - Excel, Word and XLSForm all support it fine."""
    if payload.language != "en":
        raise HTTPException(
            status_code=422,
            detail="PDF export currently only supports English. Choose Excel or Word for Arabic.",
        )
    questions, sector_names, group_names = _load_selection(payload)
    from . import pdf_export  # loaded on the first PDF only - keeps start-up and memory down

    pdf_bytes = pdf_export.build_pdf(questions, sector_names, group_names)
    filename = f"questionnaire-{datetime.now():%Y%m%d-%H%M%S}.pdf"
    return _file_response(pdf_bytes, filename, "application/pdf")


def _saved_scores(user_id: int) -> dict:
    """This user's saved scores as two separate things: the uploaded
    workbook, and the answers they typed."""
    saved_file = None
    reference = kobo_scoring.find_reference(user_id)
    if reference is not None:
        try:
            file_bytes, meta = reference
            rules, _lookup, warnings = kobo_scoring.parse_scoring_rules(file_bytes)
            saved_file = {
                "filename": meta.get("original_filename") or "scoring-reference.xlsx",
                "uploaded_at": meta.get("uploaded_at"),
                "rules": rules,
                "warnings": warnings,
            }
        except kobo_scoring.ScoringError:
            pass
    return {"file": saved_file, "added": kobo_scoring.load_added_scores(user_id)}


@app.post("/api/scoring/rules-preview")
async def preview_scoring_rules(file: UploadFile = File(...)):
    """Reads the scores out of an uploaded workbook, to show in the Add
    Score popup. Nothing is saved until the user presses Done (see
    save_scoring)."""
    file_bytes = await _read_limited(file)
    try:
        rules, _lookup, warnings = kobo_scoring.parse_scoring_rules(file_bytes)
    except kobo_scoring.ScoringError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"rules": rules, "warnings": warnings}


@app.post("/api/scoring/save")
async def save_scoring(
    request: Request,
    added: str = Form("[]"),
    remove_file: bool = Form(False),
    file: Optional[UploadFile] = File(None),
):
    """The Add Score popup's Done: saves the typed answers, and replaces or
    removes the saved workbook only if `file` / `remove_file` says so - a
    saved workbook is otherwise left exactly as it was uploaded. Everything
    is checked before anything is written. Like everything saved for
    scoring, it's in the user's own workspace: nobody else's changes."""
    user_id = request.state.user["id"]
    try:
        rows = json.loads(added)
    except json.JSONDecodeError as error:
        raise HTTPException(status_code=400, detail="Send the answers as a list of rows.") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise HTTPException(status_code=400, detail="Send the answers as a list of rows.")
    file_bytes = await _read_limited(file) if file else None
    try:
        clean = kobo_scoring.clean_added_scores(rows)
        if file_bytes is not None:
            kobo_scoring.parse_scoring_rules(file_bytes)
    except kobo_scoring.ScoringError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    kobo_scoring.save_added_scores(clean, user_id)
    if file_bytes is not None:
        kobo_scoring.save_reference(file_bytes, file.filename or "scoring-reference.xlsx", user_id)
    elif remove_file:
        kobo_scoring.delete_reference(user_id)
    return _saved_scores(user_id)


@app.get("/api/scoring/reference")
def get_scoring_reference(request: Request):
    """Returns the saved workbook and typed answers, so the page can restore
    them on load instead of asking for them again every visit."""
    return _saved_scores(request.state.user["id"])


@app.delete("/api/scoring/reference")
def delete_scoring_reference(request: Request):
    """Deletes the user's saved workbook, if any. Typed answers are kept."""
    kobo_scoring.delete_reference(request.state.user["id"])
    return _saved_scores(request.state.user["id"])


@app.delete("/api/scoring/added")
def delete_added_scores(request: Request):
    """Deletes the user's typed answers, if any. The saved workbook is kept."""
    kobo_scoring.delete_added_scores(request.state.user["id"])
    return _saved_scores(request.state.user["id"])


@app.post("/api/scoring/responses-preview")
async def preview_scoring_responses(file: UploadFile = File(...)):
    """Reads an uploaded responses workbook (one row per respondent) and
    returns its questions and first rows, so the page can show what will
    be scored."""
    try:
        questions, submissions = kobo_scoring.read_responses(await _read_limited(file))
    except kobo_scoring.ScoringError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {
        "columns": [q["label"] for q in questions],
        "rows": [{q["label"]: sub.get(q["name"]) for q in questions} for sub in submissions[:10]],
        "respondents": len(submissions),
    }


@app.post("/api/scoring/calculate")
async def calculate_scoring(request: Request, file: UploadFile = File(...)):
    """Scores an uploaded responses workbook (one row per respondent, one
    column per question) against the user's saved workbook and typed answers,
    and returns both a preview of the results and the downloadable workbook
    (base64-encoded, so the whole result comes back in one round trip)."""
    try:
        questions, submissions = kobo_scoring.read_responses(await _read_limited(file))
        lookup, warnings = kobo_scoring.load_scoring_lookup(request.state.user["id"])
    except kobo_scoring.ScoringError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    result = kobo_scoring.calculate_scores(questions, submissions, lookup)
    xlsx_bytes = kobo_scoring.build_results_workbook(result["columns"], result["rows"])

    return {
        "columns": result["columns"],
        "rows_preview": result["rows"][:20],
        "row_count": len(result["rows"]),
        "unmatched": result["unmatched"][:50],
        "summary": result["summary"],
        "warnings": warnings,
        "filename": f"scored-results-{datetime.now():%Y%m%d-%H%M%S}.xlsx",
        "xlsx_base64": base64.b64encode(xlsx_bytes).decode("ascii"),
    }


# ---------------------------------------------------------------------------
# Pre/Post (Immediate Generation): one-off Excel/Word/PDF uploads straight to
# Kobo XLSForms. Every endpoint takes one `file` or several `files` - with
# several, question ids carry their file's number ("f2_row3", see
# pre_post_export._parse_uploads) and the page starts with one form per file.
# Nothing here is saved - the files live only for the duration of each
# request, and none of these write to the question bank or any database.
# ---------------------------------------------------------------------------


async def _read_uploads(file: Optional[UploadFile], files: Optional[List[UploadFile]]) -> List[Tuple[bytes, str]]:
    picked = ([file] if file else []) + list(files or [])
    if not picked:
        raise HTTPException(status_code=422, detail="Upload at least one file.")
    if len(picked) > MAX_UPLOAD_FILES:
        raise HTTPException(status_code=422, detail=f"Upload at most {MAX_UPLOAD_FILES} files at once.")
    return [(await _read_limited(upload), upload.filename or "upload") for upload in picked]


@app.post("/api/pre-post/preview")
async def pre_post_preview(file: Optional[UploadFile] = File(None), files: Optional[List[UploadFile]] = File(None)):
    """Parses the upload(s) and returns what was found, for the page to show
    before the person commits to generating or submitting anything - both
    languages per question, the file each came from, plus `language`, the
    one detected from the files (the starting value of the page's EN / AR /
    EN+AR buttons)."""
    uploads = await _read_uploads(file, files)
    try:
        language, questions = pre_post_export.preview_uploads(uploads)
    except pre_post_export.PrePostParseError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {
        "questions": questions,
        "count": len(questions),
        "language": language,
        "files": [{"name": name, "title": pre_post_export.file_stem(name)} for _bytes, name in uploads],
    }


def _parse_pre_post_edits(order: str, logic: str):
    """`order`/`logic` are JSON strings carrying whatever reordering and
    skip-logic/"Other" edits were made in the browser after the initial
    preview (see js/pre-post.js's logicPayload()) - same shape the main
    builder already sends as QuestionnaireRequest.logic, just delivered as
    form fields since this endpoint takes a file upload, not JSON body."""
    try:
        order_list = json.loads(order) if order else []
        logic_raw = json.loads(logic) if logic else {}
        logic_map = {qid: QuestionLogic(**rules) for qid, rules in logic_raw.items()}
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail="Malformed order/logic data.") from error
    return order_list, logic_map


def _parse_translations(translations) -> dict:
    """English question id -> Arabic question id, from "Separate forms with
    AI" pairing a document's English and Arabic versions (JSON string or dict)."""
    try:
        parsed = json.loads(translations or "{}") if isinstance(translations, str) else (translations or {})
        return {str(en): str(ar) for en, ar in parsed.items()}
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(status_code=422, detail="Malformed translations data.") from error


def _parse_filled(filled) -> dict:
    """The page's AI translations: question id -> {"text_ar": ..., "choices_ar": [...], ...}."""
    try:
        parsed = json.loads(filled or "{}") if isinstance(filled, str) else (filled or {})
        return {str(qid): dict(fields) for qid, fields in parsed.items()}
    except (ValueError, TypeError, AttributeError) as error:
        raise HTTPException(status_code=422, detail="Malformed translation data.") from error


def _pre_post_language(language: str):
    """The page's EN / AR / EN+AR pick; empty means detect it from the file."""
    if not language:
        return None
    if language not in ("en", "ar", "both"):
        raise HTTPException(status_code=422, detail="language must be en, ar or both.")
    return language


def _build_one_pre_post_form(uploads, order: str, logic: str, language: str, translations: str, filled: str) -> bytes:
    order_list, logic_map = _parse_pre_post_edits(order, logic)
    try:
        return pre_post_export.build_xlsform_from_uploads(
            uploads, order=order_list, logic=logic_map,
            language=_pre_post_language(language), translations=_parse_translations(translations),
            filled=_parse_filled(filled),
        )
    except pre_post_export.PrePostParseError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except XLSFormValidationError as error:
        raise HTTPException(status_code=422, detail="; ".join(error.errors)) from error


@app.post("/api/pre-post/generate-xlsform")
async def pre_post_generate_xlsform(
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    order: str = Form("[]"),
    logic: str = Form("{}"),
    language: str = Form(""),
    translations: str = Form("{}"),
    filled: str = Form("{}"),
):
    """Builds one downloadable KoboToolbox XLSForm straight from the upload(s)."""
    uploads = await _read_uploads(file, files)
    xlsx_bytes = _build_one_pre_post_form(uploads, order, logic, language, translations, filled)
    filename = f"pre-post-{datetime.now():%Y%m%d-%H%M%S}.xlsx"
    return _file_response(xlsx_bytes, filename, _XLSX_MEDIA_TYPE)


@app.post("/api/pre-post/submit-kobo")
async def pre_post_submit_kobo(
    request: Request,
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    order: str = Form("[]"),
    logic: str = Form("{}"),
    language: str = Form(""),
    translations: str = Form("{}"),
    filled: str = Form("{}"),
):
    """Builds one XLSForm from the upload(s) and submits it directly into the
    user's KoboToolbox account as a new draft project."""
    account = await run_in_threadpool(_kobo_account, request)
    uploads = await _read_uploads(file, files)
    xlsx_bytes = _build_one_pre_post_form(uploads, order, logic, language, translations, filled)
    filename = f"pre-post-{datetime.now():%Y%m%d-%H%M%S}.xlsx"
    try:
        return await run_in_threadpool(kobo.submit_xlsform, account, xlsx_bytes, filename)
    except kobo.KoboError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error


# ---- uploads -> several forms (one per file, or split by the local Ollama model) ----


@app.post("/api/pre-post/split")
async def pre_post_split(request: Request, file: Optional[UploadFile] = File(None), files: Optional[List[UploadFile]] = File(None)):
    """Asks the local Ollama model (gemma3) which separate forms each upload
    holds - e.g. women's and girls' pre- and post-tests, in English and
    Arabic - and returns {"forms": [{"title", "title_ar", "language",
    "question_ids", "translations", "file"}], "notes": [...]}. The page shows
    the result for review; nothing is generated or submitted yet."""
    _limit_ai(request)
    uploads = await _read_uploads(file, files)
    try:
        forms, notes = await run_in_threadpool(pre_post_export.split_uploads, uploads)
    except pre_post_export.PrePostParseError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ai_client.AIError as error:
        raise _ai_http_error(error) from error
    return {"forms": forms, "notes": notes, "model": ai_client.model_name()}


class TranslateItem(BaseModel):
    key: str = Field(..., max_length=600)
    text: str = Field("", max_length=4000)
    choices: List[str] = Field(default_factory=list, max_length=100)


class TranslateRequest(BaseModel):
    target: str = ""
    items: List[TranslateItem] = Field(default_factory=list, max_length=500)


@app.post("/api/pre-post/translate")
async def pre_post_translate(body: TranslateRequest, request: Request):
    """Translates questions/section titles the file is missing in the chosen
    language with the local Ollama model (gemma3). `items` are
    {"key", "text", "choices"}; returns {key: {"text", "choices"}} for the
    ones that came back right, plus how many didn't."""
    if body.target not in ("en", "ar"):
        raise HTTPException(status_code=422, detail="target must be en or ar.")
    if any(len(choice) > 1000 for item in body.items for choice in item.choices):
        raise HTTPException(status_code=422, detail="An answer choice is too long to translate.")
    items = [
        {"key": item.key, "text": item.text, "choices": list(item.choices)}
        for item in body.items
        if item.text.strip() or item.choices
    ]
    if not items:
        return {"items": {}, "failed": 0, "model": ai_client.model_name()}
    _limit_ai(request)
    try:
        results, failed = await run_in_threadpool(ollama_translate.translate, items, body.target)
    except ai_client.AIError as error:
        raise _ai_http_error(error) from error
    return {
        "items": {item["key"]: result for item, result in zip(items, results) if result},
        "failed": failed,
        "model": ai_client.model_name(),
    }


def _parse_pre_post_forms(forms: str) -> List[dict]:
    """`forms` is the page's JSON list of {"title", "question_ids",
    "translations"} - one per file or per split form, after any
    renaming/moving done in the browser."""
    try:
        parsed = json.loads(forms or "[]")
        cleaned = [
            {
                "title": str(form.get("title") or "").strip(),
                "question_ids": [str(qid) for qid in form["question_ids"]],
                "translations": _parse_translations(form.get("translations") or {}),
            }
            for form in parsed
        ]
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise HTTPException(status_code=422, detail="Malformed forms data.") from error
    cleaned = [form for form in cleaned if form["question_ids"]]
    if not cleaned:
        raise HTTPException(status_code=422, detail="There are no questions in any form.")
    return cleaned


def _build_pre_post_forms(uploads, forms: List[dict], logic_map: dict, language, filled: Optional[dict] = None) -> list:
    """[(title, xlsx filename, xlsx bytes)], one per form - every form is
    built (and validated) before anything is downloaded or submitted, so a
    problem in one form never leaves half the forms in KoboToolbox."""
    built, used = [], set()
    for number, form in enumerate(forms, start=1):
        title = form["title"] or f"Form {number}"
        ids = set(form["question_ids"])
        try:
            xlsx_bytes = pre_post_export.build_xlsform_from_uploads(
                uploads, order=form["question_ids"],
                logic={qid: rules for qid, rules in logic_map.items() if qid in ids},
                language=language, title=title, form_number=number, translations=form["translations"],
                filled=filled,
            )
        except pre_post_export.PrePostParseError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        except XLSFormValidationError as error:
            raise HTTPException(status_code=422, detail=f"{title}: " + "; ".join(error.errors)) from error
        stem = re.sub(r"[^\w\- ]+", "", title).strip().replace(" ", "_")[:60] or f"form-{number}"
        while stem in used:
            stem = f"{stem}_{number}"
        used.add(stem)
        built.append((title, f"{stem}.xlsx", xlsx_bytes))
    return built


@app.post("/api/pre-post/generate-xlsforms")
async def pre_post_generate_xlsforms(
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    forms: str = Form("[]"),
    logic: str = Form("{}"),
    language: str = Form(""),
    filled: str = Form("{}"),
):
    """One XLSForm per form, zipped together."""
    uploads = await _read_uploads(file, files)
    _order, logic_map = _parse_pre_post_edits("[]", logic)
    built = _build_pre_post_forms(uploads, _parse_pre_post_forms(forms), logic_map, _pre_post_language(language), _parse_filled(filled))
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for _title, filename, xlsx_bytes in built:
            zf.writestr(filename, xlsx_bytes)
    return _file_response(buffer.getvalue(), f"pre-post-forms-{datetime.now():%Y%m%d-%H%M%S}.zip", "application/zip")


@app.post("/api/pre-post/submit-kobo-forms")
async def pre_post_submit_kobo_forms(
    request: Request,
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    forms: str = Form("[]"),
    logic: str = Form("{}"),
    language: str = Form(""),
    filled: str = Form("{}"),
):
    """Submits every form as its own KoboToolbox draft project. Returns one
    {"title", "url", "asset_uid"} or {"title", "error"} per form."""
    account = await run_in_threadpool(_kobo_account, request)
    uploads = await _read_uploads(file, files)
    _order, logic_map = _parse_pre_post_edits("[]", logic)
    built = _build_pre_post_forms(uploads, _parse_pre_post_forms(forms), logic_map, _pre_post_language(language), _parse_filled(filled))
    results = []
    for title, filename, xlsx_bytes in built:
        try:
            created = await run_in_threadpool(kobo.submit_xlsform, account, xlsx_bytes, filename)
            results.append({"title": title, **created})
        except kobo.KoboError as error:
            results.append({"title": title, "error": str(error)})
    return {"results": results}


@app.post("/api/admin/reload")
def reload_data(request: Request):
    """Re-reads the workbook from disk, in case it was updated. Admin only:
    it's slow, and it changes what everyone sees."""
    _require_admin(request)
    excel_loader.reload_groups()
    indicator_bank_loader.reload_indicator_bank()
    return {
        "status": "reloaded",
        "groups": [g.id for g in excel_loader.get_groups()],
        "sectors": [s.id for s in indicator_bank_loader.get_sectors()],
    }


# Serves the static frontend (index.html, css/, js/, img/) from the project
# root so the page and the API share one origin - no CORS setup needed to
# use it. Must stay last: only requests that miss every route above fall
# through to this mount. Visit http://127.0.0.1:8000/ once the server is running.
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
