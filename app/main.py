"""Keyset: registration pack MVP."""

from __future__ import annotations

import hashlib
import json
import re
import math
import logging
import os
import secrets
import uuid
from urllib.parse import quote, urlsplit
from types import SimpleNamespace
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
import csv
import io

from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlmodel import Session, select

from app.auth import (
    LoginRequired,
    current_user,
    end_all_sessions,
    hash_password,
    password_problem,
    start_session,
    verify_password,
)
from app.calendar_ics import build_ics
from app.compliance import STATUS_ORDER, latest_certificate, overall_status, property_checks
from app.config import session_secret
from app.files import detect_file
from app.db import get_session, init_db
from app.extract import extract
from app.mailer import new_message, send
from app.models import (
    Certificate,
    EvidenceEntry,
    Inventory,
    SubscriptionEvent,
    Transaction,
    AssistantMessage,
    AdminAccessLog,
    PasswordResetToken,
    Property,
    RightToRentCheck,
    User,
    WaitlistSignup,
)
from app import assistant
from app.doc_reader import DOC_TYPES, read_tenancy_document
from app import access
from app.access import path_needs_plan
from app.accounts import erase_user
from app.alerts import alert_owner
from app.dashboard import rent_by_month, timeline, timeline_months
from app.demo import cleanup_demos, create_demo_user
from app.plan import action_plan
from app.report import build_report
from app.ratelimit import LoginLimiter
from app.register import REGIONS, in_england
from app.tenancy import (
    DEPOSIT_SCHEMES,
    LegalCheck,
    deposit_cap,
    is_let,
    latest_rtr_checks,
    legal_checks,
    register_info,
)
from app.rules import CERT_LABELS, EICR_OUTCOMES, EPC_RATINGS, PRS_DATABASE_FEE_GBP, CertType, Status

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "./uploads"))
ALLOWED_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
EVIDENCE_TYPES = ALLOWED_TYPES | {"text/plain", "message/rfc822"}
# Every let property in England must be on the PRS Database by this date.
REGISTER_DEADLINE = date(2027, 11, 14)

# The founding price: £15 a month for all of a landlord's properties (set PLAN_MONTHLY_GBP to change it).
def founding_price(interval: str = "month") -> int | float:
    from app.billing import prices
    amount = prices()[interval]
    return int(amount) if amount == int(amount) else amount

LANDING_FAQ = [
    ("What is the new landlord register?",
     "It's the government's \u201cRegister your rental property\u201d service, also called the PRS Database. Every landlord "
     "in England with an assured tenancy must register themselves and each let property, for \u00a365 per property a year. "
     "It opens on 15 December 2026, region by region. The first deadline is 14 March 2027 in the West Midlands and the "
     "last is 14 November 2027 in the South West. We show each property's deadline from its postcode."),
    ("Do you register for me?",
     "No. The law says the landlord must register, and letting agents can't do it for you either. We prepare the details "
     "and certificates you need, so it takes minutes."),
    ("Which certificates do I need?",
     "Usually a gas safety record (if the property has gas), an electrical installation condition report (EICR) and an "
     "energy performance certificate (EPC) rated E or better."),
    ("I use a letting agent. Do I still need this?",
     "You stay legally responsible even if an agent manages the property, and only you can register it. Many landlords "
     "keep their own copy of the records so nothing depends on someone else's systems."),
    ("How do reminders work?",
     "We email you 60, 30 and 7 days before a certificate or licence expires, and on the day. Deposit and Right to Rent "
     "deadlines get reminders too. Every date can also appear in your Google, Outlook or Apple calendar."),
    ("Does it work for HMOs?",
     "Yes. Record the licence number and expiry date and we'll remind you in time to renew with your council. "
     "Each tenant's Right to Rent follow-up is tracked separately."),
    ("What happens to my data?",
     "It's used only to run the service. We don't sell it or show ads. Certificates are read by an AI service that works "
     "on our behalf. You can delete your account and every file yourself at any time."),
    ("Is this legal advice?",
     "No. It's a record-keeping tool based on GOV.UK guidance. For legal questions, speak to a solicitor, your council "
     "or a landlord association."),
    ("When will I be charged?",
     "Not until launch. We'll email you the details first and you won't pay anything unless you choose to continue. "
     "Founding members keep their price for as long as they stay."),
]
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}

EVIDENCE_CATEGORIES = {
    "tenant_message": "Tenant message",
    "repair": "Repair or maintenance",
    "inspection": "Inspection or visit",
    "notice": "Notice served",
    "document": "Other document",
}

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["status_labels"] = {
    "ok": "Valid", "due_soon": "Due soon", "expired": "Expired", "overdue": "Overdue",
    "missing": "Missing", "needs_details": "Details needed", "fails_standard": "Failed",
}
def _ukdate(value) -> str:
    """2027-01-14 or a date object -> 14 Jan 2027."""
    if not value:
        return ""
    d = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{d.day} {d:%b %Y}"


def _sentence(text: str) -> str:
    """Capitalise only the first letter, keeping 'Jan' and 'EICR' intact."""
    return text[:1].upper() + text[1:] if text else text


templates.env.filters["ukdate"] = _ukdate
templates.env.filters["sentence"] = _sentence
templates.env.filters["money"] = lambda v: f"{v:,.2f}"
templates.env.globals["access_state"] = lambda user: access.state(user) if getattr(user, "id", None) else None
templates.env.globals["trial_days"] = lambda: access.trial_days()
templates.env.globals["legal"] = {
    "name": os.getenv("LEGAL_NAME", "").strip() or "Keyset",
    "email": os.getenv("CONTACT_EMAIL", "").strip(),
    "address": os.getenv("LEGAL_ADDRESS", "").strip(),  # UK law: a geographic address must be shown to customers
    "updated": "7 December 2026",
    "price": founding_price(),
    "price_yearly": founding_price("year"),
}
templates.env.globals["admin_emails"] = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
login_limiter = LoginLimiter()
demo_limiter = LoginLimiter(max_failures=5, window=3600)  # demo accounts per IP address per hour
# Caps on actions that send email, create accounts or cost money, per hour.
reset_limiter = LoginLimiter(max_failures=3, window=3600)    # reset emails per address
signup_limiter = LoginLimiter(max_failures=10, window=3600)  # sign-ups and founding-list joins per IP address


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"
RESET_TOKEN_HOURS = 1


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    from app.db import engine  # remove day-old demo accounts on start-up
    with Session(engine) as session:
        cleanup_demos(session, UPLOAD_DIR)
    from app.features import cleanup_staged
    cleanup_staged(UPLOAD_DIR)
    yield


class PlanNeeded(Exception):
    """The free trial is over and there's no plan: this action needs a subscription."""


def plan_gate(request: Request) -> None:
    """Runs before every page. After the trial, write actions need a plan (reading and exporting never do)."""
    if not path_needs_plan(request.method, request.url.path):
        return
    user_id = request.session.get("user_id")
    if not user_id:
        return
    from app.db import engine
    with Session(engine) as s:
        user = s.get(User, user_id)
        if user is not None and not access.can_edit(user):
            raise PlanNeeded()


app = FastAPI(title="Keyset", lifespan=lifespan, dependencies=[Depends(plan_gate)])

SECRET_KEY = session_secret()  # refuses weak keys; never falls back to a public default
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie="lo_session",
    same_site="lax",
    https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    max_age=14 * 24 * 3600,
)
# Compress text responses (HTML, CSS, JS, JSON) over 800 bytes; small ones aren't worth it.
app.add_middleware(GZipMiddleware, minimum_size=800, compresslevel=6)


