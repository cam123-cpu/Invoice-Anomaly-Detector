"""FastAPI service for many companies: login (rate limited), role-based access,
detection, reviewer feedback and an audit trail. Every request is scoped to the
company inside the caller's signed token.

Run:  uvicorn invoice_detector.api:create_app --factory
"""
import base64
import binascii
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import replace
from urllib.parse import quote
from datetime import date as Date
from importlib.resources import files
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import Settings
from .db import Conflict, Database, FlagsChanged
from .detection import (DEFAULT_CONFIG, RULE_WEIGHT, Anomaly, credit_links, detect, incomplete_checks, learned_weights, ml_available,
                        review_queue)
from .controls import ControlError, check_approver, check_reviewer, needs_second_approval
from .decisions import fix_steps, payment_decision, reopened_by, suggested_action
from .excel_out import XLSX, annotate, payment_file, review_report
from .explain import explain
from .importer import FIELDS, ID_PATTERN, FileProblem, convert, preview, read_table
from .samples import SAMPLES, build as build_sample
from .doc_samples import sample_docs, sample_zip
from .intake import DocumentIntake, IntakeError
from .accounts import AccountError, Accounts
from .mailer import from_settings as mailer_from_settings
from .isolation import CompanyGate, TooManyFiles, deadline_after, run_isolated
from .security import RateLimitError, TokenSigner, password_problem
from .textnorm import clean_text

MAX_BULK = 1000
MAX_BODY = 16 * 1024 * 1024   # an upload is at most 10 MB, about 13.4 MB once base64-encoded
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
SESSION_TTL = 3600
WEB = files("invoice_detector") / "web"
WEB_FILES = {"index.html": "text/html", "app.js": "text/javascript", "app.css": "text/css"}
# The web app loads nothing from other sites and never runs inline script, so a strict
# Content-Security-Policy blocks injected script even if some text slipped through.
APP_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
           "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
           "form-action 'self'; frame-ancestors 'none'")
# API answers are data, never pages: nothing in them may load or run anything.
API_CSP = "default-src 'none'; frame-ancestors 'none'"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class StrictModel(BaseModel):
    """Request bodies. Unknown fields are refused rather than silently ignored, so a client
    can't slip in extra ones (say "role" or "org_id") hoping some code path reads them."""
    model_config = ConfigDict(extra="forbid")