# ---------- security headers and cross-site request protection ----------

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",  # small inline style attributes in templates; no inline scripts anywhere
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def security(request: Request, call_next):
    # Refuse form posts from other websites. SameSite cookies already block most of these; this is a second lock.
    if request.method in UNSAFE_METHODS:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        host = request.headers.get("host", "")
        if site == "cross-site" or (origin and origin != "null" and urlsplit(origin).netloc != host):
            return HTMLResponse("This form was sent from another website, so it was blocked.", status_code=403)
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    if os.getenv("COOKIE_SECURE", "false").lower() == "true":  # only once the site is served over HTTPS
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


def flash(request: Request, message: str) -> None:
    """Show a one-off confirmation on the next page."""
    request.session.setdefault("flash", [])
    request.session["flash"] = [*request.session["flash"], message]


def public_url(request: Request, path: str) -> str:
    """Absolute link for emails, calendar apps and search engines. Uses APP_URL when set,
    because behind a host's proxy the request's own address can be an internal one."""
    base = os.getenv("APP_URL", "").rstrip("/") or str(request.base_url).rstrip("/")
    return base + path


templates.env.globals["public_url"] = public_url
templates.env.filters["answer"] = assistant.render_answer


def _same_site_path(request: Request) -> str | None:
    """The previous page, but only if it was on this site (never an outside link)."""
    referer = request.headers.get("referer") or ""
    parts = urlsplit(referer)
    if not referer or parts.netloc != request.url.netloc or parts.scheme not in ("http", "https"):
        return None
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    """Browsers get a readable page; the JSON API keeps JSON errors."""
    if request.url.path.startswith("/api/") or "text/html" not in request.headers.get("accept", "text/html"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    # Keep the signed-in navigation without a database lookup.
    user = SimpleNamespace(email="") if request.session.get("user_id") else None
    return templates.TemplateResponse(request, "error.html", {
        "user": user, "status": exc.status_code, "detail": exc.detail,
        "back": _same_site_path(request),
    }, status_code=exc.status_code)


@app.exception_handler(LoginRequired)
def _login_redirect(request: Request, _exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(PlanNeeded)
def _plan_needed(request: Request, _exc: PlanNeeded):
    flash(request, "Your free trial has ended. Choose a plan to keep adding and changing records. "
                   "You can still see and download everything.")
    return RedirectResponse("/billing", status_code=303)


@app.exception_handler(Exception)
async def _unexpected_error(request: Request, exc: Exception):
    """Something broke: show a calm page, and email the owner the details (at most once an hour per fault)."""
    import traceback
    where = f"{request.method} {request.url.path}"
    alert_owner(f"Error on {where}: {type(exc).__name__}",
                f"{where}\n\n{''.join(traceback.format_exception(exc))[-6000:]}", key=f"500-{where}-{type(exc).__name__}")
    if request.url.path.startswith("/api/") or "text/html" not in request.headers.get("accept", "text/html"):
        return JSONResponse({"detail": "Something went wrong on our side."}, status_code=500)
    return templates.TemplateResponse(request, "error.html", {
        "user": None, "status": 500, "back": _same_site_path(request),
        "detail": "Something went wrong on our side, and we've been told. Please try again in a few minutes. "
                  "If you were saving something, check that it saved.",
    }, status_code=500)


# ---------- helpers ----------

def get_property(session: Session, property_id: int, user: User) -> Property:
    prop = session.get(Property, property_id)
    if not prop or prop.user_id != user.id:  # never reveal other landlords' properties
        raise HTTPException(404, "Property not found")
    return prop


def get_certificate(session: Session, cert_id: int, user: User) -> Certificate:
    cert = session.get(Certificate, cert_id)
    if not cert or not cert.property or cert.property.user_id != user.id:
        raise HTTPException(404, "Certificate not found")
    return cert


def registration_pack(prop: Property) -> dict:
    """The fields the PRS Database registration asks for, ready to copy across."""
    checks = property_checks(prop)
    register = register_info(prop)
    certs = []
    for c in checks:
        latest = latest_certificate(prop, c.cert_type)
        certs.append({
            "type": c.cert_type.value,
            "label": CERT_LABELS[c.cert_type],
            "status": c.status.value,
            "expiry": c.expiry.isoformat() if c.expiry else None,
            "reference": latest.reference if latest else None,
            "epc_rating": latest.epc_rating if latest else None,
            "outcome": latest.outcome if latest else None,
            "message": c.message,
        })
    return {
        "property": {
            "address": prop.address,
            "postcode": prop.postcode,
            "bedrooms": prop.bedrooms,
            "occupants": prop.occupants,
            "rent_amount_gbp": prop.rent_amount_gbp,
            "rent_frequency": prop.rent_frequency,
            "bills_included": prop.bills_included,
        },
        "certificates": certs,
        "ready_to_register": all(c.status in (Status.OK, Status.DUE_SOON) for c in checks),
        "register_region": register["name"] if register else None,
        "register_by": register["deadline"].isoformat() if register and register["deadline"] else None,
        "annual_fee_gbp": PRS_DATABASE_FEE_GBP,
    }


# ---------- accounts ----------

def _auth_page(request: Request, page: str, error: str = "", email: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, page, {"error": error, "email": email, "user": None},
                                      status_code=status_code)


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    return _auth_page(request, "signup.html")


@app.post("/signup")
def signup(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    name: str = Form(""),
    session: Session = Depends(get_session),
):
    email = email.strip().lower()
    if signup_limiter.retry_after(f"signup:{_ip(request)}"):
        return _auth_page(request, "signup.html", "Too many new accounts from this connection. Try again in an hour.",
                          email, 429)
    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 254:
        return _auth_page(request, "signup.html", "Enter a valid email address.", email, 400)
    problem = password_problem(password, email)
    if problem:
        return _auth_page(request, "signup.html", problem, email, 400)
    if session.exec(select(User).where(User.email == email)).first():
        return _auth_page(request, "signup.html", "An account with that email already exists. Log in instead.", email, 400)
    user = User(email=email, name=name.strip(), password_hash=hash_password(password), last_seen_on=date.today())
    access.start_trial_if_needed(user)
    session.add(user)
    session.commit()
    session.refresh(user)
    signup_limiter.record_failure(f"signup:{_ip(request)}")
    start_session(request, user)
    return RedirectResponse("/", status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _auth_page(request, "login.html")


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...),
          session: Session = Depends(get_session)):
    email = email.strip().lower()
    keys = (f"email:{email}", f"ip:{request.client.host if request.client else 'unknown'}")
    wait = login_limiter.retry_after(*keys)
    if wait:
        minutes = max(1, round(wait / 60))
        return _auth_page(request, "login.html",
                          f"Too many failed attempts. Try again in about {minutes} minute(s), or reset your password.",
                          email, 429)
    user = session.exec(select(User).where(User.email == email)).first()
    if not user or not verify_password(password, user.password_hash):
        login_limiter.record_failure(*keys)
        return _auth_page(request, "login.html", "Email or password is incorrect.", email, 400)
    login_limiter.reset(*keys)
    user.last_seen_on = date.today()
    session.add(user)
    session.commit()
    start_session(request, user)
    return RedirectResponse("/", status_code=303)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@app.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request):
    return templates.TemplateResponse(request, "forgot.html", {"user": None, "sent": False})