class BodyLimit:
    """Refuse oversized request bodies before anything reads them. Browsers always send
    Content-Length for the bodies this app uses; a body without one is refused (411)."""

    def __init__(self, app, max_bytes: int = MAX_BODY):
        self.app, self.max = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in SAFE_METHODS:
            headers = dict(scope["headers"])
            length = headers.get(b"content-length")
            problem = None
            if length is None and headers.get(b"transfer-encoding"):
                problem = (411, "Send a Content-Length header.")
            elif length is not None and (not length.isdigit() or int(length) > self.max):
                problem = (413, f"The request is larger than {self.max // (1024 * 1024)} MB.")
            if problem:
                body = ('{"detail": "%s"}' % problem[1]).encode()
                await send({"type": "http.response.start", "status": problem[0],
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


class LoginIn(StrictModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class InvoiceIn(StrictModel):
    id: str = Field(pattern=ID_PATTERN.pattern)
    vendor: str = Field(min_length=1, max_length=120)
    amount: float = Field(gt=0, lt=1e12)
    date: Date
    bank_account: str | None = Field(default=None, max_length=64)
    kind: Literal["invoice", "credit"] = "invoice"   # "credit" for a credit note; the amount stays positive
    reference: str | None = Field(default=None, max_length=64, pattern=ID_PATTERN.pattern)  # the invoice a credit applies to

    @field_validator("vendor")
    @classmethod
    def _plain_vendor(cls, value: str) -> str:
        """Stored the way it reads: NFKC, no zero-width or other invisible characters."""
        value = clean_text(value)
        if not value:
            raise ValueError("vendor is empty once invisible characters are removed")
        return value


class UserIn(StrictModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.@+-]{3,64}$")
    # Leave out for someone who will only use single sign-on (Microsoft, Google, ...).
    password: str | None = Field(default=None, min_length=12, max_length=256)
    role: Literal["admin", "accountant", "auditor"]


class SecondFactorIn(StrictModel):
    mfa_token: str = Field(min_length=1, max_length=2000)
    code: str = Field(min_length=6, max_length=40)


class CodeIn(StrictModel):
    code: str = Field(min_length=6, max_length=40)


class EnableIn(CodeIn):
    password: str | None = Field(default=None, max_length=200)


class DisableTwoFactorIn(StrictModel):
    password: str | None = Field(default=None, max_length=256)
    code: str = Field(min_length=6, max_length=40)


class ChangePasswordIn(StrictModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class ForgotIn(StrictModel):
    username: str = Field(min_length=1, max_length=64)


class ResetIn(StrictModel):
    token: str = Field(min_length=1, max_length=2000)
    new_password: str = Field(min_length=12, max_length=256)


class NewPasswordIn(StrictModel):
    new_password: str = Field(min_length=12, max_length=256)


class ReviewIn(StrictModel):
    verdict: Literal["confirmed", "dismissed"]
    # What happens to the payment. Leave out to use the suggestion (e.g. "do_not_pay" for a duplicate).
    action: Literal["pay", "hold", "do_not_pay"] | None = None
    note: str | None = Field(default=None, max_length=500)
    # Which flag the decision is about (default: the strongest). Learning counts only this one.
    because: str | None = Field(default=None, max_length=40, pattern=r"^[a-z_]+$")


class PaymentsIn(StrictModel):
    invoice_ids: list[str] = Field(min_length=1, max_length=500)
    reference: str | None = Field(default=None, max_length=120)   # e.g. the bank batch number


class FileIn(StrictModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=14_000_000)
    sheet: str | None = Field(default=None, max_length=100)


class MappedFileIn(FileIn):
    mapping: dict[str, str | None]
    date_order: Literal["MDY", "DMY"] = "MDY"
    # "point": 1,234.50; "comma": 1.234,50. Leave out to work it out from the amount column.
    decimal_style: Literal["point", "comma"] | None = None


class ImportIn(MappedFileIn):
    run_detection: bool = True


def attachment(data: bytes, filename: str, media_type: str) -> Response:
    """A file download. The plain filename is restricted to safe characters; the
    original name goes in the RFC 5987 field for browsers that support it."""
    plain = re.sub(r"[^A-Za-z0-9 ._-]", "_", filename)[:150] or "download.xlsx"
    disposition = f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(filename[:150])}"
    return Response(data, media_type=media_type, headers={"Content-Disposition": disposition,
                                                          "Cache-Control": "no-store"})


class SettingsIn(StrictModel):
    approval_threshold: float | None = Field(default=None, gt=0, lt=1e12)
    require_2fa: bool | None = None
    ai_extraction: bool | None = None


class AccessIn(StrictModel):
    enabled: bool


class DocumentIn(StrictModel):
    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=14_000_000)


class CheckedDocument(StrictModel):
    """One draft after a person checked it. The fields are what they confirmed."""
    draft: str = Field(min_length=1, max_length=8000)
    file: str | None = Field(default=None, max_length=255)
    id: str | None = Field(default=None, max_length=64)
    vendor: str | None = Field(default=None, max_length=200)
    date: str | None = Field(default=None, max_length=10)
    amount: float | None = Field(default=None, ge=0, lt=1e12)
    bank_account: str | None = Field(default=None, max_length=64)
    kind: Literal["invoice", "credit"] = "invoice"
    reference: str | None = Field(default=None, max_length=64)


class DocumentsImportIn(StrictModel):
    items: list[CheckedDocument] = Field(min_length=1, max_length=200)
    run_detection: bool = True


def create_app(settings: Settings | None = None, db: Database | None = None,
               accounts: Accounts | None = None, intake: DocumentIntake | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if db is None:
        db = Database.from_settings(settings)
        problem = db.privilege_problem()
        if problem and os.environ.get("ALLOW_PRIVILEGED_DATABASE") != "1":
            raise RuntimeError(f"The web server's DATABASE_URL connects with a role that {problem}, so the "
                               "database could not keep companies apart. Use the limited app role "
                               "(invoice_app); DATABASE_ADMIN_URL is only for the command line.")
    db.check_keys()  # refuse to start with encryption keys that don't match the data
    if not db.bank_index_current():
        if db.is_postgres:   # the app role can't change invoices; the owner connection must
            logging.getLogger("invoice_detector").warning(
                "Stored bank-account indexes are from an older version, so a reformatted account can "
                "look new. Run `python -m invoice_detector.cli migrate` with DATABASE_ADMIN_URL set.")
        else:
            db.reindex_bank_accounts()
    if not ml_available():
        logging.getLogger("invoice_detector").error(
            "scikit-learn could not be loaded, so the machine-learning check will NOT run. Every other check "
            "still does. Reinstall it (pip install scikit-learn); each detection run says so until then.")
    signer = TokenSigner(settings.secret_key)
    accounts = accounts or Accounts(db, signer, settings, mailer_from_settings(settings))
    intake = intake or DocumentIntake(db, signer, settings, isolate=settings.isolate_documents)
    bearer = HTTPBearer(auto_error=False)
    https = settings.public_url.startswith("https://")
    sso_cookie = "iad_sso"
    # The browser's session lives in an HttpOnly cookie, out of reach of page scripts. The
    # __Host- prefix makes browsers insist it is Secure, for this exact host, for every path.
    session_cookie = "__Host-iad_session" if https else "iad_session"

    docs = settings.api_docs
    app = FastAPI(title="Invoice Anomaly Detector", version="0.9.0",
                  docs_url="/docs" if docs else None, redoc_url=None,
                  openapi_url="/openapi.json" if docs else None)
    app.add_middleware(BodyLimit)
    app.state.db, app.state.signer, app.state.accounts = db, signer, accounts

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Say where the problem is, never echo the input: echoing it repeats whatever an
        # attacker sent, and some values (1e309 = infinity) can't even be written as JSON.
        problems = [{"loc": [str(part)[:60] for part in e.get("loc", ())][:6], "msg": str(e.get("msg", ""))[:200],
                     "type": str(e.get("type", ""))[:60]} for e in exc.errors()[:20]]
        return JSONResponse({"detail": problems}, status_code=422)

    @app.exception_handler(RecursionError)
    async def too_deep(request: Request, exc: RecursionError) -> JSONResponse:
        return JSONResponse({"detail": "The request is nested too deeply."}, status_code=400)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Logged in full on the server; the caller gets JSON with no internals.
        logging.getLogger("invoice_detector").exception("Unexpected error on %s %s", request.method, request.url.path)
        return JSONResponse({"detail": "Something went wrong on the server. It has been logged."}, status_code=500)

    def http_error(exc: AccountError) -> HTTPException:
        headers = {"X-Requires-2FA": "1"} if exc.requires_2fa else None
        return HTTPException(exc.status, exc.message, headers=headers)

    def client_ip(request: Request) -> str:
        # Behind a proxy, run uvicorn with --proxy-headers so this is the real address.
        return request.client.host if request.client else "unknown"

    def _user(request: Request, creds: HTTPAuthorizationCredentials | None, enforce_2fa: bool) -> dict:
        # Programs send "Authorization: Bearer ..."; the web app sends the session cookie.
        token = creds.credentials if creds else request.cookies.get(session_cookie)
        if not token:
            raise HTTPException(401, "Not authenticated")
        try:
            return accounts.authenticate(token, enforce_2fa=enforce_2fa)
        except AccountError as exc:
            raise http_error(exc) from None

    def current_user(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> dict:
        """The signed-in user. If their company requires two-factor and this session didn't
        use it, only the account pages (below) are reachable."""
        return _user(request, creds, enforce_2fa=True)

    def account_user(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> dict:
        """For the pages a user needs to set up two-factor or change their password."""
        return _user(request, creds, enforce_2fa=False)

    def start_session(request: Request, response: Response, result: dict) -> dict:
        """When a sign-in step produced an access token, put it in the session cookie.
        Programs get the token in the JSON as well. The web app (which marks its requests
        with X-Requested-With) does not: its scripts never hold a token at all, so there is
        nothing for an injected script to steal."""
        if isinstance(result, dict) and result.get("access_token"):
            response.set_cookie(session_cookie, result["access_token"], max_age=SESSION_TTL, path="/",
                                httponly=True, secure=https, samesite="strict")
            if request.headers.get("x-requested-with") == "fetch":
                result = {k: v for k, v in result.items() if k not in ("access_token", "token_type")}
                result["signed_in"] = True
        return result

    # Heavy or paid work, capped per company so one account can't monopolise the server.
    extract_limiter = db.limiter("extract", max_attempts=300, window=600, lockout=600)   # files read per 10 minutes
    explain_limiter = db.limiter("explain", max_attempts=30, window=3600, lockout=3600)  # AI summaries per hour
    export_limiter = db.limiter("export", max_attempts=30, window=600, lockout=600)      # annotated workbooks per 10 min

    detect_limiter = db.limiter("detect", max_attempts=120, window=600, lockout=300)     # detection runs per 10 min
    gate = CompanyGate()   # and how many files one company may have in progress at once

    @contextmanager
    def reading(org: str, deadline: float):
        try:
            with gate.enter(org, deadline):
                yield
        except TooManyFiles:
            raise HTTPException(429, "Too many files are being read at once. Wait for them to finish, "
                                     "then try again.", headers={"Retry-After": "10"}) from None

    def spend(limiter, org: str, what: str) -> None:
        try:
            limiter.check(org)
        except RateLimitError:
            raise HTTPException(429, f"Your company has reached the limit for {what}. Try again later.") from None
        limiter.record_failure(org)

    def require(*roles: str):
        def dependency(user: dict = Depends(current_user)) -> dict:
            if user["role"] not in roles:
                raise HTTPException(403, "Insufficient role")
            return user
        return dependency

    def weights_for(org: str) -> dict[str, float]:
        return learned_weights(db.feedback_counts(org))

    def run_detection_for(user: dict) -> dict:
        org = db.get_org(user["org"])
        cfg = replace(DEFAULT_CONFIG, approval_threshold=org["approval_threshold"])
        invoices = db.detection_inputs(user["org"])
        found = detect(invoices, cfg)
        db.save_flags(user["org"], found, checked=[i.id for i in invoices])
        flagged = len({a.invoice_id for a in found})
        # A check that couldn't run must never look like a check that found nothing.
        not_run = incomplete_checks(found, cfg)
        names = {"ml_outlier": "machine-learning check (scikit-learn could not be loaded)"}
        note = "; NOT RUN: " + ", ".join(names.get(c, c) for c in not_run) if not_run else ""
        db.audit(user["org"], user["sub"], "detection_run",
                 f"{len(invoices)} invoices, {flagged} flagged{note}")
        return {"invoices_checked": len(invoices), "invoices_flagged": flagged,
                "anomalies": len(found), "checks_not_run": not_run}

    def deadline_of(request: Request) -> float:
        """Reading uploads gets one time budget per request, counted from its arrival."""
        return deadline_after(start=getattr(request.state, "started", None))

    def read_upload(body: FileIn, user: dict, request: Request):
        try:
            data = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "The file could not be read. Try uploading it again.") from None
        spend(extract_limiter, user["org"], "reading files")
        try:
            if settings.isolate_documents:   # parse the upload in a throwaway, time-limited process
                with reading(user["org"], deadline_of(request)):
                    return run_isolated("invoice_detector.importer:read_table", body.filename, data, body.sheet,
                                        deadline=deadline_of(request))
            return read_table(body.filename, data, body.sheet)
        except FileProblem as exc:
            raise HTTPException(422, str(exc)) from None

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.started = time.monotonic()
        if settings.force_https and request.url.scheme == "http" and not request.url.path.startswith("/health"):
            # Behind a proxy that ends TLS, uvicorn --proxy-headers sets the scheme from
            # X-Forwarded-Proto, so only real plain-HTTP requests are redirected.
            return RedirectResponse(str(request.url.replace(scheme="https")), status_code=308)
        if request.method not in SAFE_METHODS:
            # Cross-site request forgery: another site can make a visitor's browser send a
            # form here, cookie included. The session cookie is SameSite=Strict, which stops
            # that in current browsers; as a second lock, a request that relies on the cookie
            # must carry a header other sites can't add, and come from this site.
            origin = request.headers.get("origin")
            if origin and origin.rstrip("/") not in (str(request.base_url).rstrip("/"), settings.public_url):
                return JSONResponse({"detail": "Request from another site refused."}, status_code=403)
            uses_cookie = session_cookie in request.cookies and "authorization" not in request.headers
            if uses_cookie and request.headers.get("x-requested-with") != "fetch":
                return JSONResponse({"detail": "Missing X-Requested-With header."}, status_code=403)
        response = await call_next(request)
        if settings.force_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        path = request.url.path
        if path == "/" or path.startswith("/app/"):
            response.headers["Content-Security-Policy"] = APP_CSP
            response.headers["Cache-Control"] = "no-cache"
        elif path != "/docs":
            response.headers.setdefault("Content-Security-Policy", API_CSP)
            # Answers hold company data: never keep them in browser or proxy caches.
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # ---------------- web app ----------------
    @app.get("/", include_in_schema=False)
    def web_index() -> Response:
        return Response((WEB / "index.html").read_bytes(), media_type="text/html")

    @app.get("/app/{name}", include_in_schema=False)
    def web_asset(name: str) -> Response:
        if name not in WEB_FILES or name == "index.html":
            raise HTTPException(404, "Not found")
        return Response((WEB / name).read_bytes(), media_type=WEB_FILES[name])

    @app.get("/app", include_in_schema=False)
    def web_redirect() -> RedirectResponse:
        return RedirectResponse("/")

    # ---------------- sample files (synthetic, so no sign-in needed) ----------------
    SAMPLE_DOC_INFO = {
        "wayne-office-1042.pdf": "A normal invoice from a regular vendor.",
        "stark-freight-8811.pdf": "Asks to be paid into a bank account this vendor hasn't used before.",
        "umbrella-ltd-3307.xlsx": "An Excel invoice whose total doesn't match its own lines and tax.",
        "acme-suplies-0091.pdf": "From \"Acme Suplies\", a look-alike of your vendor Acme Supplies.",
        "globex-corp-7730.pdf": "An invoice that the vendor then cancelled...",
        "globex-corp-credit-note-118.pdf": "...with this credit note for the same amount.",
    }

    @app.get("/samples/documents")
    def list_sample_documents() -> list[dict]:
        """Made-up invoice documents (PDF and Excel) for trying document reading."""
        return [{"name": n, "description": d} for n, d in SAMPLE_DOC_INFO.items()]

    @app.get("/samples/documents/{name}")
    def get_sample_document(name: str) -> Response:
        files = {n: data for n, data, _ in sample_docs()}
        if name not in files:
            raise HTTPException(404, "No such sample")
        media = "application/pdf" if name.endswith(".pdf") else XLSX
        return attachment(files[name], name, media)

    @app.get("/samples")
    def list_samples() -> list[dict]:
        """Sample Excel files in the shapes real exports take, plus a blank template."""
        return [{"name": n, "title": t, "description": d} for n, (t, d, _) in SAMPLES.items()]

    @app.get("/samples/{name}")
    def get_sample(name: str) -> Response:
        if name == "invoice-documents.zip":
            return attachment(sample_zip(), name, "application/zip")
        if name not in SAMPLES:
            raise HTTPException(404, "No such sample")
        return attachment(build_sample(name), name, XLSX)

    # ---------------- session ----------------
    @app.get("/health")
    async def health() -> dict:   # async: answers even when every request thread is busy
        """Liveness: the process is up (for load balancers)."""
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> dict:
        """Readiness: the database answers."""
        try:
            db.ping()
        except Exception:
            raise HTTPException(503, "Database unavailable") from None
        return {"status": "ready"}

    # ---------------- signing in ----------------
    def run(action):
        try:
            return action()
        except AccountError as exc:
            raise http_error(exc) from None

    @app.post("/login")
    def login(body: LoginIn, request: Request, response: Response) -> dict:
        """Step 1. Returns an access token, or {"mfa_required": true, "mfa_token": ...} when
        the user has two-factor on; then send the code to POST /login/2fa."""
        return start_session(request, response, run(lambda: accounts.login(body.username, body.password, client_ip(request))))

    @app.post("/login/2fa")
    def login_2fa(body: SecondFactorIn, request: Request, response: Response) -> dict:
        """Step 2: a code from the authenticator app, or a one-time recovery code."""
        return start_session(request, response, run(lambda: accounts.login_second_factor(body.mfa_token, body.code,
                                                                                client_ip(request))))

    @app.post("/logout")
    def logout(request: Request, response: Response,
               creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> dict:
        """Sign out: remove the session cookie AND end the session on the server, so a copy
        of the token (from a shared computer, a proxy log, malware) stops working too."""
        token = creds.credentials if creds else request.cookies.get(session_cookie)
        if token:
            try:
                accounts.logout(accounts.authenticate(token, enforce_2fa=False))
            except AccountError:
                pass   # already expired or invalid: nothing to end
        response.delete_cookie(session_cookie, path="/", secure=https, httponly=True, samesite="strict")
        return {"signed_out": True}

    @app.get("/auth/notice")
    def sso_notice(token: str = Query(max_length=2000)) -> dict:
        """The text of a sign-in message this server signed (see Accounts.sso_callback)."""
        return {"message": run(lambda: accounts.notice(token))}

    @app.get("/auth/providers")
    def sso_providers() -> list[dict]:
        """Single sign-on options configured on this server (for the sign-in page)."""
        return accounts.sso_providers()

    @app.get("/auth/{name}/start", include_in_schema=False)
    def sso_start(name: str) -> RedirectResponse:
        url, sealed = run(lambda: accounts.sso_start(name))
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(sso_cookie, sealed, max_age=600, httponly=True, samesite="lax", path="/auth/",
                            secure=settings.public_url.startswith("https://"))
        return response

    @app.get("/auth/{name}/callback", include_in_schema=False)
    def sso_callback(name: str, request: Request) -> RedirectResponse:
        target, token = accounts.sso_callback(name, dict(request.query_params), request.cookies.get(sso_cookie),
                                              client_ip(request))
        response = RedirectResponse(target, status_code=302)
        response.delete_cookie(sso_cookie, path="/auth/")
        start_session(request, response, {"access_token": token})
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/password/forgot")
    def forgot_password(body: ForgotIn, request: Request) -> dict:
        """Email a reset link. The reply is the same whether or not the account exists."""
        return run(lambda: accounts.forgot_password(body.username, client_ip(request)))

    @app.post("/password/reset")
    def reset_password(body: ResetIn) -> dict:
        return run(lambda: accounts.reset_password(body.token, body.new_password))

    # ---------------- your account ----------------
    @app.get("/me")
    def me(user: dict = Depends(account_user)) -> dict:
        org = db.get_org(user["org"])
        return {"username": user["sub"], "role": user["role"], "company": org["name"],
                "two_factor_enabled": user["two_factor"], "two_factor_required": user["require_2fa"],
                "signed_in_with_two_factor": user["mfa"], "sso_only": user["sso_only"],
                "email_enabled": settings.email_enabled}

    @app.get("/me/2fa")
    def two_factor_status(user: dict = Depends(account_user)) -> dict:
        return accounts.two_factor_status(user)

    @app.post("/me/2fa/setup")
    def two_factor_setup(user: dict = Depends(account_user)) -> dict:
        """A new secret, as a QR code and as text, for the authenticator app."""
        return run(lambda: accounts.setup_2fa(user))

    @app.post("/me/2fa/enable")
    def two_factor_enable(body: EnableIn, request: Request, response: Response,
                          user: dict = Depends(account_user)) -> dict:
        """Confirm with a code from the app. Returns ten recovery codes (shown once) and a new
        access token for a session that counts as two-factor."""
        return start_session(request, response, run(lambda: accounts.enable_2fa(user, body.code, body.password)))

    @app.post("/me/2fa/disable")
    def two_factor_disable(body: DisableTwoFactorIn, request: Request, response: Response,
                           user: dict = Depends(account_user)) -> dict:
        return start_session(request, response, run(lambda: accounts.disable_2fa(user, body.password, body.code)))

    @app.post("/me/2fa/recovery-codes")
    def two_factor_new_codes(body: CodeIn, user: dict = Depends(current_user)) -> dict:
        return run(lambda: accounts.new_recovery_codes(user, body.code))

    @app.post("/me/password")
    def change_password(body: ChangePasswordIn, request: Request, response: Response,
                        user: dict = Depends(account_user)) -> dict:
        """Ends every other session; returns a new access token for this one."""
        return start_session(request, response, run(lambda: accounts.change_password(user, body.current_password,
                                                                            body.new_password)))

    # ---------------- company administration ----------------
    @app.get("/users")
    def list_users(user: dict = Depends(require("admin"))) -> list[dict]:
        return db.list_users(user["org"])

    @app.post("/users", status_code=201)
    def add_user(body: UserIn, user: dict = Depends(require("admin"))) -> dict:
        """Admins add people to their own company only. Use their email address as the
        username: it's what single sign-on and password-reset emails match on."""
        username = body.username.strip().lower() if "@" in body.username else body.username.strip()
        problem = password_problem(body.password, username) if body.password else None
        if problem:
            raise HTTPException(422, problem)
        if db.auth_lookup(username):
            raise HTTPException(409, "Username is already taken")
        try:
            db.create_user(user["org"], username, body.password, body.role)
        except Conflict:
            raise HTTPException(409, "Username is already taken") from None
        method = "password" if body.password else "single sign-on only"
        db.audit(user["org"], user["sub"], "user_created", f"{username} as {body.role} ({method})")
        return {"username": username, "role": body.role, "sso_only": body.password is None}

    @app.post("/users/{username}/password")
    def admin_set_password(username: str, body: NewPasswordIn, user: dict = Depends(require("admin"))) -> dict:
        """Give someone a temporary password (ends their sessions)."""
        run(lambda: accounts.admin_set_password(user, username, body.new_password))
        return {"username": username}

    @app.post("/users/{username}/access")
    def admin_set_access(username: str, body: AccessIn, user: dict = Depends(require("admin"))) -> dict:
        """Remove a person's access (they are signed out at once and can't sign in by any
        route), or give it back. Their record stays, so the audit trail still names them."""
        run(lambda: accounts.admin_set_access(user, username, body.enabled))
        return {"username": username, "disabled": not body.enabled}

    @app.post("/users/{username}/2fa/reset")
    def admin_reset_2fa(username: str, user: dict = Depends(require("admin"))) -> dict:
        """Turn off someone's two-factor, e.g. after they lost their phone and recovery codes."""
        run(lambda: accounts.admin_reset_2fa(user, username))
        return {"username": username}

    @app.get("/settings")
    def get_settings(user: dict = Depends(current_user)) -> dict:
        return settings_view(db.get_org(user["org"]))

    def settings_view(org: dict) -> dict:
        return {"approval_threshold": org["approval_threshold"], "require_2fa": org["require_2fa"],
                "ai_extraction": org["ai_extraction"], "ai_available": bool(settings.anthropic_api_key)}

    @app.put("/settings")
    def put_settings(body: SettingsIn, user: dict = Depends(require("admin"))) -> dict:
        if body.require_2fa and not user["two_factor"]:
            raise HTTPException(409, "Turn on two-factor for your own account first, so you aren't locked out.")
        if body.ai_extraction and not settings.anthropic_api_key:
            raise HTTPException(409, "AI reading needs an Anthropic API key on the server (ANTHROPIC_API_KEY).")
        db.set_org_settings(user["org"], body.approval_threshold, body.require_2fa, body.ai_extraction)
        changes = {k: v for k, v in body.model_dump().items() if v is not None}
        db.audit(user["org"], user["sub"], "settings_changed", ", ".join(f"{k}={v}" for k, v in changes.items()))
        return settings_view(db.get_org(user["org"]))

    @app.get("/audit")
    def audit_log(limit: int = 100, user: dict = Depends(require("admin", "auditor"))) -> list[dict]:
        return db.list_audit(user["org"], limit)

    # ---------------- invoices ----------------
    @app.post("/invoices", status_code=201)
    def add_invoice(inv: InvoiceIn, user: dict = Depends(require("admin", "accountant"))) -> dict:
        try:
            db.add_invoice(user["org"], inv.id, inv.vendor, inv.amount, inv.date.isoformat(),
                           inv.bank_account, user["sub"], inv.kind, inv.reference)
        except Conflict:
            raise HTTPException(409, "Invoice id already exists") from None
        db.audit(user["org"], user["sub"], "invoice_added",
                 f"{inv.id}: {inv.kind}, {inv.vendor[:80]}, {inv.amount:.2f}")
        return {"id": inv.id}

    def queue_items(org: str, ids=None) -> dict[str, dict]:
        """Review-queue items (with invoice details) keyed by invoice id."""
        items = [i for i in full_queue(org) if ids is None or i["invoice_id"] in ids]
        details = db.get_invoices(org, [i["invoice_id"] for i in items])
        for item in items:
            inv = details.get(item["invoice_id"], {})
            item.update(vendor=inv.get("vendor"), amount=inv.get("amount"), date=inv.get("invoice_date"),
                        kind=inv.get("kind", "invoice"), reference=inv.get("reference"))
        found = {i["invoice_id"]: i for i in items}
        for inv_id in db.unchecked_invoices(org):
            if inv_id in found:
                if found[inv_id]["decision"] == "pay":
                    found[inv_id]["decision"] = "review"
            elif ids is None or inv_id in ids:
                found[inv_id] = {"invoice_id": inv_id, "risk": 0, "rules": [], "status": "open", "decision": "review",
                                 "details": ["Not checked yet."], "unchecked": True,
                                 "fixes": ["Run detection in the app before paying this invoice."]}
        return found

    def decisions_for(org: str, queue: list[dict]) -> dict[str, str]:
        """{invoice id: payment decision} for every invoice that isn't simply ready to pay.
        No flags means "pay" only if a detection run has looked at the invoice."""
        decisions = {i["invoice_id"]: i["decision"] for i in queue}
        for inv_id in db.unchecked_invoices(org):
            if decisions.get(inv_id, "pay") == "pay":
                decisions[inv_id] = "review"
        return decisions

    @app.post("/export/annotated")
    def export_annotated(body: MappedFileIn, request: Request, user: dict = Depends(current_user)) -> Response:
        """Your own workbook back, with each row's risk, review status and reasons added in new
        columns, risky rows highlighted, and a ranked 'Flagged invoices' sheet. Invoices are
        matched by invoice number; import the file first so they have been checked."""
        spend(export_limiter, user["org"], "annotated workbooks")
        table = read_upload(body, user, request)
        try:
            result = convert(table, {f: body.mapping.get(f) for f in FIELDS}, body.date_order, body.decimal_style)
        except FileProblem as exc:
            raise HTTPException(422, str(exc)) from None
        org = user["org"]
        stored = db.get_invoices(org, list(result.lines))
        lines = {i: line for i, line in result.lines.items() if i in stored}
        queue = queue_items(org, set(lines))
        args = (body.filename, base64.b64decode(body.content_base64), table, lines, result.errors, queue,
                db.get_org(org)["name"])
        try:
            # Writing the workbook back opens all of it, so it runs where reading does: in a
            # throwaway, time-limited process, inside this request's time budget.
            if settings.isolate_documents:
                with reading(org, deadline_of(request)):
                    data, name, media = run_isolated("invoice_detector.excel_out:annotate", *args,
                                                     deadline=deadline_of(request))
            else:
                data, name, media = annotate(*args)
        except FileProblem as exc:
            raise HTTPException(422, str(exc)) from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "This workbook could not be rewritten. Try saving it as .xlsx "
                                     "or .csv and uploading it again.") from None
        db.audit(org, user["sub"], "workbook_exported",
                 f"{body.filename[:80]}: {sum(not i.get('unchecked') for i in queue.values())} flagged of "
                 f"{len(lines)} matched")
        return attachment(data, name, media)

    @app.get("/export/review.xlsx")
    def export_review(include_dismissed: bool = True, user: dict = Depends(current_user)) -> Response:
        """The review queue as a formatted Excel workbook."""
        org = user["org"]
        items = sorted((i for i in queue_items(org).values() if not i.get("unchecked")),
                       key=lambda i: (-i["risk"], i["invoice_id"]))
        if not include_dismissed:
            items = [i for i in items if i["status"] != "dismissed"]
        counts = {s: sum(i["status"] == s for i in items) for s in ("open", "confirmed", "dismissed")}
        company = db.get_org(org)["name"]
        data = review_report(items, company, {"invoices": db.count_invoices(org), "flagged": len(items), **counts})
        db.audit(org, user["sub"], "report_exported", f"review queue, {len(items)} rows")
        slug = re.sub(r"[^A-Za-z0-9]+", "-", company).strip("-").lower() or "company"
        return attachment(data, f"review-queue-{slug}.xlsx", XLSX)

    @app.get("/export/payment-file.xlsx")
    def export_payment_file(user: dict = Depends(current_user)) -> Response:
        """Every invoice sorted by what should happen to its payment: Ready to pay, Review first,
        On hold, Do not pay, with totals. The corrected batch to hand to whoever pays."""
        org = user["org"]
        company = db.get_org(org)["name"]
        data = payment_file(db.all_invoices(org), queue_items(org), company, credit_links(db.detection_inputs(org)))
        db.audit(org, user["sub"], "report_exported", "payment file")
        slug = re.sub(r"[^A-Za-z0-9]+", "-", company).strip("-").lower() or "company"
        return attachment(data, f"payment-file-{slug}.xlsx", XLSX)

    @app.post("/invoices/bulk")
    def add_invoices(invoices: list[InvoiceIn],
                     user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Load up to 1,000 invoices per call (for ERP exports). Ids already stored, or repeated
        within the request, are skipped and listed."""
        if len(invoices) > MAX_BULK:
            raise HTTPException(413, f"At most {MAX_BULK} invoices per request")
        rows = [{"id": i.id, "vendor": i.vendor, "amount": i.amount, "date": i.date.isoformat(),
                 "bank_account": i.bank_account, "kind": i.kind, "reference": i.reference} for i in invoices]
        skipped = db.add_invoices(user["org"], rows, user["sub"])
        added = len(rows) - len(skipped)
        db.audit(user["org"], user["sub"], "invoices_imported", f"{added} added, {len(skipped)} skipped")
        return {"added": added, "skipped": skipped}

    @app.get("/invoices")
    def list_invoices(sort: str = "invoice_date", limit: int = 50,
                      user: dict = Depends(current_user)) -> list[dict]:
        try:
            rows = db.list_invoices(user["org"], sort, limit)
        except ValueError:
            raise HTTPException(422, "Invalid sort column") from None
        decisions = decisions_for(user["org"], full_queue(user["org"]))
        for row in rows:
            row["decision"] = decisions.get(row["id"], "pay")
        return rows

    @app.post("/import/preview")
    def import_preview(body: FileIn, request: Request, user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Read an uploaded Excel or CSV file and suggest which column is which."""
        result = preview(read_upload(body, user, request))
        # A single invoice form (not a list) has no invoice-number or amount column and few
        # rows: point the person to document reading instead of a confusing column match.
        missing = [f for f in ("id", "amount", "vendor") if not result["mapping"].get(f)]
        result["looks_like_document"] = bool(missing) and result["total_rows"] <= 80
        return result

    # ---------------- invoice documents (one invoice per file) ----------------
    def intake_call(action):
        try:
            return action()
        except IntakeError as exc:
            raise HTTPException(exc.status, exc.message) from None

    @app.post("/documents/extract")
    def documents_extract(body: DocumentIn, request: Request,
                          user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Read one invoice document (PDF, Excel invoice form, or a scan/photo) and return a
        draft for a person to check. Nothing is saved."""
        try:
            data = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "The file could not be read. Try uploading it again.") from None
        spend(extract_limiter, user["org"], "reading documents")
        with reading(user["org"], deadline_of(request)):
            return intake_call(lambda: intake.extract(user, body.filename, data, deadline_of(request)))

    @app.post("/documents/import")
    def documents_import(body: DocumentsImportIn, user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Save checked drafts as invoices (with a record of each document), then run detection."""
        result = intake_call(lambda: intake.import_drafts(user, [i.model_dump() for i in body.items]))
        result["detection"] = run_detection_for(user) if body.run_detection and result["added"] else None
        return result

    @app.get("/documents/stats")
    def documents_stats(user: dict = Depends(current_user)) -> dict:
        return db.document_stats(user["org"])

    @app.post("/import")
    def import_file(body: ImportIn, request: Request, user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Import an uploaded file using the confirmed column mapping, then (by default)
        run detection so the review queue is up to date."""
        table = read_upload(body, user, request)
        mapping = {f: body.mapping.get(f) for f in FIELDS}
        try:
            result = convert(table, mapping, body.date_order, body.decimal_style)
        except FileProblem as exc:
            raise HTTPException(422, str(exc)) from None
        existing = db.add_invoices(user["org"], result.invoices, user["sub"])
        added = len(result.invoices) - len(existing)
        db.audit(user["org"], user["sub"], "file_imported",
                 f"{body.filename[:80]}: {added} added, {len(existing)} already stored, "
                 f"{len(result.errors)} rows with problems")
        detection = None
        if body.run_detection and added:
            detection = run_detection_for(user)
            new_ids = {inv["id"] for inv in result.invoices} - set(existing)
            detection["flagged_from_file"] = len({a["invoice_id"] for a in db.list_anomalies(user["org"], None)
                                                  if a["invoice_id"] in new_ids})
        stored = set(existing)
        return {"added": added, "already_stored": len(existing), "blank_rows": result.blank_rows,
                "credit_notes": sum(1 for inv in result.invoices
                                    if inv["kind"] == "credit" and inv["id"] not in stored),
                "error_count": len(result.errors), "errors": result.errors[:200],
                "warnings": result.warnings, "detection": detection}

    @app.get("/invoices/{inv_id:path}/bank")
    def bank_account(inv_id: str, user: dict = Depends(require("admin"))) -> dict:
        try:
            account = db.get_bank_account(user["org"], inv_id)
        except KeyError:
            raise HTTPException(404, "Invoice not found") from None
        db.audit(user["org"], user["sub"], "bank_account_viewed", inv_id)
        return {"id": inv_id, "bank_account": account}

    # ---------------- detection and review ----------------
    @app.post("/detect")
    def run_detection(user: dict = Depends(require("admin", "accountant"))) -> dict:
        spend(detect_limiter, user["org"], "detection runs")
        return run_detection_for(user)

    @app.get("/anomalies")
    def anomalies(user: dict = Depends(current_user)) -> list[dict]:
        return db.list_anomalies(user["org"])

    @app.get("/review-queue")
    def queue(limit: int = 50, include_dismissed: bool = False,
              user: dict = Depends(current_user)) -> list[dict]:
        """Flagged invoices ranked by risk (0-100), with reasons and review status.
        Risk uses this company's learned rule weights."""
        ranked = full_queue(user["org"])
        if not include_dismissed:
            ranked = [i for i in ranked if i["status"] != "dismissed"]
        ranked = ranked[:max(1, min(limit, 500))]
        details = db.get_invoices(user["org"], [i["invoice_id"] for i in ranked])
        for item in ranked:
            inv = details.get(item["invoice_id"], {})
            item.update(vendor=inv.get("vendor"), amount=inv.get("amount"), date=inv.get("invoice_date"),
                        kind=inv.get("kind", "invoice"), reference=inv.get("reference"))
        return ranked

    def full_queue(org: str) -> list[dict]:
        """Ranked flags with review status, payment decision and next steps."""
        ranked = review_queue([Anomaly(**a) for a in db.list_anomalies(org, None)], weights_for(org))
        reviews = db.review_details(org)
        invoices = {i["id"]: i for i in db.all_invoices(org)}
        # A later detection run deletes every flag and writes the new set. A duplicate
        # comes back; an outlier, a sequence or a model flag can simply stop firing.
        # The reviewer's do-not-pay or hold was about the payment, and it stays in
        # force until someone changes it. A dismissal, or a confirm that said pay,
        # does not: those invoices are payable once nothing is flagging them.
        # A review applies only to the rules saved with it. A new duplicate or a new
        # bank change on a dismissed invoice is open again, and stays off Ready to pay.
        standing = {item["invoice_id"] for item in ranked}
        for inv_id, review in reviews.items():
            if inv_id in standing or review.get("verdict") != "confirmed":
                continue
            if review.get("action") not in ("hold", "do_not_pay"):
                continue
            inv = invoices.get(inv_id)
            if not inv or inv.get("paid_at"):
                continue
            rules = [r for r in (review.get("rules") or "").split(",") if r]
            ranked.append({
                "invoice_id": inv_id, "risk": 0, "rules": rules,
                "details": ["Detection no longer flags this invoice. The earlier decision still stands."],
            })
        threshold = db.get_org(org)["approval_threshold"]
        reviewers = db.count_reviewers(org)
        for item in ranked:
            review = reviews.get(item["invoice_id"], {})
            stored = {r for r in (review.get("rules") or "").split(",") if r}
            new = reopened_by(stored, set(item.get("rules") or [])) if review else set()
            if new:
                item["details"] = list(item.get("details") or []) + [
                    f"New since it was reviewed: {', '.join(sorted(new))}. It is open again."]
                review = {}
            inv = invoices.get(item["invoice_id"], {})
            item["status"] = review.get("verdict", "open")
            item["action"] = review.get("action")
            item["note"] = review.get("note")
            item["reviewer"] = review.get("reviewer")
            item["approved_by"] = review.get("approved_by")
            item["added_by"] = inv.get("created_by")
            item["paid_at"] = inv.get("paid_at")
            item["needs_approval"] = item["status"] != "open" and needs_second_approval(
                abs(inv.get("amount") or 0), inv.get("kind", "invoice"), threshold, item["status"], item["action"],
                reviewers)
            item["suggested_action"] = suggested_action(item["rules"])
            item["decision"] = payment_decision(item)
            item["awaiting_approval"] = item["needs_approval"] and not item["approved_by"]
            item["fixes"] = fix_steps(item["rules"])
        return ranked

    @app.get("/summary")
    def summary(user: dict = Depends(current_user)) -> dict:
        """Numbers for the dashboard."""
        org = user["org"]
        queue = full_queue(org)
        by_status = {s: sum(i["status"] == s for i in queue) for s in ("open", "confirmed", "dismissed")}
        open_rules: dict[str, int] = {}
        for item in queue:
            if item["status"] == "open":
                for rule in set(item["rules"]):
                    open_rules[rule] = open_rules.get(rule, 0) + 1
        decisions = decisions_for(org, queue)
        money = {d: 0.0 for d in ("pay", "review", "hold", "do_not_pay")}
        counts = dict.fromkeys(money, 0)
        credits = {"count": 0, "amount": 0.0, "to_apply": 0.0}
        paid = {"count": 0, "amount": 0.0}
        for inv in db.all_invoices(org):
            if inv["paid_at"]:
                paid["count"] += 1
                paid["amount"] += inv["amount"]
                continue       # done: not part of what is still to be decided or paid
            decision = decisions.get(inv["id"], "pay")
            money[decision] += inv["amount"]   # a credit note's amount is negative: totals are net
            counts[decision] += 1
            if inv["kind"] == "credit":
                credits["count"] += 1
                credits["amount"] += -inv["amount"]
                if decision == "pay":
                    credits["to_apply"] += -inv["amount"]
        credits = {k: round(v, 2) for k, v in credits.items()}
        return {"company": db.get_org(org)["name"], "invoices": db.count_invoices(org),
                "flagged": len(queue), **by_status, "credit_notes": credits,
                "paid": {"count": paid["count"], "amount": round(paid["amount"], 2)},
                "awaiting_approval": sum(bool(i.get("awaiting_approval")) for i in queue),
                "not_checked": len(db.unchecked_invoices(org)),
                "decisions": counts, "amounts": {k: round(v, 2) for k, v in money.items()},
                "high_risk_open": sum(i["status"] == "open" and i["risk"] >= 70 for i in queue),
                "open_by_rule": dict(sorted(open_rules.items(), key=lambda kv: -kv[1])),
                "last_detection": db.last_audit(org, "detection_run"),
                "last_import": db.last_audit(org, "file_imported")}

    @app.post("/review/{invoice_id:path}")
    def review(invoice_id: str, body: ReviewIn,
               user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Mark a flagged invoice as a real problem (confirmed) or a false alarm (dismissed).
        These decisions tune the rule weights for your company."""
        org = user["org"]
        facts = db.invoice_facts(org, invoice_id)
        if facts is None:
            raise HTTPException(404, "No flags on that invoice")
        try:
            check_reviewer(facts["created_by"], user["sub"], db.count_reviewers(org))
            action = db.set_review(org, invoice_id, body.verdict, user["sub"], body.action, body.note, body.because)
        except ControlError as exc:
            raise HTTPException(exc.status, exc.message) from None
        except KeyError:
            raise HTTPException(404, "No flags on that invoice") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        db.audit(org, user["sub"], "invoice_reviewed", f"{invoice_id}: {body.verdict}, {action}"
                 + (f" (about {body.because})" if body.because else ""))
        item = next((i for i in full_queue(org) if i["invoice_id"] == invoice_id), {})
        return {"invoice_id": invoice_id, "status": body.verdict, "action": action,
                "decision": item.get("decision", action), "awaiting_approval": item.get("awaiting_approval", False)}

    @app.post("/approve/{invoice_id:path}")
    def approve(invoice_id: str, user: dict = Depends(require("admin", "accountant"))) -> dict:
        """The second sign-off for releasing a large flagged invoice: someone other than the
        reviewer and whoever added it."""
        org = user["org"]
        item = next((i for i in full_queue(org) if i["invoice_id"] == invoice_id), None)
        if item is None or not item["needs_approval"]:
            raise HTTPException(409, "That invoice isn't waiting for a second approval.")
        if item["approved_by"]:
            raise HTTPException(409, f"Already approved by {item['approved_by']}.")
        try:
            check_approver(user["sub"], item["reviewer"], item["added_by"])
        except ControlError as exc:
            raise HTTPException(exc.status, exc.message) from None
        db.approve_review(org, invoice_id, user["sub"])
        db.audit(org, user["sub"], "payment_approved", f"{invoice_id}: second approval (reviewed by {item['reviewer']})")
        return {"invoice_id": invoice_id, "approved_by": user["sub"], "decision": "pay"}

    @app.post("/payments")
    def mark_paid(body: PaymentsIn, user: dict = Depends(require("admin", "accountant"))) -> dict:
        """Record that invoices were paid (or credit notes applied). Only invoices whose decision
        is Pay can be marked; paid invoices leave the payment file."""
        org = user["org"]
        # The flags as they are now, read before the decisions: if detection changes them at
        # any point from here until the payment is written, mark_paid sees it and refuses.
        seen: dict[str, set] = {}
        for a in db.list_anomalies(org, None):
            seen.setdefault(a["invoice_id"], set()).add(a["rule"])
        reviewed = db.review_states(org)   # likewise for a review changed meanwhile
        decisions = decisions_for(org, full_queue(org))
        known = {i["id"] for i in db.all_invoices(org)}
        missing = [i for i in body.invoice_ids if i not in known]
        if missing:
            raise HTTPException(404, f"Not on file: {', '.join(missing[:5])}")
        blocked = [i for i in body.invoice_ids if decisions.get(i, "pay") != "pay"]
        if blocked:
            waiting = db.unchecked_invoices(org)
            if all(i in waiting for i in blocked):
                raise HTTPException(409, "Not checked yet, so not ready to pay. Run detection first: "
                                    + ", ".join(blocked[:10]))
            raise HTTPException(409, "Not ready to pay (review, hold or do not pay): " + ", ".join(blocked[:10]))
        wanted = list(dict.fromkeys(body.invoice_ids))
        try:
            marked = db.mark_paid(org, wanted, user["sub"], body.reference,
                                  expected_flags={i: frozenset(seen.get(i, ())) for i in wanted},
                                  expected_reviews={i: reviewed.get(i) for i in wanted})
        except FlagsChanged as exc:
            raise HTTPException(409, "Detection or a reviewer changed " + ", ".join(exc.invoice_ids[:10])
                                + " while you were marking it. Look at it again; nothing was marked.") from None
        if marked:
            db.audit(org, user["sub"], "invoices_paid",
                     f"{len(marked)} marked paid" + (f" ({body.reference.strip()[:60]})" if body.reference else ""))
        return {"marked": marked, "already_paid": [i for i in body.invoice_ids if i not in marked]}

    @app.delete("/payments/{invoice_id:path}")
    def unmark_paid(invoice_id: str, user: dict = Depends(require("admin"))) -> dict:
        """Undo a payment recorded by mistake (admins only; audited)."""
        if not db.unmark_paid(user["org"], invoice_id):
            raise HTTPException(404, "That invoice isn't marked paid.")
        db.audit(user["org"], user["sub"], "payment_undone", invoice_id)
        return {"invoice_id": invoice_id, "paid": False}

    @app.get("/metrics")
    def metrics(user: dict = Depends(current_user)) -> dict:
        """Measured precision per rule from this company's reviews, and the weights in use."""
        counts = db.feedback_counts(user["org"])
        weights = weights_for(user["org"])
        rules = {}
        for rule, base in RULE_WEIGHT.items():
            confirmed, dismissed = counts.get(rule, (0, 0))
            total = confirmed + dismissed
            rules[rule] = {"confirmed": confirmed, "dismissed": dismissed,
                           "precision": round(confirmed / total, 3) if total else None,
                           "base_weight": base, "weight": weights[rule]}
        reviews = db.list_reviews(user["org"])
        confirmed = sum(v == "confirmed" for v in reviews.values())
        return {"reviewed": len(reviews), "confirmed": confirmed,
                "precision": round(confirmed / len(reviews), 3) if reviews else None,
                "rules": rules}

    @app.post("/explain")
    def explain_anomalies(user: dict = Depends(current_user)) -> dict:
        # Flag details go to Anthropic only if this company switched AI on; otherwise the
        # summary is written locally.
        allowed = bool(settings.anthropic_api_key) and db.get_org(user["org"])["ai_extraction"]
        if allowed:
            spend(explain_limiter, user["org"], "AI summaries")
            db.audit(user["org"], user["sub"], "ai_summary", "flag details sent to Anthropic for a summary")
        return {"explanation": explain(db.list_anomalies(user["org"], 20),
                                       settings.anthropic_api_key if allowed else None)}

    return app