@app.post("/forgot", response_class=HTMLResponse)
def forgot(request: Request, email: str = Form(...), session: Session = Depends(get_session)):
    email = email.strip().lower()
    user = session.exec(select(User).where(User.email == email)).first()
    keys = (f"reset:{email}", f"reset-ip:{_ip(request)}")
    if user and reset_limiter.retry_after(*keys):
        user = None  # quietly skip: same page either way, so this can't be used to spam someone's inbox
    if user:
        reset_limiter.record_failure(*keys)
        token = secrets.token_urlsafe(32)
        session.add(PasswordResetToken(
            user_id=user.id, token_hash=_hash_token(token),
            expires_at=datetime.now(timezone.utc) + timedelta(hours=RESET_TOKEN_HOURS),
        ))
        session.commit()
        # APP_URL is the public address; behind a host's proxy the request URL can be an internal one.
        app_url = os.getenv("APP_URL", "").rstrip("/")
        link = f"{app_url}/reset/{token}" if app_url else str(request.url_for("reset_page", token=token))
        try:
            send(new_message(user.email, "Reset your Keyset password", (
                f"Hi {user.name or 'there'},\n\nUse this link to choose a new password. "
                f"It works once and expires in {RESET_TOKEN_HOURS} hour.\n\n{link}\n\n"
                "If you didn't ask for this, you can ignore this email; your password hasn't changed."
            )))
        except Exception:
            # An error here would reveal that the email has an account, so log it and carry on.
            logging.getLogger(__name__).exception("Password reset email failed for user %s", user.id)
    # Same response either way, so the page can't be used to find out who has an account.
    return templates.TemplateResponse(request, "forgot.html", {"user": None, "sent": True})


def _valid_reset(session: Session, token: str) -> PasswordResetToken | None:
    record = session.exec(select(PasswordResetToken).where(PasswordResetToken.token_hash == _hash_token(token))).first()
    if not record or record.used:
        return None
    expires = record.expires_at if record.expires_at.tzinfo else record.expires_at.replace(tzinfo=timezone.utc)
    return record if expires > datetime.now(timezone.utc) else None


@app.get("/reset/{token}", response_class=HTMLResponse, name="reset_page")
def reset_page(token: str, request: Request, session: Session = Depends(get_session)):
    valid = _valid_reset(session, token) is not None
    return templates.TemplateResponse(request, "reset.html", {"user": None, "valid": valid, "token": token, "error": ""},
                                      status_code=200 if valid else 400)


@app.post("/reset/{token}", response_class=HTMLResponse)
def reset_password(token: str, request: Request, password: str = Form(...), session: Session = Depends(get_session)):
    record = _valid_reset(session, token)
    if not record:
        return templates.TemplateResponse(request, "reset.html", {"user": None, "valid": False, "token": token, "error": ""},
                                          status_code=400)
    user = session.get(User, record.user_id)
    problem = password_problem(password, user.email if user else "")
    if problem:
        return templates.TemplateResponse(request, "reset.html", {
            "user": None, "valid": True, "token": token, "error": problem}, status_code=400)
    user.password_hash = hash_password(password)
    end_all_sessions(user)  # anyone logged in with the old password is logged out
    for other in session.exec(select(PasswordResetToken).where(PasswordResetToken.user_id == user.id)).all():
        other.used = True  # every other reset link stops working too
        session.add(other)
    session.add(user)
    session.commit()
    login_limiter.reset(f"email:{user.email}")
    try:  # tell the owner of the account, so a reset they didn't make gets noticed
        send(new_message(user.email, "Your Keyset password was changed",
                         f"Hi {user.name or 'there'},\n\nThe password for your Keyset account was just changed and "
                         "you've been logged out everywhere else.\n\nIf this was you, there's nothing to do. If it "
                         f"wasn't, reset your password straight away at {public_url(request, '/forgot')} and reply to "
                         "this email so we can help.\n\nKeyset"))
    except Exception:
        logging.getLogger(__name__).exception("Password-changed email failed for user %s", user.id)
    start_session(request, user)
    flash(request, "Password changed. You're logged in.")
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, session: Session = Depends(get_session)):
    try:
        user = current_user(request, session)
        end_all_sessions(user)  # the old cookie can't be replayed after logging out
        session.add(user)
        session.commit()
    except LoginRequired:
        pass
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(current_user)):
    calendar_url = public_url(request, f"/calendar/{user.calendar_token}.ics")
    return templates.TemplateResponse(request, "settings.html", {"user": user, "calendar_url": calendar_url})


@app.post("/settings/reminders")
def update_reminders(request: Request, enabled: bool = Form(False), user: User = Depends(current_user),
                     session: Session = Depends(get_session)):
    user.reminders_enabled = enabled
    session.add(user)
    session.commit()
    flash(request, "Email reminders turned on." if enabled else "Email reminders turned off.")
    return RedirectResponse("/settings", status_code=303)


# ---------- legal pages and account deletion ----------

@app.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "privacy.html", {"user": _optional_user(request, session)})


@app.get("/terms", response_class=HTMLResponse)
def terms_page(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "terms.html", {"user": _optional_user(request, session)})


@app.get("/cookies", response_class=HTMLResponse)
def cookies_page(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "cookies.html", {"user": _optional_user(request, session)})


def _optional_user(request: Request, session: Session) -> User | None:
    try:
        return current_user(request, session)
    except LoginRequired:
        return None


@app.post("/settings/delete-account", response_class=HTMLResponse)
def delete_account(request: Request, password: str = Form(...), user: User = Depends(current_user),
                   session: Session = Depends(get_session)):
    """Erase the landlord's account and everything in it, including uploaded files."""
    if not verify_password(password, user.password_hash):
        calendar_url = public_url(request, f"/calendar/{user.calendar_token}.ics")
        return templates.TemplateResponse(request, "settings.html", {
            "user": user, "calendar_url": calendar_url,
            "delete_error": "That password isn't right, so your account was not deleted.",
        }, status_code=400)
    erase_user(session, user, UPLOAD_DIR)
    request.session.clear()
    flash(request, "Your account and all its data have been deleted.")
    return RedirectResponse("/", status_code=303)


@app.post("/settings/digest")
def update_digest(request: Request, enabled: bool = Form(False), user: User = Depends(current_user),
                  session: Session = Depends(get_session)):
    user.digest_enabled = enabled
    session.add(user)
    session.commit()
    flash(request, "Monthly action plan email turned on." if enabled else "Monthly action plan email turned off.")
    return RedirectResponse("/settings", status_code=303)


# ---------- AI assistant ----------

def _assistant_page(request: Request, user: User, session: Session, error: str = "", draft: str = "",
                    status_code: int = 200):
    used = assistant.questions_today(session, user)
    return templates.TemplateResponse(request, "assistant.html", {
        "user": user, "messages": assistant.history(session, user), "error": error, "draft": draft,
        "suggestions": assistant.SUGGESTED_QUESTIONS, "remaining": max(0, assistant.daily_limit(user) - used),
        "ai_on": bool(os.getenv("ANTHROPIC_API_KEY")),
    }, status_code=status_code)


@app.get("/assistant", response_class=HTMLResponse)
def assistant_page(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    return _assistant_page(request, user, session)


@app.post("/assistant", response_class=HTMLResponse)
def ask_assistant(request: Request, question: str = Form(""), user: User = Depends(current_user),
                  session: Session = Depends(get_session)):
    # plain def: FastAPI runs it in a worker thread, so a slow AI answer doesn't hold up other requests
    try:
        assistant.ask(session, user, question)
    except ValueError as exc:
        return _assistant_page(request, user, session, error=str(exc), draft=question, status_code=400)
    return RedirectResponse("/assistant#latest", status_code=303)


@app.post("/assistant/clear")
def clear_assistant(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    for m in session.exec(select(AssistantMessage).where(AssistantMessage.user_id == user.id)).all():
        session.delete(m)
    session.commit()
    flash(request, "Conversation cleared.")
    return RedirectResponse("/assistant", status_code=303)


# ---------- reports and exports ----------

@app.get("/report.pdf")
def compliance_report(user: User = Depends(current_user), session: Session = Depends(get_session)):
    props = session.exec(select(Property).where(Property.user_id == user.id).order_by(Property.address)).all()
    pdf = build_report(user, props)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="rental-compliance-report-{date.today().isoformat()}.pdf"',
        "Cache-Control": "private, no-store",
    })


def _row(obj, skip=()) -> dict:
    out = {}
    for key, value in obj.model_dump().items():
        if key in skip:
            continue
        out[key] = value.isoformat() if hasattr(value, "isoformat") else value
    return out


@app.get("/settings/export.zip")
def export_data(user: User = Depends(current_user), session: Session = Depends(get_session)):
    """Everything we hold about the landlord, with their uploaded files, as one ZIP."""
    import zipfile

    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    data = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "account": _row(user, skip={"password_hash", "calendar_token"}),
        "properties": [],
        "assistant_conversation": [_row(m) for m in assistant.history(session, user, limit=10_000)],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in props:
            evidence = session.exec(select(EvidenceEntry).where(EvidenceEntry.property_id == p.id)).all()
            record = _row(p)
            record["certificates"] = [_row(c) for c in p.certificates]
            record["right_to_rent_checks"] = [_row(c) for c in p.right_to_rent]
            record["evidence_log"] = [_row(e) for e in evidence]
            record["rent_payments"] = [_row(r) for r in p.rent_payments]
            record["repairs"] = [_row(r) for r in p.repairs]
            invs = session.exec(select(Inventory).where(Inventory.property_id == p.id)).all()
            record["inventories"] = [{**_row(i), "items": [_row(x) for x in i.items]} for i in invs]
            data["properties"].append(record)
            photos = [x.photo_file for i in invs for x in i.items]
            for name in [c.file_name for c in p.certificates] + [e.file_name for e in evidence] + photos:
                path = UPLOAD_DIR / (name or "")
                if name and path.is_file():
                    z.write(path, f"files/{name}")
        data["tax_records"] = [_row(t) for t in session.exec(select(Transaction).where(Transaction.user_id == user.id))]
        data["subscription_notices"] = [_row(e) for e in session.exec(
            select(SubscriptionEvent).where(SubscriptionEvent.user_id == user.id))]
        z.writestr("keyset-data.json", json.dumps(data, indent=2, ensure_ascii=False))
        z.writestr("README.txt", "Your Keyset data.\n\nkeyset-data.json has every record. The files folder "
                                 "has your uploaded certificates and evidence; each record's file_name says which is which.\n")
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="keyset-data-{date.today().isoformat()}.zip"',
        "Cache-Control": "private, no-store",
    })


# ---------- try the demo ----------

@app.post("/demo")
def start_demo(request: Request, session: Session = Depends(get_session)):
    ip = f"demo:{request.client.host if request.client else 'unknown'}"
    if demo_limiter.retry_after(ip):
        raise HTTPException(429, "You've opened several demos recently. Please try again in an hour.")
    demo_limiter.record_failure(ip)
    cleanup_demos(session, UPLOAD_DIR)
    user = create_demo_user(session)
    start_session(request, user)
    flash(request, "Welcome to the demo. This sample account is deleted after 24 hours.")
    return RedirectResponse("/", status_code=303)


# ---------- landing page and founding list ----------

def landing(request: Request, session: Session, error: str = "", status_code: int = 200):
    return templates.TemplateResponse(request, "landing.html", {
        "user": None, "price": founding_price(), "error": error,
        "days_to_deadline": max(0, (REGISTER_DEADLINE - date.today()).days),
        "faq": [{"q": q, "a": a, "ld": {"@type": "Question", "name": q,
                                        "acceptedAnswer": {"@type": "Answer", "text": a}}} for q, a in LANDING_FAQ],
    }, status_code=status_code)


@app.post("/waitlist", response_class=HTMLResponse)
def join_waitlist(request: Request, email: str = Form(...), properties_count: str = Form(""),
                  session: Session = Depends(get_session)):
    email = email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1] or len(email) > 254:
        return landing(request, session, "Enter a valid email address.", 400)
    if signup_limiter.retry_after(f"waitlist:{_ip(request)}"):
        return landing(request, session, "Too many sign-ups from this connection. Try again in an hour.", 429)
    signup_limiter.record_failure(f"waitlist:{_ip(request)}")
    price = founding_price()
    count = int(properties_count) if properties_count.isdigit() else None
    if not session.exec(select(WaitlistSignup).where(WaitlistSignup.email == email)).first():
        session.add(WaitlistSignup(email=email, variant="founding", price_gbp=price,
                                   properties_count=count))
        session.commit()
    return templates.TemplateResponse(request, "waitlist_thanks.html", {"user": None, "price": price})


ADMIN_CONFIRM_MINUTES = 30


def require_admin(request: Request, user: User, session: Session) -> RedirectResponse | None:
    """Owner pages: only for ADMIN_EMAILS, and only after re-entering the password in the last 30 minutes.

    Every visit is written to the AdminAccessLog. Returns a redirect to the password check when it's needed.
    """
    if user.email.lower() not in ADMIN_EMAILS:
        raise HTTPException(404, "Not found")  # don't reveal that the page exists
    confirmed = request.session.get("admin_ok_until", 0)
    if confirmed < datetime.now(timezone.utc).timestamp():
        return RedirectResponse(f"/admin/confirm?next={quote(request.url.path)}", status_code=303)
    session.add(AdminAccessLog(admin_email=user.email, path=request.url.path))
    session.commit()
    return None


@app.get("/admin/confirm", response_class=HTMLResponse)
def admin_confirm_page(request: Request, next: str = "/admin", user: User = Depends(current_user)):
    if user.email.lower() not in ADMIN_EMAILS:
        raise HTTPException(404, "Not found")
    return templates.TemplateResponse(request, "admin_confirm.html", {"user": user, "next": _safe_admin_next(next)})


def _safe_admin_next(path: str) -> str:
    return path if path in ("/admin", "/admin/stats") else "/admin"


@app.post("/admin/confirm", response_class=HTMLResponse)
def admin_confirm(request: Request, password: str = Form(...), next: str = Form("/admin"),
                  user: User = Depends(current_user), session: Session = Depends(get_session)):
    if user.email.lower() not in ADMIN_EMAILS:
        raise HTTPException(404, "Not found")
    key = f"admin:{user.id}"
    if login_limiter.retry_after(key):
        return templates.TemplateResponse(request, "admin_confirm.html", {
            "user": user, "next": _safe_admin_next(next), "error": "Too many wrong passwords. Try again in 15 minutes.",
        }, status_code=429)
    if not verify_password(password, user.password_hash):
        login_limiter.record_failure(key)
        return templates.TemplateResponse(request, "admin_confirm.html", {
            "user": user, "next": _safe_admin_next(next), "error": "That password isn't right.",
        }, status_code=400)
    request.session["admin_ok_until"] = datetime.now(timezone.utc).timestamp() + ADMIN_CONFIRM_MINUTES * 60
    return RedirectResponse(_safe_admin_next(next), status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def owner_dashboard(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    """Counts and account details only. Never landlords' certificates, tenants or documents."""
    if (redirect := require_admin(request, user, session)) is not None:
        return redirect
    from app.owner import owner_stats
    return templates.TemplateResponse(request, "admin.html", {
        "user": user, "stats": owner_stats(session), "price": founding_price(),
    })


@app.get("/admin/stats", response_class=HTMLResponse)
def admin_stats(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    if (redirect := require_admin(request, user, session)) is not None:
        return redirect
    signups = session.exec(select(WaitlistSignup).order_by(WaitlistSignup.created_at.desc())).all()
    return templates.TemplateResponse(request, "admin_stats.html", {
        "user": user, "signups": signups, "price": founding_price(),
    })


# ---------- pages ----------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, session: Session = Depends(get_session)):
    """Logged-in landlords see their dashboard; everyone else sees the landing page."""
    try:
        user = current_user(request, session)
    except LoginRequired:
        return landing(request, session)
    return dashboard(request, user, session)


def _with_label(check) -> str:
    """One line for the dashboard. Certificate messages already start with their label."""
    if isinstance(check, LegalCheck):
        return f"{check.label}: {check.message[0].lower()}{check.message[1:]}"
    return check.message


def dashboard(request: Request, user: User, session: Session, error: str = "", status_code: int = 200):
    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    rows = []
    lights = {"ok": 0, "soon": 0, "bad": 0}
    for p in props:
        checks = property_checks(p)
        everything = checks + legal_checks(p)
        for c in everything:
            key = "ok" if c.status is Status.OK else ("soon" if c.status in (Status.DUE_SOON, Status.NEEDS_DETAILS)
                                                       else "bad")
            lights[key] += 1
        urgent = sorted((c for c in everything if c.status is not Status.OK), key=lambda c: STATUS_ORDER.index(c.status))
        rows.append({
            "property": p, "status": overall_status(everything),
            "next": _with_label(urgent[0]) if urgent else "Everything is up to date.",
            "valid": sum(1 for c in checks if c.status in (Status.OK, Status.DUE_SOON)),
            "required": len(checks),
        })
    rows.sort(key=lambda r: STATUS_ORDER.index(r["status"]))  # most urgent first
    needs_action = sum(1 for r in rows if r["status"] is not Status.OK)
    plan = action_plan(props)
    total = sum(lights.values())
    rent_months = rent_by_month(props)
    return templates.TemplateResponse(request, "index.html", {
        "user": user, "rows": rows, "needs_action": needs_action, "plan": plan, "error": error,
        "timeline": timeline(props), "timeline_months": timeline_months(),
        "rent_months": rent_months, "rent_total": sum(m.total for m in rent_months),
        "has_tenancy": any(p.tenancy_start for p in props),
        "lights": lights, "score": round(100 * lights["ok"] / total) if total else 0,
        "fee_total": PRS_DATABASE_FEE_GBP * len(props),
    }, status_code=status_code)


@app.get("/plan", response_class=HTMLResponse)
def plan_page(request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    plan = action_plan(props)
    groups = [
        ("now", "Do now", "Overdue, expired or failing. These carry the biggest risk."),
        ("soon", "Coming up in the next 30 days", "Book these now so nothing lapses."),
        ("details", "Details to add", "We need a bit more information to track these properly."),
    ]
    return templates.TemplateResponse(request, "plan.html", {
        "user": user, "plan": plan, "groups": groups, "has_properties": bool(props),
    })


POSTCODE_RE = re.compile(r"^([A-Z]{1,2}[0-9][A-Z0-9]?)([0-9][A-Z]{2})$")


def clean_postcode(raw: str) -> str:
    """'n w 4 3 a b' -> 'NW4 3AB'. Raises ValueError for anything that isn't a UK postcode."""
    compact = re.sub(r"\s+", "", raw or "").upper()
    m = POSTCODE_RE.match(compact)
    if not m:
        raise ValueError("Enter a full UK postcode, like NW4 3AB.")
    return f"{m.group(1)} {m.group(2)}"


def clean_property(address: str, postcode: str, bedrooms: int, occupants: int, rent: float,
                   frequency: str) -> dict:
    address = " ".join((address or "").split())
    if not address:
        raise ValueError("Enter the property's address.")
    if len(address) > 200:
        raise ValueError("Keep the address under 200 characters.")
    if not math.isfinite(rent) or not 0 <= rent <= 100_000:
        raise ValueError("Enter the rent as an amount between £0 and £100,000.")
    if not 0 <= bedrooms <= 50:
        raise ValueError("Enter a number of bedrooms between 0 and 50.")
    if not 0 <= occupants <= 100:
        raise ValueError("Enter a number of people between 0 and 100.")
    return {"address": address, "postcode": clean_postcode(postcode), "bedrooms": bedrooms, "occupants": occupants,
            "rent_amount_gbp": round(rent, 2),
            "rent_frequency": frequency if frequency in ("monthly", "weekly", "four_weekly") else "monthly"}


@app.post("/properties")
def create_property(
    request: Request,
    address: str = Form(...),
    postcode: str = Form(...),
    bedrooms: int = Form(1),
    occupants: int = Form(1),
    rent_amount_gbp: float = Form(0),
    rent_frequency: str = Form("monthly"),
    bills_included: bool = Form(False),
    has_gas: bool = Form(False),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    try:
        fields = clean_property(address, postcode, bedrooms, occupants, rent_amount_gbp, rent_frequency)
    except ValueError as exc:
        return dashboard(request, user, session, error=str(exc), status_code=400)
    prop = Property(user_id=user.id, bills_included=bills_included, has_gas=has_gas, **fields)
    session.add(prop)
    session.commit()
    session.refresh(prop)
    flash(request, "Property added. Upload its certificates next.")
    return RedirectResponse(f"/properties/{prop.id}", status_code=303)


@app.get("/properties/{property_id}", response_class=HTMLResponse)
def property_page(property_id: int, request: Request, user: User = Depends(current_user),
                  session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    checks = property_checks(prop)
    pending = [c for c in prop.certificates if not c.approved]
    approved = sorted((c for c in prop.certificates if c.approved),
                      key=lambda c: (c.issue_date or c.expiry_date or date.min), reverse=True)
    return templates.TemplateResponse(request, "property.html", {
        "user": user, "prop": prop, "checks": checks, "status": overall_status(checks),
        # The wallet's front card is the last one, so the certificate that most needs attention goes last.
        "wallet_checks": sorted(checks, key=lambda c: STATUS_ORDER.index(c.status), reverse=True),
        "pending": pending, "approved": approved, "labels": CERT_LABELS, "CertType": CertType,
        "legal": legal_checks(prop), "is_let": is_let(prop), "in_england": in_england(prop.postcode),
        "counts": property_counts(session, prop),
    })


@app.get("/properties/{property_id}/edit", response_class=HTMLResponse)
def edit_property_page(property_id: int, request: Request, user: User = Depends(current_user),
                       session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    return templates.TemplateResponse(request, "property_edit.html", {"user": user, "prop": prop, "error": ""})


@app.post("/properties/{property_id}/edit")
def edit_property(
    property_id: int,
    request: Request,
    address: str = Form(...),
    postcode: str = Form(...),
    bedrooms: int = Form(1),
    occupants: int = Form(1),
    rent_amount_gbp: float = Form(0),
    rent_frequency: str = Form("monthly"),
    bills_included: bool = Form(False),
    has_gas: bool = Form(False),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    prop = get_property(session, property_id, user)
    try:
        fields = clean_property(address, postcode, bedrooms, occupants, rent_amount_gbp, rent_frequency)
    except ValueError as exc:
        return templates.TemplateResponse(request, "property_edit.html", {
            "user": user, "prop": prop, "error": str(exc)}, status_code=400)
    for key, value in fields.items():
        setattr(prop, key, value)
    prop.bills_included, prop.has_gas = bills_included, has_gas
    session.add(prop)
    session.commit()
    flash(request, "Property details saved.")
    return RedirectResponse(f"/properties/{prop.id}", status_code=303)


@app.post("/properties/{property_id}/delete")
def delete_property(property_id: int, request: Request, user: User = Depends(current_user),
                    session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    if session.exec(select(EvidenceEntry.id).where(EvidenceEntry.property_id == prop.id)).first():
        raise HTTPException(400, "This property has entries in its evidence log, so it can't be deleted. "
                                 "Keep the record in case of a dispute.")
    if prop.rent_payments or prop.repairs or \
            session.exec(select(Inventory.id).where(Inventory.property_id == prop.id)).first() or \
            session.exec(select(Transaction.id).where(Transaction.property_id == prop.id)).first():
        raise HTTPException(400, "This property has rent, repair or inventory records, so it can't be deleted. "
                                 "Keep them in case of a dispute.")
    files = [UPLOAD_DIR / c.file_name for c in prop.certificates if c.file_name]
    for cert in list(prop.certificates):
        session.delete(cert)
    for check in list(prop.right_to_rent):
        session.delete(check)
    session.delete(prop)
    session.commit()
    for path in files:
        path.unlink(missing_ok=True)
    flash(request, "Property deleted.")
    return RedirectResponse("/", status_code=303)


# ---------- tenancy: deposit, written terms, HMO licence, Right to Rent ----------

def _optional_date(text: str, label: str, today: date) -> date | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"Enter {label} as a date.") from None
    if value.year < 1990 or value > today + timedelta(days=3650):
        raise ValueError(f"Check {label}: {value.day} {value:%b %Y} doesn't look right.")
    return value


def _tenancy_page(request: Request, user: User, prop: Property, error: str = "", status_code: int = 200,
                  suggested: dict | None = None, facts=None):
    return templates.TemplateResponse(request, "tenancy.html", {
        "user": user, "prop": prop, "error": error, "schemes": DEPOSIT_SCHEMES,
        "suggested": suggested or {}, "facts": facts, "doc_types": DOC_TYPES,
        "cap": deposit_cap(prop), "rtr": latest_rtr_checks(prop), "today": date.today().isoformat(),
        "regions": REGIONS, "register": register_info(prop),
    }, status_code=status_code)


@app.get("/properties/{property_id}/tenancy", response_class=HTMLResponse)
def tenancy_page(property_id: int, request: Request, user: User = Depends(current_user),
                 session: Session = Depends(get_session)):
    return _tenancy_page(request, user, get_property(session, property_id, user))


@app.post("/properties/{property_id}/tenancy", response_class=HTMLResponse)
def save_tenancy(
    property_id: int,
    request: Request,
    tenancy_start: str = Form(""),
    deposit_amount_gbp: str = Form(""),
    deposit_received_on: str = Form(""),
    deposit_protected_on: str = Form(""),
    deposit_scheme: str = Form(""),
    prescribed_info_on: str = Form(""),
    written_terms_on: str = Form(""),
    hmo_licence_required: bool = Form(False),
    hmo_licence_number: str = Form(""),
    hmo_licence_expiry: str = Form(""),
    register_region: str = Form(""),
    registered_on: str = Form(""),
    registration_number: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    prop = get_property(session, property_id, user)
    today = date.today()
    try:
        dates = {
            "tenancy_start": _optional_date(tenancy_start, "the tenancy start date", today),
            "deposit_received_on": _optional_date(deposit_received_on, "the date you received the deposit", today),
            "deposit_protected_on": _optional_date(deposit_protected_on, "the date the deposit was protected", today),
            "prescribed_info_on": _optional_date(prescribed_info_on, "the date you gave the prescribed information", today),
            "written_terms_on": _optional_date(written_terms_on, "the date you gave the written terms", today),
            "hmo_licence_expiry": _optional_date(hmo_licence_expiry, "the licence expiry date", today),
            "registered_on": _optional_date(registered_on, "the date you registered", today),
        }
        if dates["registered_on"] and dates["registered_on"] > today:
            raise ValueError("The registration date can't be in the future.")
        amount = None
        if deposit_amount_gbp.strip():
            try:
                amount = float(deposit_amount_gbp.replace("£", "").replace(",", ""))
            except ValueError:
                raise ValueError("Enter the deposit as an amount in pounds, like 1500.") from None
            if not math.isfinite(amount) or not 0 <= amount <= 100_000:
                raise ValueError("Enter the deposit as an amount between £0 and £100,000.")
        for key in ("deposit_protected_on", "prescribed_info_on"):
            if dates[key] and dates["deposit_received_on"] and dates[key] < dates["deposit_received_on"]:
                raise ValueError("Protection and prescribed information dates can't be before you received the deposit.")
    except ValueError as exc:
        return _tenancy_page(request, user, prop, error=str(exc), status_code=400)

    for key, value in dates.items():
        setattr(prop, key, value)
    prop.deposit_amount_gbp = amount
    prop.deposit_scheme = deposit_scheme if deposit_scheme in DEPOSIT_SCHEMES else None
    prop.hmo_licence_required = hmo_licence_required
    prop.hmo_licence_number = hmo_licence_number.strip()[:60] or None
    prop.register_region = register_region if register_region in REGIONS else None
    prop.registration_number = registration_number.strip()[:40] or None
    session.add(prop)
    session.commit()
    flash(request, "Tenancy details saved.")
    return RedirectResponse(f"/properties/{prop.id}#tenancy", status_code=303)


@app.post("/properties/{property_id}/tenancy/read", response_class=HTMLResponse)
def read_tenancy_doc(property_id: int, request: Request, file: UploadFile = File(...),
                     user: User = Depends(current_user), session: Session = Depends(get_session)):
    """Read a tenancy document and pre-fill the form. Nothing is saved, and the file isn't kept."""
    prop = get_property(session, property_id, user)
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        return _tenancy_page(request, user, prop, error="That file is over 10 MB. Try a smaller scan or photo.",
                             status_code=400)
    detected = detect_file(data)
    if not detected:
        return _tenancy_page(request, user, prop, error="Upload a PDF or a photo (JPEG, PNG or WebP).", status_code=400)
    facts = read_tenancy_document(data, detected[0])
    suggested = facts.suggestions()
    if not suggested and not facts.tenants:
        return _tenancy_page(request, user, prop, status_code=200, facts=facts,
                             error=facts.notes or "We couldn't find any tenancy details in that document.")
    return _tenancy_page(request, user, prop, suggested=suggested, facts=facts)


@app.post("/properties/{property_id}/right-to-rent", response_class=HTMLResponse)
def add_right_to_rent(
    property_id: int,
    request: Request,
    tenant_name: str = Form(...),
    checked_on: str = Form(...),
    time_limited: str = Form("no"),
    permission_ends: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    prop = get_property(session, property_id, user)
    today = date.today()
    try:
        name = tenant_name.strip()[:120]
        if not name:
            raise ValueError("Enter the tenant's name.")
        checked = _optional_date(checked_on, "the date of the check", today)
        if not checked:
            raise ValueError("Enter the date of the check.")
        if checked > today:
            raise ValueError("The check date can't be in the future.")
        limited = time_limited == "yes"
        ends = _optional_date(permission_ends, "the date their permission ends", today) if limited else None
        if limited and not ends:
            raise ValueError("Enter the date their permission to stay ends, so we can time the follow-up check.")
        if limited and ends < checked:
            raise ValueError("Their permission to stay ends before the date of the check. Check both dates.")
    except ValueError as exc:
        return _tenancy_page(request, user, prop, error=str(exc), status_code=400)
    session.add(RightToRentCheck(property_id=prop.id, tenant_name=name, checked_on=checked,
                                 time_limited=limited, permission_ends=ends))
    session.commit()
    flash(request, f"Right to Rent check for {name} saved.")
    return RedirectResponse(f"/properties/{prop.id}/tenancy#right-to-rent", status_code=303)


@app.post("/right-to-rent/{check_id}/delete")
def delete_right_to_rent(check_id: int, request: Request, user: User = Depends(current_user),
                         session: Session = Depends(get_session)):
    check = session.get(RightToRentCheck, check_id)
    if not check:
        raise HTTPException(404, "Not found")
    prop = get_property(session, check.property_id, user)  # 404 unless it's this landlord's property
    # Remove every record for this tenant at this property (they've moved out).
    name = check.tenant_name.strip().lower()
    for c in list(prop.right_to_rent):
        if c.tenant_name.strip().lower() == name:
            session.delete(c)
    session.commit()
    flash(request, f"Removed {check.tenant_name} from Right to Rent checks.")
    return RedirectResponse(f"/properties/{prop.id}/tenancy#right-to-rent", status_code=303)


@app.post("/properties/{property_id}/certificates")
def upload_certificate(  # plain def: FastAPI runs it in a worker thread, so slow AI reads don't block others
    property_id: int,
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    prop = get_property(session, property_id, user)
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, "File is larger than 10 MB.")
    detected = detect_file(data)  # trust the file's content, not its name or the browser's label
    if detected is None:
        raise HTTPException(400, "Upload a PDF, JPG, PNG or WEBP file.")
    media_type, extension = detected

    result = extract(data, media_type)
    stored_path = UPLOAD_DIR / f"{uuid.uuid4().hex}{extension}"
    stored_path.write_bytes(data)
    try:
        cert = Certificate(
            property_id=prop.id,
            cert_type=(result.cert_type or CertType.GAS_SAFETY).value,
            issue_date=result.issue_date,
            expiry_date=result.expiry_date,
            epc_rating=result.epc_rating,
            outcome=result.outcome,
            reference=result.reference,
            file_name=stored_path.name,
            extracted_by=result.method,
            approved=False,
        )
        session.add(cert)
        session.commit()
        session.refresh(cert)
    except Exception:
        stored_path.unlink(missing_ok=True)  # never leave an orphaned file behind
        raise
    note = f"?note={quote(result.notes)}" if result.notes else ""
    return RedirectResponse(f"/certificates/{cert.id}/review{note}", status_code=303)


MEDIA_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
PRIVATE_FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}


@app.get("/certificates/{cert_id}/file")
def certificate_file(cert_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    cert = get_certificate(session, cert_id, user)
    path = UPLOAD_DIR / (cert.file_name or "")
    if not cert.file_name or not path.is_file():
        raise HTTPException(404, "File not found")
    return FileResponse(path, media_type=MEDIA_TYPES.get(path.suffix, "application/octet-stream"),
                        headers={**PRIVATE_FILE_HEADERS, "Content-Disposition": "inline"})


def _review_page(request: Request, user: User, cert: Certificate, note: str = "", error: str = "",
                 values: dict | None = None, status_code: int = 200):
    return templates.TemplateResponse(request, "review.html", {
        "user": user, "cert": cert, "labels": CERT_LABELS, "note": note, "error": error,
        "outcomes": EICR_OUTCOMES, "v": values or {
            "cert_type": cert.cert_type, "issue_date": cert.issue_date.isoformat() if cert.issue_date else "",
            "expiry_date": cert.expiry_date.isoformat() if cert.expiry_date else "",
            "epc_rating": cert.epc_rating or "", "outcome": cert.outcome or "", "reference": cert.reference or "",
            "given_to_tenants_on": cert.given_to_tenants_on.isoformat() if cert.given_to_tenants_on else "",
        },
    }, status_code=status_code)


@app.get("/certificates/{cert_id}/review", response_class=HTMLResponse)
def review_certificate(cert_id: int, request: Request, note: str = "", user: User = Depends(current_user),
                       session: Session = Depends(get_session)):
    return _review_page(request, user, get_certificate(session, cert_id, user), note=note)


EARLIEST_YEAR = 1990
LATEST_EXPIRY_YEARS = 20


def validate_certificate(cert_type: CertType, issue: str, expiry: str, rating: str, outcome: str,
                         today: date | None = None) -> tuple[str, date | None, date | None]:
    """Check the details a landlord approves. Returns (error, issue date, expiry date)."""
    today = today or date.today()

    def parse(text: str) -> date | None | str:
        if not text:
            return None
        try:
            return date.fromisoformat(text)
        except ValueError:
            return "invalid"

    issue_d, expiry_d = parse(issue.strip()), parse(expiry.strip())
    if issue_d == "invalid" or expiry_d == "invalid":
        return "Enter a valid date, for example 15/01/2026.", None, None
    if issue_d and issue_d > today:
        return "The issue date can't be in the future.", None, None
    if issue_d and issue_d.year < EARLIEST_YEAR:
        return "Enter a valid date for the inspection.", None, None
    if expiry_d and not (EARLIEST_YEAR <= expiry_d.year <= today.year + LATEST_EXPIRY_YEARS):
        return "Enter a valid date for the expiry.", None, None
    if not issue_d and not expiry_d:
        return "Add an issue date or an expiry date.", None, None
    if issue_d and expiry_d and expiry_d < issue_d:
        return "The expiry date can't be before the issue date.", None, None
    if cert_type is CertType.EPC and rating.strip().upper() not in EPC_RATINGS:
        return "Enter the EPC rating, a letter from A to G.", None, None
    if cert_type is CertType.EICR and outcome not in EICR_OUTCOMES:
        return "Choose the EICR result shown on the report.", None, None
    return "", issue_d, expiry_d


@app.post("/certificates/{cert_id}/approve")
def approve_certificate(
    request: Request,
    cert_id: int,
    cert_type: CertType = Form(...),
    issue_date: str = Form(""),
    expiry_date: str = Form(""),
    epc_rating: str = Form(""),
    outcome: str = Form(""),
    reference: str = Form(""),
    given_to_tenants_on: str = Form(""),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    cert = get_certificate(session, cert_id, user)
    error, issue_d, expiry_d = validate_certificate(cert_type, issue_date, expiry_date, epc_rating, outcome)
    given_d = None
    if not error:
        try:
            given_d = _optional_date(given_to_tenants_on, "the date you gave tenants a copy", date.today())
            if given_d and given_d > date.today():
                error = "The date you gave tenants a copy can't be in the future."
        except ValueError as exc:
            error = str(exc)
    if error:  # show the form again with what they typed, nothing saved
        values = {"cert_type": cert_type.value, "issue_date": issue_date, "expiry_date": expiry_date,
                  "epc_rating": epc_rating, "outcome": outcome, "reference": reference,
                  "given_to_tenants_on": given_to_tenants_on}
        return _review_page(request, user, cert, error=error, values=values, status_code=400)
    cert.cert_type = cert_type.value
    cert.issue_date, cert.expiry_date = issue_d, expiry_d
    cert.epc_rating = epc_rating.strip().upper()[:1] if cert_type is CertType.EPC else None
    cert.outcome = outcome if cert_type is CertType.EICR else None
    cert.reference = reference.strip()[:100] or None
    cert.given_to_tenants_on = given_d
    cert.approved = True
    session.add(cert)
    session.commit()
    flash(request, f"{CERT_LABELS[cert_type]} approved.")
    return RedirectResponse(f"/properties/{cert.property_id}", status_code=303)


@app.get("/properties/{property_id}/pack", response_class=HTMLResponse)
def pack_page(property_id: int, request: Request, user: User = Depends(current_user),
              session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    return templates.TemplateResponse(request, "pack.html", {"user": user, "pack": registration_pack(prop), "prop": prop,
                                                         "register": register_info(prop)})


@app.get("/api/properties/{property_id}/pack")
def pack_json(property_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    return JSONResponse(registration_pack(get_property(session, property_id, user)))


# ---------- evidence vault ----------

@app.get("/properties/{property_id}/evidence", response_class=HTMLResponse)
def evidence_page(property_id: int, request: Request, user: User = Depends(current_user),
                  session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    entries = session.exec(select(EvidenceEntry).where(EvidenceEntry.property_id == prop.id)
                           .order_by(EvidenceEntry.occurred_on.desc(), EvidenceEntry.id.desc())).all()
    return templates.TemplateResponse(request, "evidence.html", {
        "user": user, "prop": prop, "entries": entries, "categories": EVIDENCE_CATEGORIES,
        "today": date.today().isoformat(),
    })


@app.post("/properties/{property_id}/evidence")
async def add_evidence(
    request: Request,
    property_id: int,
    occurred_on: str = Form(...),
    category: str = Form(...),
    title: str = Form(...),
    notes: str = Form(""),
    file: UploadFile | None = File(None),
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    prop = get_property(session, property_id, user)
    if category not in EVIDENCE_CATEGORIES:
        raise HTTPException(400, "Unknown category.")
    try:
        when = date.fromisoformat(occurred_on)
    except ValueError:
        raise HTTPException(400, "Enter a valid date.") from None
    if when > date.today():
        raise HTTPException(400, "The date can't be in the future.")
    if not title.strip():
        raise HTTPException(400, "Add a short title.")

    entry = EvidenceEntry(property_id=prop.id, occurred_on=when, category=category,
                          title=title.strip()[:200], notes=notes.strip()[:5000])
    if file is not None and file.filename:
        if file.content_type not in EVIDENCE_TYPES:
            raise HTTPException(400, "Attach a PDF, image, text file or saved email.")
        data = await file.read()
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(400, "File is larger than 10 MB.")
        stored = f"evidence-{uuid.uuid4().hex}{Path(file.filename).suffix.lower()}"
        (UPLOAD_DIR / stored).write_bytes(data)
        entry.file_name = stored
        entry.original_file_name = Path(file.filename).name[:200]
        entry.file_sha256 = hashlib.sha256(data).hexdigest()
    session.add(entry)
    session.commit()
    flash(request, "Entry saved to the evidence log.")
    return RedirectResponse(f"/properties/{prop.id}/evidence", status_code=303)


@app.get("/evidence/{entry_id}/file")
def evidence_file(entry_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    entry = session.get(EvidenceEntry, entry_id)
    if not entry or not entry.file_name:
        raise HTTPException(404, "File not found")
    get_property(session, entry.property_id, user)  # ownership check
    return FileResponse(UPLOAD_DIR / entry.file_name, filename=entry.original_file_name or entry.file_name,
                        headers=PRIVATE_FILE_HEADERS)


@app.get("/properties/{property_id}/evidence.csv")
def evidence_csv(property_id: int, user: User = Depends(current_user), session: Session = Depends(get_session)):
    prop = get_property(session, property_id, user)
    entries = session.exec(select(EvidenceEntry).where(EvidenceEntry.property_id == prop.id)
                           .order_by(EvidenceEntry.occurred_on, EvidenceEntry.id)).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Category", "Title", "Notes", "Attachment", "SHA-256", "Recorded at (UTC)"])
    for e in entries:
        writer.writerow([e.occurred_on.isoformat(), EVIDENCE_CATEGORIES.get(e.category, e.category), e.title,
                         e.notes, e.original_file_name or "", e.file_sha256 or "",
                         e.recorded_at.strftime("%Y-%m-%d %H:%M:%S")])
    filename = f"evidence-{prop.postcode.replace(' ', '')}.csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


def _calendar_events(props: list[Property]) -> list[dict]:
    events = []
    for p in props:
        for c in property_checks(p):
            if c.expiry:
                events.append({
                    "uid": f"p{p.id}-{c.cert_type.value}-{c.expiry:%Y%m%d}",
                    "date": c.expiry,
                    "summary": f"Renew {CERT_LABELS[c.cert_type]}: {p.address}",
                    "description": c.message,
                })
        for n, c in enumerate(legal_checks(p)):
            if c.due:
                action = "Renew" if c.deadline_word == "expires" else "Due"
                events.append({
                    "uid": f"p{p.id}-{c.key}-{n}-{c.due:%Y%m%d}",
                    "date": c.due,
                    "summary": f"{action}: {c.label}, {p.address}",
                    "description": c.message,
                })
    return events


@app.get("/calendar.ics")
def calendar_download(user: User = Depends(current_user), session: Session = Depends(get_session)):
    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    return Response(build_ics(_calendar_events(props)), media_type="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=rental-compliance.ics"})


@app.get("/calendar/{token}.ics", name="calendar_feed")
def calendar_feed(token: str, session: Session = Depends(get_session)):
    """Private subscription link for calendar apps, which cannot send login cookies."""
    user = session.exec(select(User).where(User.calendar_token == token)).first()
    if not user:
        raise HTTPException(404, "Calendar not found")
    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    return Response(build_ics(_calendar_events(props)), media_type="text/calendar")


# ---------- search engines ----------

PUBLIC_PAGES = ["/", "/privacy", "/terms", "/cookies"]


@app.get("/robots.txt", include_in_schema=False)
def robots(request: Request):
    lines = ["User-agent: *"]
    for path in ("/properties", "/certificates", "/settings", "/admin", "/calendar", "/api", "/reset", "/right-to-rent"):
        lines.append(f"Disallow: {path}")
    lines.append(f"Sitemap: {public_url(request, '/sitemap.xml')}")
    return Response("\n".join(lines) + "\n", media_type="text/plain")


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap(request: Request):
    urls = "".join(f"<url><loc>{public_url(request, p)}</loc></url>" for p in PUBLIC_PAGES)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return Response(xml, media_type="application/xml")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return RedirectResponse("/static/favicon.svg", status_code=301)


@app.get("/.well-known/security.txt", response_class=Response)
def security_txt(request: Request):
    """Tells security researchers how to report a problem (RFC 9116)."""
    contact = os.getenv("CONTACT_EMAIL", "").strip()
    expires = (datetime.now(timezone.utc) + timedelta(days=180)).strftime("%Y-%m-%dT00:00:00Z")
    lines = [f"Contact: mailto:{contact}" if contact else "Contact: " + public_url(request, "/privacy"),
             f"Expires: {expires}", "Preferred-Languages: en", f"Canonical: {public_url(request, '/.well-known/security.txt')}"]
    return Response("\n".join(lines) + "\n", media_type="text/plain")


@app.get("/health")
def health(session: Session = Depends(get_session)):
    """Used by Render and the uptime monitor: checks the database answers and uploads can be saved."""
    from sqlalchemy import text
    problems = []
    try:
        session.exec(text("SELECT 1"))
    except Exception:
        problems.append("database")
    try:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        probe = UPLOAD_DIR / ".health"
        probe.write_text("ok")
    except Exception:
        problems.append("uploads")
    if problems:
        return JSONResponse({"status": "error", "problems": problems}, status_code=503)
    return {"status": "ok"}


# ---------- daily job, called by the Render cron service ----------
# A Render cron job runs on its own machine and can't open this service's disk (where the database lives),
# so it calls this URL instead:  curl -fsS -X POST -H "Authorization: Bearer $CRON_SECRET" $APP_URL/internal/cron/daily
def _cron_secret() -> str:
    key = os.getenv("CRON_SECRET", "").strip()
    return key if len(key) >= 32 else ""  # unset or too short: the URL is switched off


@app.post("/internal/cron/daily")
def cron_daily(request: Request, session: Session = Depends(get_session)):
    from app.reminders import run_all

    expected = _cron_secret()
    given = request.headers.get("authorization", "")
    if not expected or not secrets.compare_digest(given.encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status_code=404)
    try:
        counts, failures = run_all(session)
    except Exception as exc:
        alert_owner("The daily reminders job crashed", f"{type(exc).__name__}: {exc}\nNo reminders were sent today. "
                    "Check the Render logs, fix it, then press Trigger Run on keyset-daily.", key="daily-crash")
        raise
    logging.getLogger(__name__).info("Daily job: %s, %d failure(s)", counts, len(failures))
    if failures:
        alert_owner(f"{len(failures)} reminder email(s) failed today",
                    "These will be retried automatically tomorrow. If it keeps happening, check the email service.\n\n"
                    + "\n".join(failures[:50]), key="daily-failures")
    # A 500 makes the cron run show as failed in Render, so failed emails get noticed (they're retried tomorrow).
    return JSONResponse({**counts, "failures": len(failures)}, status_code=500 if failures else 200)


# ---------- rent, repairs, inventories, sending certificates, billing ----------

from app.features import property_counts, router as features_router  # noqa: E402  (needs the helpers above)

app.include_router(features_router)
