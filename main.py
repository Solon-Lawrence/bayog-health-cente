import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import smtplib
import threading
import time as time_mod
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import bcrypt
import openpyxl
import requests
from dotenv import load_dotenv
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Path as FastAPIPath,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from database import (
    BASE_DIR,
    atomic_enqueue_patients,
    get_backend,
    init_db,
    insert,
    insert_ignore_sql,
    query,
    run,
)
from models import (
    DISPOSITIONS,
    NKA_VALUES,
    PRIORITY_GROUPS,
    CompleteCheckupRequest,
    HouseholdCreateRequest,
    NoticeEmailRequest,
    PatientCreateRequest,
    PatientUpdateRequest,
    PatientVerifyRequest,
    PublicResidentRegisterRequest,
    PublicStatusLookupRequest,
    QueueAddPatientRequest,
    ScheduleCreateRequest,
    TriageVitalsRequest,
    VisitCreateRequest,
    VisitUpdateRequest,
    evaluate_vital_review_flags,
    has_urgent_vital_flags,
    is_valid_contact,
    is_valid_email,
    is_valid_person_name,
    normalize_ph_mobile,
    normalize_purok_address,
    validate_allergies,
    validate_bp,
    validate_clinical_priority,
    validate_temperature,
    validate_urgent_disposition,
    validate_weight_kg,
)

load_dotenv(BASE_DIR / ".env")

# ---------- Settings from Environment ----------
_WEAK_SECRET_PLACEHOLDERS = {
    "",
    "change-this-to-a-long-random-secret-key",
    "bayog-health-center-secret-key-2026",
    "bayog-health-center-secret",
    "secret",
    "changeme",
}


def _load_or_create_secret_key() -> str:
    env_key = os.getenv("BAYOG_SECRET_KEY", "").strip()
    if env_key and env_key.lower() not in _WEAK_SECRET_PLACEHOLDERS and len(env_key) >= 24:
        return env_key
    key_file = BASE_DIR / ".secret_key"
    try:
        if key_file.exists():
            stored = key_file.read_text(encoding="utf-8").strip()
            if len(stored) >= 32:
                return stored
        generated = secrets.token_urlsafe(48)
        key_file.write_text(generated, encoding="utf-8")
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        return generated
    except OSError:
        return secrets.token_urlsafe(48)


SECRET_KEY = _load_or_create_secret_key()
HTTPS_ONLY = os.getenv("BAYOG_HTTPS_ONLY", "0").strip().lower() in ("1", "true", "yes", "on")
SESSION_MAX_AGE_SECONDS = 60 * 60 * 2  # 2 hours (7200 seconds) for shared clinic PC safety
GMAIL_SENDER = os.getenv("BAYOG_GMAIL_SENDER", "").strip()
GMAIL_APP_PASSWORD = os.getenv("BAYOG_GMAIL_APP_PASSWORD", "").strip()
SEMAPHORE_API_KEY = os.getenv("SEMAPHORE_API_KEY", "").strip()

PUROK_OPTIONS = [f"Purok {i}, Brgy. Bayog" for i in range(1, 11)]

# Initialize database (MySQL with automatic SQLite fallback + safe auto-migrations)
init_db()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Barangay Bayog Health Center System",
    description=(
        "Clinical, scheduling, resident verification, check-up queue, and notice management "
        "API for Barangay Bayog Health Center. Protected endpoints require an active staff "
        "session or HTTP Basic authentication."
    ),
    version="2.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax",
    https_only=HTTPS_ONLY,
    max_age=SESSION_MAX_AGE_SECONDS,
)

CACHEABLE_STATIC_PREFIXES = (
    "/static",
    "/docs",
    "/redoc",
    "/openapi.json",
)


@app.middleware("http")
async def security_and_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if not any(path == p or path.startswith(p + "/") for p in CACHEABLE_STATIC_PREFIXES):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
basic_security = HTTPBasic(auto_error=False)


MAX_DB_INT = 2147483647
USERNAME_REGEX = re.compile(r"^[A-Za-z0-9_.-]{3,50}$")
MAX_IMPORT_ROWS = 5000


class _RateLimiter:
    """Thread-safe in-memory sliding-window IP rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def _prune(self, dq: Deque[float], now: float, window_seconds: int) -> None:
        cutoff = now - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def is_limited(self, bucket: str, key: str, max_requests: int, window_seconds: int) -> Tuple[bool, int]:
        now = time_mod.monotonic()
        with self._lock:
            dq = self._hits[(bucket, key)]
            self._prune(dq, now, window_seconds)
            if len(dq) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return True, retry_after
            return False, 0

    def record(self, bucket: str, key: str, window_seconds: int) -> None:
        now = time_mod.monotonic()
        with self._lock:
            dq = self._hits[(bucket, key)]
            self._prune(dq, now, window_seconds)
            dq.append(now)

    def check_and_record(
        self, bucket: str, key: str, max_requests: int, window_seconds: int
    ) -> Tuple[bool, int]:
        now = time_mod.monotonic()
        with self._lock:
            dq = self._hits[(bucket, key)]
            self._prune(dq, now, window_seconds)
            if len(dq) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - dq[0])))
                return True, retry_after
            dq.append(now)
            return False, 0

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


_rate_limiter = _RateLimiter()


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


# Database-backed OTP helpers (password_reset_otps table; never stores OTP or attempts in cookies)
_OTP_TTL_SECONDS = 300
_OTP_MAX_ATTEMPTS = 5


def _hash_reset_token(token: str) -> str:
    return hmac.new(
        SECRET_KEY.encode("utf-8"),
        f"reset-token:{token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _hash_otp(token: str, otp_code: str) -> str:
    return hmac.new(
        SECRET_KEY.encode("utf-8"),
        f"{token}:{otp_code}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _prune_expired_otps() -> None:
    run("DELETE FROM password_reset_otps WHERE expires_at < %s", (time_mod.time(),))


def _create_otp_record(user_id: int, otp_code: str, contact: str) -> str:
    token = secrets.token_urlsafe(24)
    token_hash = _hash_reset_token(token)
    otp_hash = _hash_otp(token, otp_code)
    expires_at = time_mod.time() + _OTP_TTL_SECONDS
    _prune_expired_otps()
    run("DELETE FROM password_reset_otps WHERE user_id = %s", (user_id,))
    insert(
        "INSERT INTO password_reset_otps (token_hash, user_id, otp_hash, contact, expires_at, attempts, created_at) "
        "VALUES (%s, %s, %s, %s, %s, 0, %s)",
        (token_hash, user_id, otp_hash, contact[:100], expires_at, now_str()),
    )
    return token


def _get_otp_record(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    return query(
        "SELECT id, token_hash, user_id, otp_hash, contact, expires_at, attempts "
        "FROM password_reset_otps WHERE token_hash = %s LIMIT 1",
        (_hash_reset_token(token),),
        one=True,
    )


def _delete_otp_record(token: str) -> None:
    if not token:
        return
    run("DELETE FROM password_reset_otps WHERE token_hash = %s", (_hash_reset_token(token),))


# ---------- CSRF Protection (Per-Session Synchronizer Token) ----------
def get_csrf_token(request: Request) -> str:
    tok = request.session.get("csrf_token")
    if not isinstance(tok, str) or len(tok) < 20:
        tok = secrets.token_urlsafe(32)
        request.session["csrf_token"] = tok
    return tok


async def verify_csrf(request: Request) -> None:
    expected = request.session.get("csrf_token")
    if not isinstance(expected, str) or not expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing session CSRF token. Please refresh the page and try again.",
        )
    submitted = request.headers.get("x-csrf-token") or ""
    if not submitted:
        form = await request.form()
        raw_val = form.get("csrf_token")
        submitted = str(raw_val) if raw_val is not None else ""
    if not submitted or not hmac.compare_digest(submitted, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token. Please refresh the page and try again.",
        )


def _is_valid_id(val: int) -> bool:
    return 1 <= val <= MAX_DB_INT


# ---------- Template Filters & Helpers ----------
def safe_int(v: Any, default: int = 0) -> int:
    try:
        s = str(v).strip()
        if not s:
            return default
        return int(s)
    except (TypeError, ValueError):
        return default


def parse_date_obj(v: Any) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()[:10]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_time_parts(v: Any) -> Optional[Tuple[int, int]]:
    if v is None or v == "":
        return None
    if isinstance(v, timedelta):
        secs = int(v.total_seconds())
        return (secs // 3600) % 24, (secs % 3600) // 60
    if isinstance(v, (time, datetime)):
        return v.hour, v.minute
    s = str(v).strip()
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if m:
        h, minute = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= minute <= 59:
            return h, minute
    return None


def t12(v: Any) -> str:
    parts = parse_time_parts(v)
    if not parts:
        return ""
    h, m = parts
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def hhmm(v: Any) -> str:
    parts = parse_time_parts(v)
    if not parts:
        return ""
    h, m = parts
    return f"{h:02d}:{m:02d}"


def longdate(v: Any) -> str:
    d = parse_date_obj(v)
    if not d:
        return str(v or "")
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def calc_age(v: Any) -> Optional[int]:
    bd = parse_date_obj(v)
    if not bd:
        return None
    today = date.today()
    years = today.year - bd.year - ((today.month, today.day) < (bd.month, bd.day))
    return max(0, years)


def age_label(v: Any) -> str:
    bd = parse_date_obj(v)
    if not bd:
        return "—"
    today = date.today()
    age = calc_age(bd)
    if age is None:
        return "—"
    if age == 0:
        months = (today.year - bd.year) * 12 + (today.month - bd.month) - (1 if today.day < bd.day else 0)
        if months <= 0:
            return "< 1 mo old"
        return f"{months} mo{'s' if months != 1 else ''} old"
    return f"{age} yr{'s' if age != 1 else ''} old"


_NKA_VALUES = NKA_VALUES


def allergy_state(v: Any) -> str:
    """Return 'documented', 'nka', or 'unknown' so blank allergy fields never look like NKA."""
    s = str(v or "").strip()
    if not s:
        return "unknown"
    if re.sub(r"[\s.]+", " ", s.lower()).strip() in _NKA_VALUES:
        return "nka"
    return "documented"


templates.env.filters["t12"] = t12
templates.env.filters["hhmm"] = hhmm
templates.env.filters["longdate"] = longdate
templates.env.filters["calc_age"] = calc_age
templates.env.filters["age_label"] = age_label
templates.env.filters["allergy_state"] = allergy_state
templates.env.filters["vital_flags"] = lambda row: evaluate_vital_review_flags(
    (row or {}).get("bp") or (row or {}).get("triage_bp"),
    (row or {}).get("temperature") or (row or {}).get("triage_temperature"),
)


def clean_name(name: str) -> str:
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", (name or "").strip()))


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_audit(
    user: Optional[Dict[str, Any]],
    action: str,
    target_type: str,
    target_id: Optional[int] = None,
    details: Optional[str] = None,
) -> None:
    """Record a lightweight governance audit log entry. Never logs passwords, OTPs, or secrets."""
    try:
        uid = int(user["id"]) if (user and user.get("id") is not None) else None
        uname = str(user.get("username") or "")[:50] if user else None
        safe_details = (details or "").replace("\x00", "").strip()[:4000] or None
        insert(
            "INSERT INTO audit_logs (user_id, username, action, target_type, target_id, details, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (uid, uname, action[:60], target_type[:40], target_id, safe_details, now_str()),
        )
    except Exception as exc:
        print(f"[Audit Log Error]: {exc}")


def flash(request: Request, message: str, category: str = "msg") -> None:
    flashes = request.session.get("_flashes", [])
    flashes.append({"message": message, "category": category})
    request.session["_flashes"] = flashes


def pop_flashes(request: Request) -> List[Dict[str, str]]:
    return request.session.pop("_flashes", [])


def get_pending_patient_count() -> int:
    try:
        row = query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Pending'",
            one=True,
        )
        return int(row["n"]) if row else 0
    except Exception:
        return 0


def get_open_inquiry_count() -> int:
    try:
        row = query("SELECT COUNT(*) AS n FROM resident_inquiries WHERE status = 'Open'", one=True)
        return int(row["n"]) if row else 0
    except Exception:
        return 0


STAFF_ROLES = ("Admin", "Doctor", "Nurse", "BHW")


def normalize_role(role: Optional[str]) -> str:
    val = (role or "").strip().lower()
    if val == "admin":
        return "Admin"
    if val in ("doctor", "physician", "md"):
        return "Doctor"
    if val in ("nurse", "midwife", "clinical"):
        return "Nurse"
    return "BHW"


def is_admin_role(role: Optional[str]) -> bool:
    return normalize_role(role) == "Admin"


def is_clinical_role(role: Optional[str]) -> bool:
    return normalize_role(role) in ("Admin", "Doctor", "Nurse")


def render(
    request: Request,
    template_name: str,
    context: Optional[Dict[str, Any]] = None,
    active_page: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    d = date.today()
    sess_role = normalize_role(request.session.get("role")) if request.session.get("user_id") else ""
    ctx: Dict[str, Any] = {
        "request": request,
        "session": request.session,
        "csrf_token": get_csrf_token(request),
        "user_role": sess_role,
        "is_admin_user": is_admin_role(sess_role),
        "is_clinical_user": is_clinical_role(sess_role),
        "staff_roles": STAFF_ROLES,
        "today_text": f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}",
        "today_iso": d.isoformat(),
        "flashes": pop_flashes(request),
        "active_page": active_page,
        "pending_count": get_pending_patient_count(),
        "open_inquiry_count": get_open_inquiry_count() if request.session.get("user_id") else 0,
        "priority_groups": PRIORITY_GROUPS,
        "dispositions": DISPOSITIONS,
        "purok_options": PUROK_OPTIONS,
        "db_backend": get_backend(),
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)


# ---------- Passwords & Auth ----------
def _password_within_bcrypt_limit(plain: str) -> bool:
    return len(plain.encode("utf-8")) <= 72


def check_password(plain: str, stored: str) -> bool:
    if not plain or not _password_within_bcrypt_limit(plain):
        return False
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), stored.replace("$2y$", "$2b$").encode("utf-8"))
    except ValueError:
        return False


def make_password(plain: str) -> str:
    if not _password_within_bcrypt_limit(plain):
        raise ValueError("Password must be 72 bytes or fewer.")
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8").replace("$2b$", "$2y$")


def _count_active_admins() -> int:
    row = query(
        "SELECT COUNT(*) AS n FROM users WHERE LOWER(role) = 'admin' AND LOWER(status) = 'active'",
        one=True,
    )
    return int(row["n"]) if row else 0


def get_session_user(request: Request) -> Optional[Dict[str, Any]]:
    uid = request.session.get("user_id")
    if not uid:
        return None
    u = query(
        "SELECT id, username, full_name, status, role FROM users WHERE id = %s",
        (uid,),
        one=True,
    )
    if not u or (u["status"] or "").strip().lower() != "active":
        request.session.clear()
        return None
    request.session["full_name"] = u["full_name"]
    request.session["role"] = normalize_role(u["role"])
    u["role"] = normalize_role(u["role"])
    return u


def require_html_user(request: Request) -> Tuple[Optional[Dict[str, Any]], Optional[Response]]:
    if "user_id" not in request.session:
        return None, RedirectResponse("/login", status_code=303)
    u = get_session_user(request)
    if not u:
        return None, render(
            request,
            "login.html",
            {"error": "Your account has been deactivated by the Admin.", "mode": "login"},
        )
    return u, None


def require_html_admin(request: Request) -> Tuple[Optional[Dict[str, Any]], Optional[Response]]:
    u, resp = require_html_user(request)
    if resp is not None:
        return None, resp
    if not is_admin_role(u["role"]):
        flash(request, "Admin access only.", "error")
        return None, RedirectResponse("/dashboard", status_code=303)
    return u, None


def require_html_clinical(request: Request) -> Tuple[Optional[Dict[str, Any]], Optional[Response]]:
    u, resp = require_html_user(request)
    if resp is not None:
        return None, resp
    if not is_clinical_role(u["role"]):
        flash(request, "Clinical access only (Doctor, Nurse, or Admin role required).", "error")
        return None, RedirectResponse("/dashboard", status_code=303)
    return u, None


def require_api_user(
    request: Request,
    credentials: Optional[HTTPBasicCredentials] = Depends(basic_security),
) -> Dict[str, Any]:
    u = get_session_user(request)
    if u:
        return u
    if credentials:
        ip = _client_ip(request)
        limited, retry_after = _rate_limiter.is_limited("login_fail", ip, max_requests=10, window_seconds=300)
        if limited:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed authentication attempts. Please try again in {retry_after} seconds.",
                headers={"Retry-After": str(retry_after)},
            )
        cand = query(
            "SELECT id, username, password, full_name, status, role FROM users WHERE username = %s",
            (credentials.username.strip(),),
            one=True,
        )
        if cand and check_password(credentials.password, cand["password"]):
            if (cand["status"] or "").strip().lower() == "active":
                return cand
        _rate_limiter.record("login_fail", ip, window_seconds=300)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Sign in via the web app or provide HTTP Basic credentials.",
        headers={"WWW-Authenticate": "Basic"},
    )


def require_api_admin(
    current_user: Dict[str, Any] = Depends(require_api_user),
) -> Dict[str, Any]:
    if not is_admin_role(current_user.get("role")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role is required for this action.",
        )
    return current_user


def require_api_clinical(
    current_user: Dict[str, Any] = Depends(require_api_user),
) -> Dict[str, Any]:
    if not is_clinical_role(current_user.get("role")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Clinical role (Doctor, Nurse, or Admin) is required for this action.",
        )
    return current_user


# ---------- Email & SMS Helpers ----------
def _gmail_credentials() -> Tuple[str, str]:
    sender = os.getenv("BAYOG_GMAIL_SENDER", GMAIL_SENDER).strip()
    raw_pw = os.getenv("BAYOG_GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD).strip()
    # Google displays App Passwords grouped with spaces/dashes; strip them for SMTP login
    app_pw = re.sub(r"[\s\-]+", "", raw_pw)
    if sender.lower() == "your-health-center@gmail.com" or app_pw.lower() == "xxxxxxxxxxxxxxxx":
        return "", ""
    return sender, app_pw


def send_otp_email(to_email: str, otp_code: str) -> None:
    sender, app_pw = _gmail_credentials()
    if not sender or not app_pw:
        raise RuntimeError(
            "Email sending is not configured yet. Please contact the system administrator."
        )
    if not is_valid_email(to_email):
        raise ValueError("Invalid recipient email address.")
    msg = EmailMessage()
    msg["Subject"] = "Bayog Health Center - Password Reset OTP"
    msg["From"] = formataddr(("Barangay Bayog Health Center", sender))
    msg["To"] = to_email.strip()
    msg.set_content(
        "Hello,\n\n"
        "Your 6-digit OTP code for resetting your Barangay Bayog Health Center password is:\n\n"
        f"{otp_code}\n\n"
        "This code will expire in 5 minutes.\n"
        "If you did not request this, please ignore this email.\n\n"
        "— Barangay Bayog Health Center"
    )
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
        smtp.login(sender, app_pw)
        smtp.send_message(msg)


def send_otp_sms(mobile_number: str, otp_code: str) -> None:
    api_key = os.getenv("SEMAPHORE_API_KEY", SEMAPHORE_API_KEY).strip()
    if not api_key:
        raise RuntimeError("SEMAPHORE_API_KEY is not configured.")
    url = "https://api.semaphore.co/api/v4/messages"
    payload = {
        "apikey": api_key,
        "number": mobile_number,
        "message": f"Bayog Health Center OTP: {otp_code}. Valid for 5 minutes.",
    }
    res = requests.post(url, data=payload, timeout=15)
    res.raise_for_status()


def _send_single_email(to_email: str, subject: str, body: str, label: str = "Email") -> None:
    """Send a single plain-text email via Gmail SMTP safely in a background task."""
    sender, app_pw = _gmail_credentials()
    if not sender or not app_pw or not is_valid_email(sender) or not is_valid_email(to_email):
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Barangay Bayog Health Center", sender))
    msg["To"] = to_email.strip()
    msg.set_content(body)
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(sender, app_pw)
            smtp.send_message(msg)
    except Exception as exc:
        print(f"[{label} Error]: {exc}")


def _can_queue_email(to_email: Optional[str]) -> Tuple[bool, str]:
    clean_email = (to_email or "").strip()
    if not clean_email:
        return False, "no email address on file"
    if not is_valid_email(clean_email):
        return False, "invalid email address on file"
    sender, app_pw = _gmail_credentials()
    if not sender or not app_pw or not is_valid_email(sender):
        return False, "email sending is not configured yet"
    return True, clean_email


def _send_registration_received_email_background(
    full_name: str, to_email: str, preferred_schedule: Optional[Dict[str, Any]] = None
) -> None:
    pref_line = ""
    if preferred_schedule:
        pref_line = (
            f"Requested Health Service: {preferred_schedule['service']} "
            f"({longdate(preferred_schedule['sched_date'])} at {t12(preferred_schedule['sched_time'])})\n"
        )
    body = (
        f"Dear {full_name},\n\n"
        "Thank you for registering online with Barangay Bayog Health Center.\n\n"
        "Status: Pending Staff Verification\n"
        f"{pref_line}\n"
        "What happens next:\n"
        "1. Our Barangay Health Workers (BHW) / clinic staff will verify your registration.\n"
        "2. You will receive an email update once your registration is Approved or if we need additional info.\n"
        "3. You can also check your status anytime on our Resident Status Lookup page.\n\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        "Barangay Bayog Health Center - Registration Received (Pending Verification)",
        body,
        label="Registration Received Email",
    )


def _send_approval_email_background(
    full_name: str, to_email: str, queued_info: Optional[Dict[str, Any]] = None
) -> None:
    queue_block = ""
    if queued_info:
        queue_block = (
            "\nYou have also been automatically added to your requested health service queue:\n"
            f"- Service: {queued_info['service']}\n"
            f"- Queue No.: #{int(queued_info['queue_no']):02d}\n"
            f"- Date & Time: {longdate(queued_info['sched_date'])} at {t12(queued_info['sched_time'])}\n"
            f"- Venue: {queued_info['place']}\n"
        )
    body = (
        f"Dear {full_name},\n\n"
        "Good news! Your online resident registration with Barangay Bayog Health Center "
        "has been APPROVED and VERIFIED.\n"
        f"{queue_block}\n"
        "You are now eligible for Barangay Bayog Health Center check-up queues and official "
        "health service announcements.\n\n"
        "Please bring any previous health or vaccination cards when visiting the clinic.\n\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        "Barangay Bayog Health Center - Registration Approved (Verified)",
        body,
        label="Approval Email",
    )


def _queue_approval_email(
    background_tasks: BackgroundTasks,
    full_name: str,
    email: Optional[str],
    queued_info: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    ok, info = _can_queue_email(email)
    if not ok:
        return False, info
    background_tasks.add_task(_send_approval_email_background, full_name, info, queued_info)
    return True, f"approval email queued to {info}"


def _send_rejection_email_background(
    full_name: str, to_email: str, rejection_reason: Optional[str]
) -> None:
    reason_text = (rejection_reason or "").strip() or (
        "Not specified. Please contact Barangay Bayog Health Center for more details."
    )
    body = (
        f"Dear {full_name},\n\n"
        "Thank you for registering online with Barangay Bayog Health Center.\n\n"
        "After staff review, your registration could not be approved at this time.\n\n"
        f"Reason: {reason_text}\n\n"
        "What to do next:\n"
        "- Please visit Barangay Bayog Health Center or contact our Barangay Health Workers (BHW) "
        "with a valid ID or proof of residency in Brgy. Bayog so we can update and verify your record.\n\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        "Barangay Bayog Health Center - Resident Registration Update",
        body,
        label="Rejection Email",
    )


def _queue_rejection_email(
    background_tasks: BackgroundTasks,
    full_name: str,
    email: Optional[str],
    rejection_reason: Optional[str],
) -> Tuple[bool, str]:
    ok, info = _can_queue_email(email)
    if not ok:
        return False, info
    background_tasks.add_task(_send_rejection_email_background, full_name, info, rejection_reason)
    return True, f"rejection email queued to {info}"


def _send_followup_reminder_email_background(
    full_name: str,
    to_email: str,
    follow_up_date: str,
    reason: str,
    attending_provider: Optional[str],
) -> None:
    provider_text = attending_provider or "Barangay Bayog Health Center Staff"
    body = (
        f"Dear {full_name},\n\n"
        "This is a friendly clinical follow-up reminder from Barangay Bayog Health Center.\n\n"
        f"Scheduled Follow-Up Date: {longdate(follow_up_date)}\n"
        f"Previous Visit / Service: {reason}\n"
        f"Attending Provider: {provider_text}\n\n"
        "Please visit Barangay Bayog Health Center on or near your follow-up date and bring "
        "your previous check-up slip or health card.\n\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        f"Follow-Up Reminder: {longdate(follow_up_date)} — Barangay Bayog Health Center",
        body,
        label="Follow-Up Reminder Email",
    )


def _send_checkup_summary_email_background(
    full_name: str,
    to_email: str,
    service: str,
    visit_date: str,
    attending_provider: str,
    disposition: str,
    follow_up_date: Optional[str],
    diagnosis: Optional[str] = None,
    treatment: Optional[str] = None,
    include_clinical_details: bool = False,
) -> None:
    clinical_section = ""
    if include_clinical_details:
        if diagnosis:
            clinical_section += f"Findings / Diagnosis: {diagnosis}\n"
        if treatment:
            clinical_section += f"Treatment / Instructions: {treatment}\n"
    else:
        clinical_section = (
            "Note: For your medical privacy under RA 10173 (Data Privacy Act), detailed clinical "
            "findings are kept on your printed completion slip and clinic chart.\n"
        )
    fup_line = (
        f"Recommended Follow-Up Date: {longdate(follow_up_date)}\n"
        if follow_up_date
        else "Recommended Follow-Up Date: None scheduled\n"
    )
    body = (
        f"Dear {full_name},\n\n"
        "Thank you for visiting Barangay Bayog Health Center. Here is your digital check-up summary:\n\n"
        f"Health Service: {service}\n"
        f"Visit Date: {longdate(visit_date)}\n"
        f"Attending Provider: {attending_provider}\n"
        f"Disposition: {disposition}\n"
        f"{fup_line}\n"
        f"{clinical_section}\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        f"Check-Up Summary: {service} ({longdate(visit_date)})",
        body,
        label="Check-Up Summary Email",
    )


def _send_noshow_email_background(
    full_name: str,
    to_email: str,
    service: str,
    sched_date: Any,
    sched_time: Any,
    place: str,
) -> None:
    body = (
        f"Dear {full_name},\n\n"
        "Our clinic records show that you were unable to attend your scheduled health service today "
        "(marked as No-Show):\n\n"
        f"Service: {service}\n"
        f"Date & Time: {longdate(sched_date)} at {t12(sched_time)}\n"
        f"Venue: {place}\n\n"
        "If you still need a check-up, please visit Barangay Bayog Health Center as a walk-in patient "
        "or check our upcoming community health service schedules.\n\n"
        "Respectfully,\n"
        "Barangay Bayog Health Center\n"
        "Municipality of Bayog"
    )
    _send_single_email(
        to_email,
        f"Missed Check-Up Notice: {service} ({longdate(sched_date)})",
        body,
        label="No-Show Email",
    )


def _collect_affected_schedule_recipients(schedule_id: int) -> List[Dict[str, str]]:
    """Collect unique verified residents with valid emails from queue or notices for a schedule."""
    seen: set = set()
    recipients: List[Dict[str, str]] = []

    q_rows = query(
        """
        SELECT p.full_name, p.email
        FROM schedule_attendance sa
        JOIN patients p ON p.id = sa.patient_id
        WHERE sa.schedule_id = %s AND p.verification_status = 'Verified'
          AND p.email IS NOT NULL AND p.email != ''
        """,
        (schedule_id,),
    )
    n_rows = query(
        """
        SELECT p.full_name, p.email
        FROM notices n
        JOIN patients p ON (p.id = n.patient_id OR (n.patient_id IS NULL AND p.household_id = n.household_id))
        WHERE n.schedule_id = %s AND p.verification_status = 'Verified'
          AND p.email IS NOT NULL AND p.email != ''
        """,
        (schedule_id,),
    )
    for r in list(q_rows) + list(n_rows):
        em = (r.get("email") or "").strip()
        key = em.lower()
        if em and key not in seen and is_valid_email(em):
            seen.add(key)
            recipients.append({"full_name": r["full_name"], "email": em})
    return recipients


def _send_schedule_change_emails_background(
    change_type: str,
    old_schedule: Dict[str, Any],
    new_schedule: Optional[Dict[str, Any]],
    recipients: List[Dict[str, str]],
) -> None:
    """Send urgent cancellation or reschedule alerts to all affected residents using one SMTP session."""
    if not recipients:
        return
    sender, app_pw = _gmail_credentials()
    if not sender or not app_pw or not is_valid_email(sender):
        return
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(sender, app_pw)
            for rec in recipients:
                msg = EmailMessage()
                msg["From"] = formataddr(("Barangay Bayog Health Center", sender))
                msg["To"] = rec["email"]
                if change_type == "cancelled":
                    msg["Subject"] = (
                        f"URGENT: Health Service Cancelled — {old_schedule['service']} "
                        f"({longdate(old_schedule['sched_date'])})"
                    )
                    msg.set_content(
                        f"Dear {rec['full_name']},\n\n"
                        "Please be informed that the following Barangay Bayog Health Center service "
                        "has been CANCELLED:\n\n"
                        f"Service: {old_schedule['service']}\n"
                        f"Doctor / Provider: {old_schedule['doctor']}\n"
                        f"Original Date & Time: {longdate(old_schedule['sched_date'])} at {t12(old_schedule['sched_time'])}\n"
                        f"Venue: {old_schedule['place']}\n\n"
                        "Please do NOT travel to the venue for this cancelled session. We will send a new "
                        "notice once a replacement schedule is posted.\n\n"
                        "Respectfully,\n"
                        "Barangay Bayog Health Center\n"
                        "Municipality of Bayog"
                    )
                else:
                    ns = new_schedule or old_schedule
                    msg["Subject"] = f"Schedule Updated: {ns['service']} ({longdate(ns['sched_date'])})"
                    msg.set_content(
                        f"Dear {rec['full_name']},\n\n"
                        "Please take note of an update to an upcoming Barangay Bayog Health Center schedule:\n\n"
                        "PREVIOUS SCHEDULE:\n"
                        f"- Service: {old_schedule['service']}\n"
                        f"- Doctor / Provider: {old_schedule['doctor']}\n"
                        f"- Date & Time: {longdate(old_schedule['sched_date'])} at {t12(old_schedule['sched_time'])}\n"
                        f"- Venue: {old_schedule['place']}\n\n"
                        "NEW UPDATED SCHEDULE:\n"
                        f"- Service: {ns['service']}\n"
                        f"- Doctor / Provider: {ns['doctor']}\n"
                        f"- Date & Time: {longdate(ns['sched_date'])} at {t12(ns['sched_time'])}\n"
                        f"- Venue: {ns['place']}\n\n"
                        "Please follow the NEW date, time, and venue above.\n\n"
                        "Respectfully,\n"
                        "Barangay Bayog Health Center\n"
                        "Municipality of Bayog"
                    )
                try:
                    smtp.send_message(msg)
                except Exception as exc:
                    print(f"[Schedule {change_type} Email Error for {rec['email']}]: {exc}")
    except Exception as exc:
        print(f"[Schedule {change_type} SMTP Error]: {exc}")


def _auto_queue_preferred_schedule(patient_id: int, preferred_schedule_id: Optional[int]) -> Optional[Dict[str, Any]]:
    """When a pending resident with a preferred upcoming Active schedule is approved, auto-add them atomically."""
    if not preferred_schedule_id or not _is_valid_id(int(preferred_schedule_id)):
        return None
    sched = query(
        "SELECT * FROM schedules WHERE id = %s AND status = 'Active' AND sched_date >= %s",
        (preferred_schedule_id, date.today().isoformat()),
        one=True,
    )
    if not sched:
        return None
    enq = atomic_enqueue_patients(int(sched["id"]), [int(patient_id)])
    if not enq["found"] or not enq["active"]:
        return None
    if enq["added"]:
        qno = enq["added"][0][1]
    elif enq["already_queued"]:
        existing = query(
            "SELECT queue_no FROM schedule_attendance WHERE schedule_id = %s AND patient_id = %s",
            (sched["id"], patient_id),
            one=True,
        )
        qno = (existing["queue_no"] if existing else None) or 1
    else:
        return None
    return {
        "schedule_id": sched["id"],
        "service": sched["service"],
        "sched_date": str(sched["sched_date"]),
        "sched_time": sched["sched_time"],
        "place": sched["place"],
        "queue_no": qno,
    }


def _send_notice_emails_background(schedule_id: int, notice_ids: List[int]) -> None:
    """Background worker that sends schedule notices via Gmail SMTP and logs delivery status."""
    if not notice_ids:
        return
    schedule = query("SELECT * FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule or schedule.get("status") != "Active":
        return

    sender, app_pw = _gmail_credentials()
    smtp_conn: Optional[smtplib.SMTP_SSL] = None
    smtp_init_error: Optional[str] = None

    if not sender or not app_pw:
        smtp_init_error = "Email sending is not configured yet. Please contact the system administrator."
    elif not is_valid_email(sender):
        smtp_init_error = "System sender email is invalid. Please contact the system administrator."

    sched_date_str = longdate(schedule["sched_date"])
    sched_time_str = t12(schedule["sched_time"])

    try:
        for nid in notice_ids:
            row = query(
                """
                SELECT n.id, n.schedule_id, n.household_id, n.patient_id,
                       p.full_name AS patient_name, p.email AS patient_email,
                       p.address AS patient_address, p.verification_status,
                       h.household_no, h.head_name, h.address AS household_address
                FROM notices n
                LEFT JOIN patients p ON p.id = n.patient_id
                LEFT JOIN households h ON h.id = n.household_id
                WHERE n.id = %s AND n.schedule_id = %s
                """,
                (nid, schedule_id),
                one=True,
            )
            if not row:
                continue

            if row.get("patient_id") is not None and row.get("verification_status") != "Verified":
                run(
                    "UPDATE notices SET email_sent = 0, email_status = 'Failed', "
                    "email_error = %s WHERE id = %s",
                    ("Resident is not Verified (email blocked).", nid),
                )
                continue

            recipient_name = row.get("patient_name") or row.get("head_name") or "Resident"
            recipient_email = (row.get("patient_email") or "").strip()

            # Fallback: if household notice without patient_id, look up a verified patient in that household with email
            if not recipient_email and row.get("household_id"):
                hp = query(
                    "SELECT email, full_name FROM patients "
                    "WHERE household_id = %s AND verification_status = 'Verified' "
                    "AND email IS NOT NULL AND email != '' LIMIT 1",
                    (row["household_id"],),
                    one=True,
                )
                if hp:
                    recipient_email = (hp.get("email") or "").strip()

            if not recipient_email:
                run(
                    "UPDATE notices SET email_sent = 0, email_status = 'Failed', "
                    "email_error = %s WHERE id = %s",
                    ("No email address on file (use printed notice).", nid),
                )
                continue

            if not is_valid_email(recipient_email):
                run(
                    "UPDATE notices SET email_sent = 0, email_status = 'Failed', "
                    "email_error = %s WHERE id = %s",
                    (f"Invalid email address format: {recipient_email}"[:250], nid),
                )
                continue

            if smtp_init_error:
                run(
                    "UPDATE notices SET email_sent = 0, email_status = 'Failed', "
                    "email_error = %s WHERE id = %s",
                    (smtp_init_error[:250], nid),
                )
                continue

            try:
                if smtp_conn is None:
                    smtp_conn = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15)
                    smtp_conn.login(sender, app_pw)

                msg = EmailMessage()
                msg["Subject"] = f"Health Service Notice: {schedule['service']} ({sched_date_str})"
                msg["From"] = formataddr(("Barangay Bayog Health Center", sender))
                msg["To"] = recipient_email
                msg.set_content(
                    f"Dear {recipient_name},\n\n"
                    f"This is an official health service notice from Barangay Bayog Health Center.\n\n"
                    f"Service: {schedule['service']}\n"
                    f"Doctor / Health Worker: {schedule['doctor']}\n"
                    f"Date: {sched_date_str}\n"
                    f"Time: {sched_time_str}\n"
                    f"Venue: {schedule['place']}\n\n"
                    f"Please arrive early and bring any previous health records or vaccination cards.\n\n"
                    f"Respectfully,\n"
                    f"Barangay Bayog Health Center\n"
                    f"Municipality of Bayog"
                )
                smtp_conn.send_message(msg)
                run(
                    "UPDATE notices SET email_sent = 1, emailed_at = %s, "
                    "email_status = 'Sent', email_error = NULL WHERE id = %s",
                    (now_str(), nid),
                )
            except Exception as exc:
                err_text = str(exc)[:250] or "SMTP delivery error"
                run(
                    "UPDATE notices SET email_sent = 0, email_status = 'Failed', "
                    "email_error = %s WHERE id = %s",
                    (err_text, nid),
                )
                # Reset connection on auth/socket errors so subsequent attempts know or cleanly reconnect
                if isinstance(exc, smtplib.SMTPAuthenticationError):
                    smtp_init_error = "Email server authentication failed. Please contact the system administrator."
                try:
                    if smtp_conn is not None:
                        smtp_conn.quit()
                except Exception:
                    pass
                smtp_conn = None
    finally:
        if smtp_conn is not None:
            try:
                smtp_conn.quit()
            except Exception:
                pass


# ---------- Home / Login / Register / Forgot Password / Logout ----------
@app.get("/", include_in_schema=False)
def home(request: Request):
    return RedirectResponse("/dashboard" if request.session.get("user_id") else "/login", status_code=303)


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_get(request: Request):
    return render(request, "login.html", {"error": "", "mode": "login"})


@app.post("/login", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def login_post(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.is_limited("login_fail", ip, max_requests=10, window_seconds=300)
    if limited:
        return render(
            request,
            "login.html",
            {
                "error": f"Too many failed login attempts. Please wait {retry_after} seconds before trying again.",
                "mode": "login",
            },
            status_code=429,
        )

    uname = username.replace("\x00", "").strip()[:50]
    user = query(
        "SELECT id, password, full_name, status, role FROM users WHERE username = %s",
        (uname,),
        one=True,
    )
    if user and check_password(password, user["password"]):
        if (user["status"] or "").strip().lower() != "active":
            _rate_limiter.record("login_fail", ip, window_seconds=300)
            error = "This account has been deactivated because the staff member is no longer active."
            return render(request, "login.html", {"error": error, "mode": "login"}, status_code=403)
        request.session.clear()
        request.session["user_id"] = user["id"]
        request.session["full_name"] = user["full_name"]
        request.session["role"] = normalize_role(user["role"])
        request.session["csrf_token"] = secrets.token_urlsafe(32)
        return RedirectResponse("/dashboard", status_code=303)

    _rate_limiter.record("login_fail", ip, window_seconds=300)
    return render(
        request,
        "login.html",
        {"error": "Wrong username or password.", "mode": "login"},
        status_code=401,
    )


@app.get("/register", response_class=HTMLResponse, include_in_schema=False)
def register_get(request: Request):
    return render(request, "login.html", {"error": "", "mode": "register", "form_data": {}})


@app.post("/register", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def register_post(
    request: Request,
    full_name: str = Form(""),
    username: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    staff_code: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "staff_register", ip, max_requests=10, window_seconds=600
    )
    if limited:
        return render(
            request,
            "login.html",
            {
                "error": f"Too many signup attempts. Please try again in {retry_after} seconds.",
                "mode": "register",
                "form_data": {},
            },
            status_code=429,
        )

    full_name = clean_name(full_name.replace("\x00", ""))
    username = username.replace("\x00", "").strip()
    email = email.replace("\x00", "").strip()
    phone_raw = phone.replace("\x00", "").strip()
    phone_norm = normalize_ph_mobile(phone_raw)
    staff_code = staff_code.replace("\x00", "").strip().upper()[:30]
    form_data = {
        "full_name": full_name,
        "username": username,
        "email": email,
        "phone": phone_norm or phone_raw,
    }
    code_row = (
        query("SELECT id, role, is_used FROM staff_codes WHERE code = %s", (staff_code,), one=True)
        if staff_code
        else None
    )

    error = ""
    if not full_name or not username or not email or not phone_raw or not staff_code or not password:
        error = "Please fill in all fields (including the Staff Code)."
    elif not is_valid_person_name(full_name):
        error = "Full name must contain at least 2 letters and only valid name characters."
    elif not USERNAME_REGEX.match(username):
        error = "Username must be 3–50 characters using only letters, numbers, underscores, dots, or hyphens."
        form_data["username"] = ""
    elif not is_valid_email(email):
        error = "Please enter a valid email address."
        form_data["email"] = ""
    elif not phone_norm:
        error = "Mobile number must be a valid 11-digit Philippine mobile number (e.g. 09123456789)."
        form_data["phone"] = ""
    elif not code_row or code_row["is_used"] == 1:
        error = "Invalid or already used Staff Code. Please ask the Admin for a new code."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif not _password_within_bcrypt_limit(password):
        error = "Password must be 72 characters/bytes or fewer."
    elif password != confirm:
        error = "Passwords do not match."
    elif query("SELECT id FROM users WHERE LOWER(username) = LOWER(%s)", (username,), one=True):
        error = "That username is already taken."
        form_data["username"] = ""
    elif query("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,), one=True):
        error = "That email address is already registered to another account."
        form_data["email"] = ""
    elif query("SELECT id FROM users WHERE phone = %s", (phone_norm,), one=True):
        error = "That mobile number is already registered to another account."
        form_data["phone"] = ""
    else:
        claimed = run(
            "UPDATE staff_codes SET is_used = 1, used_by = %s WHERE id = %s AND is_used = 0",
            (username[:50], code_row["id"]),
        )
        if claimed == 0:
            error = "Invalid or already used Staff Code. Please ask the Admin for a new code."
        else:
            assigned_role = normalize_role(code_row.get("role"))
            try:
                run(
                    "INSERT INTO users (username, password, full_name, email, phone, status, role) "
                    "VALUES (%s, %s, %s, %s, %s, 'Active', %s)",
                    (
                        username[:50],
                        make_password(password),
                        full_name[:100],
                        email[:100],
                        phone_norm[:20],
                        assigned_role,
                    ),
                )
                return render(
                    request,
                    "login.html",
                    {"success": f"Account created with role '{assigned_role}'! You can now sign in.", "mode": "login"},
                )
            except Exception:
                # Roll back code claim if user insert fails
                run(
                    "UPDATE staff_codes SET is_used = 0, used_by = NULL WHERE id = %s AND used_by = %s",
                    (code_row["id"], username[:50]),
                )
                error = "Could not create account (username, email, or mobile may already be in use)."

    return render(
        request,
        "login.html",
        {"error": error, "mode": "register", "form_data": form_data},
        status_code=400,
    )


@app.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
def forgot_password_get(request: Request):
    return render(request, "login.html", {"error": "", "mode": "forgot"})


@app.post("/forgot-password", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def forgot_password_post(
    request: Request,
    step: str = Form("request"),
    contact: str = Form(""),
    otp: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
):
    legacy_otp_keys = (
        "reset_user_id",
        "reset_otp",
        "reset_contact",
        "reset_otp_expires",
        "reset_otp_attempts",
    )
    for k in legacy_otp_keys:
        request.session.pop(k, None)

    if step == "request":
        ip = _client_ip(request)
        limited, retry_after = _rate_limiter.check_and_record(
            "forgot_password", ip, max_requests=5, window_seconds=600
        )
        if limited:
            return render(
                request,
                "login.html",
                {
                    "error": f"Too many password reset requests. Please try again in {retry_after} seconds.",
                    "mode": "forgot",
                },
                status_code=429,
            )

        contact_clean = contact.replace("\x00", "").strip()[:100]
        if not contact_clean:
            return render(
                request,
                "login.html",
                {"error": "Please enter your registered email or mobile number.", "mode": "forgot"},
                status_code=400,
            )
        norm_phone_lookup = normalize_ph_mobile(contact_clean) or contact_clean
        user = query(
            "SELECT id, username, email, phone, status FROM users "
            "WHERE LOWER(email) = LOWER(%s) OR phone = %s LIMIT 1",
            (contact_clean, norm_phone_lookup),
            one=True,
        )
        if not user or (user.get("status") or "").strip().lower() != "active":
            return render(
                request,
                "login.html",
                {"error": "No active account found with that email or mobile number.", "mode": "forgot"},
                status_code=400,
            )

        otp_code = f"{secrets.randbelow(1000000):06d}"
        use_sms = (
            bool(normalize_ph_mobile(contact_clean))
            and bool(os.getenv("SEMAPHORE_API_KEY", SEMAPHORE_API_KEY))
            and bool(user.get("phone"))
        )
        if use_sms:
            target = user["phone"].strip()
            try:
                send_otp_sms(target, otp_code)
            except Exception as exc:
                print(f"[OTP SMS Error]: {exc}")
                return render(
                    request,
                    "login.html",
                    {"error": "Failed to send OTP SMS. Please check SMS settings.", "mode": "forgot"},
                )
            sent_msg = f"A 6-digit OTP has been sent via SMS to {target}. Valid for 5 minutes."
        else:
            if not user.get("email"):
                return render(
                    request,
                    "login.html",
                    {"error": "This account does not have a registered email address for OTP.", "mode": "forgot"},
                )
            target = user["email"].strip()
            try:
                send_otp_email(target, otp_code)
            except Exception as exc:
                print(f"[OTP Email Error]: {exc}")
                return render(
                    request,
                    "login.html",
                    {
                        "error": "Email sending is not configured yet or failed. Please contact the system administrator.",
                        "mode": "forgot",
                    },
                )
            sent_msg = f"A 6-digit OTP has been sent to {target}. Valid for 5 minutes."

        # Invalidate any previous OTP token held by this session
        old_token = request.session.pop("reset_token", None)
        if old_token:
            _delete_otp_record(old_token)

        # Persist hashed OTP in DB; cookie stores ONLY the opaque random reset_token
        reset_token = _create_otp_record(user["id"], otp_code, target)
        request.session["reset_token"] = reset_token
        return render(
            request,
            "login.html",
            {"mode": "verify_otp", "contact": target, "success": sent_msg},
        )

    elif step == "verify":
        reset_token = request.session.get("reset_token")
        if not reset_token:
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "Session expired. Please request a new OTP."},
                status_code=400,
            )

        _prune_expired_otps()
        rec = _get_otp_record(reset_token)
        if not rec:
            request.session.pop("reset_token", None)
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "OTP has expired or is invalid. Please request a new one."},
                status_code=400,
            )

        if time_mod.time() > float(rec["expires_at"]):
            run("DELETE FROM password_reset_otps WHERE id = %s", (rec["id"],))
            request.session.pop("reset_token", None)
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "OTP has expired. Please request a new one."},
                status_code=400,
            )

        if int(rec["attempts"]) >= _OTP_MAX_ATTEMPTS:
            run("DELETE FROM password_reset_otps WHERE id = %s", (rec["id"],))
            request.session.pop("reset_token", None)
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "Too many failed OTP attempts. Please request a new OTP."},
                status_code=429,
            )

        candidate_hash = _hash_otp(reset_token, otp.strip())
        if not secrets.compare_digest(candidate_hash, str(rec["otp_hash"])):
            new_attempts = int(rec["attempts"]) + 1
            remaining = _OTP_MAX_ATTEMPTS - new_attempts
            contact_display = rec.get("contact", "")
            if remaining <= 0:
                run("DELETE FROM password_reset_otps WHERE id = %s", (rec["id"],))
                request.session.pop("reset_token", None)
                return render(
                    request,
                    "login.html",
                    {"mode": "forgot", "error": "Too many failed OTP attempts. Please request a new OTP."},
                    status_code=429,
                )
            run("UPDATE password_reset_otps SET attempts = %s WHERE id = %s", (new_attempts, rec["id"]))
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": contact_display,
                    "error": f"Invalid OTP code. {remaining} attempt(s) remaining.",
                },
                status_code=400,
            )

        contact_display = rec.get("contact", "")
        uid = rec["user_id"]

        if len(new_password) < 8:
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": contact_display,
                    "error": "New password must be at least 8 characters.",
                },
                status_code=400,
            )
        if not _password_within_bcrypt_limit(new_password):
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": contact_display,
                    "error": "New password must be 72 characters/bytes or fewer.",
                },
                status_code=400,
            )
        if new_password != confirm_password:
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": contact_display,
                    "error": "Passwords do not match.",
                },
                status_code=400,
            )

        run("DELETE FROM password_reset_otps WHERE id = %s", (rec["id"],))
        request.session.pop("reset_token", None)

        u = query("SELECT username, status FROM users WHERE id = %s", (uid,), one=True)
        if not u or (u.get("status") or "").strip().lower() != "active":
            return render(
                request,
                "login.html",
                {"mode": "login", "error": "This account is no longer active."},
                status_code=403,
            )
        run("UPDATE users SET password = %s WHERE id = %s", (make_password(new_password), uid))
        uname = u["username"] if u else "your account"
        return render(
            request,
            "login.html",
            {
                "success": f"Password reset successful for username: {uname}! You can now sign in.",
                "mode": "login",
            },
        )

    return render(request, "login.html", {"error": "", "mode": "forgot"})


@app.post("/logout", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def logout(request: Request):
    request.session.clear()
    resp = RedirectResponse("/login", status_code=303)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp


# ---------- Public Resident Self-Registration ----------
def _upcoming_active_schedules() -> List[Dict[str, Any]]:
    today = date.today().isoformat()
    return query(
        "SELECT id, service, doctor, sched_date, sched_time, place FROM schedules "
        "WHERE status = 'Active' AND sched_date >= %s ORDER BY sched_date, sched_time",
        (today,),
    )


@app.get("/resident-register", response_class=HTMLResponse, include_in_schema=False)
def resident_register_get(request: Request):
    return render(
        request,
        "resident_register.html",
        {
            "upcoming_schedules": _upcoming_active_schedules(),
            "error": "",
            "success": "",
            "form_data": {},
        },
    )


@app.post("/resident-register", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def resident_register_post(
    request: Request,
    background_tasks: BackgroundTasks,
    full_name: str = Form(""),
    birthdate: str = Form(""),
    sex: str = Form(""),
    purok: str = Form(""),
    priority_group: str = Form("General"),
    allergies: str = Form(""),
    contact: str = Form(""),
    email: str = Form(""),
    preferred_schedule_id: str = Form(""),
    consent: Optional[str] = Form(None),
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "public_register", ip, max_requests=5, window_seconds=600
    )
    if limited:
        return render(
            request,
            "resident_register.html",
            {
                "upcoming_schedules": _upcoming_active_schedules(),
                "error": f"Too many registration submissions from your network. Please wait {retry_after} seconds before trying again.",
                "success": "",
                "form_data": {},
            },
            status_code=429,
        )

    cleaned_name = clean_name(full_name.replace("\x00", ""))
    bd_raw = birthdate.strip()
    sex_clean = sex.strip()
    purok_clean = normalize_purok_address(purok)
    pg_clean = priority_group.strip() or "General"
    allergies_clean, allergy_err = validate_allergies(allergies)
    contact_raw = contact.replace("\x00", "").strip()
    contact_norm = normalize_ph_mobile(contact_raw) if contact_raw else None
    email_clean = email.replace("\x00", "").strip()[:100] or None
    pref_sid_raw = preferred_schedule_id.strip()
    pref_sid: Optional[int] = safe_int(pref_sid_raw, 0) if pref_sid_raw else None
    if pref_sid == 0 or (pref_sid is not None and not _is_valid_id(pref_sid)):
        pref_sid = None

    pref_sched_row = None
    if pref_sid_raw:
        if pref_sid is not None:
            pref_sched_row = query(
                "SELECT id, service, sched_date, sched_time, place FROM schedules "
                "WHERE id = %s AND status = 'Active' AND sched_date >= %s",
                (pref_sid, date.today().isoformat()),
                one=True,
            )

    form_data = {
        "full_name": cleaned_name,
        "birthdate": bd_raw,
        "sex": sex_clean,
        "purok": purok_clean,
        "priority_group": pg_clean,
        "allergies": allergies.strip(),
        "contact": contact_norm or contact_raw,
        "email": email.strip(),
        "preferred_schedule_id": pref_sid_raw,
        "consent": bool(consent),
    }

    error = ""
    bd_obj = parse_date_obj(bd_raw)
    pg_err = validate_clinical_priority(bd_obj, sex_clean, pg_clean) if (bd_obj and sex_clean in ("Male", "Female") and pg_clean in PRIORITY_GROUPS) else None

    if not cleaned_name or len(cleaned_name) < 2:
        error = "Full Name is required (at least 2 characters)."
    elif len(cleaned_name) > 100:
        error = "Full Name must be 100 characters or fewer."
    elif not is_valid_person_name(cleaned_name):
        error = "Full Name must contain at least 2 letters and only valid name characters (letters, spaces, . , - ')."
    elif not bd_obj:
        error = "Please enter a valid Birthdate."
    elif bd_obj > date.today():
        error = "Birthdate cannot be in the future."
    elif bd_obj < date(1900, 1, 1):
        error = "Please enter a realistic Birthdate (1900 or later)."
    elif sex_clean not in ("Male", "Female"):
        error = "Please select Sex (Male or Female)."
    elif purok_clean not in PUROK_OPTIONS:
        error = "Please select your Purok (Purok 1 to Purok 10, Brgy. Bayog)."
    elif pg_clean not in PRIORITY_GROUPS:
        error = "Please select a valid Priority Group."
    elif pg_err:
        error = pg_err
    elif allergy_err:
        error = allergy_err
    elif not contact_raw and not email_clean:
        error = "Please provide at least a Contact Number or an Email Address."
    elif contact_raw and not contact_norm:
        error = "Contact Number must be a valid 11-digit Philippine mobile number (e.g. 09123456789)."
    elif email_clean and not is_valid_email(email_clean):
        error = "Please enter a valid Email Address (e.g. resident@gmail.com)."
    elif pref_sid_raw and not pref_sched_row:
        error = "Selected preferred health service is no longer active or valid."
    elif not consent:
        error = "You must agree to the Data Privacy Act (RA 10173) consent checkbox to register."
    else:
        dup = query(
            "SELECT id FROM patients "
            "WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
            (cleaned_name, bd_obj.isoformat()),
            one=True,
        )
        if dup:
            error = (
                "We could not complete this registration online because a record matching these details may already exist. "
                "Please use Resident Status Lookup or visit the Barangay Bayog Health Center for assistance."
            )
        else:
            try:
                insert(
                    """
                    INSERT INTO patients
                    (household_id, full_name, birthdate, sex, contact, address, email,
                     verification_status, priority_group, allergies, preferred_schedule_id)
                    VALUES (NULL, %s, %s, %s, %s, %s, %s, 'Pending', %s, %s, %s)
                    """,
                    (
                        cleaned_name,
                        bd_obj.isoformat(),
                        sex_clean,
                        contact_norm,
                        purok_clean,
                        email_clean,
                        pg_clean,
                        allergies_clean,
                        pref_sched_row["id"] if pref_sched_row else None,
                    ),
                )
                ok_em, target_em = _can_queue_email(email_clean)
                if ok_em:
                    background_tasks.add_task(
                        _send_registration_received_email_background,
                        cleaned_name,
                        target_em,
                        pref_sched_row,
                    )
                pref_msg = (
                    f" You also requested to join '{pref_sched_row['service']}'—once verified, staff will automatically place you in its queue."
                    if pref_sched_row
                    else ""
                )
                return render(
                    request,
                    "resident_register.html",
                    {
                        "upcoming_schedules": _upcoming_active_schedules(),
                        "error": "",
                        "success": (
                            f"Thank you, {cleaned_name}! Your online registration has been submitted and is now "
                            f"awaiting verification by Barangay Bayog Health Center staff.{pref_msg} "
                            "You can check your verification status anytime using the Status Lookup page."
                        ),
                        "form_data": {},
                    },
                )
            except Exception:
                error = (
                    "We could not complete this registration online because a record matching these details may already exist. "
                    "Please use Resident Status Lookup or visit the Barangay Bayog Health Center for assistance."
                )

    return render(
        request,
        "resident_register.html",
        {
            "upcoming_schedules": _upcoming_active_schedules(),
            "error": error,
            "success": "",
            "form_data": form_data,
        },
        status_code=400,
    )


# ---------- Public Resident Registration Status Lookup ----------
def _lookup_resident_status(full_name: str, bd_obj: date, verifier: str) -> Optional[Dict[str, Any]]:
    """
    3-factor resident lookup (full_name + birthdate + last-4 mobile digits or email).
    Returns ONLY non-sensitive registration status, rejection reason, preferred service,
    and upcoming active schedule queue entries — zero clinical history exposed.
    """
    cleaned = clean_name(full_name.replace("\x00", ""))
    ver = verifier.replace("\x00", "").strip()
    if not cleaned or not ver:
        return None

    patient = query(
        """
        SELECT p.id, p.full_name, p.birthdate, p.address, p.contact, p.email,
               p.verification_status, p.rejection_reason, p.priority_group,
               p.preferred_schedule_id,
               ps.service AS preferred_service, ps.sched_date AS preferred_date,
               ps.sched_time AS preferred_time, ps.place AS preferred_place
        FROM patients p
        LEFT JOIN schedules ps ON ps.id = p.preferred_schedule_id
        WHERE LOWER(p.full_name) = LOWER(%s) AND p.birthdate = %s
        LIMIT 1
        """,
        (cleaned, bd_obj.isoformat()),
        one=True,
    )
    if not patient:
        return None

    contact_digits = re.sub(r"\D", "", patient.get("contact") or "")
    email_stored = (patient.get("email") or "").strip().lower()
    ver_digits = re.sub(r"\D", "", ver)

    matched = False
    if len(ver_digits) >= 4 and contact_digits and contact_digits.endswith(ver_digits[-4:]):
        matched = True
    if email_stored and ver.lower() == email_stored:
        matched = True
    if not matched:
        return None

    upcoming_queues: List[Dict[str, Any]] = []
    if patient.get("verification_status") == "Verified":
        q_rows = query(
            """
            SELECT sa.queue_no, sa.status AS queue_status,
                   s.service, s.doctor, s.sched_date, s.sched_time, s.place
            FROM schedule_attendance sa
            JOIN schedules s ON s.id = sa.schedule_id
            WHERE sa.patient_id = %s AND s.status = 'Active' AND s.sched_date >= %s
            ORDER BY s.sched_date ASC, s.sched_time ASC
            """,
            (patient["id"], date.today().isoformat()),
        )
        for q in q_rows:
            upcoming_queues.append(
                {
                    "queue_no": q["queue_no"],
                    "queue_status": q["queue_status"],
                    "service": q["service"],
                    "doctor": q["doctor"],
                    "sched_date": str(q["sched_date"]),
                    "sched_time": t12(q["sched_time"]),
                    "place": q["place"],
                }
            )

    return {
        "full_name": patient["full_name"],
        "address": patient.get("address") or "Brgy. Bayog",
        "priority_group": patient.get("priority_group") or "General",
        "verification_status": patient["verification_status"],
        "rejection_reason": patient.get("rejection_reason") if patient["verification_status"] == "Rejected" else None,
        "preferred_service": patient.get("preferred_service"),
        "preferred_date": str(patient["preferred_date"]) if patient.get("preferred_date") else None,
        "upcoming_queues": upcoming_queues,
    }


@app.get("/resident-status", response_class=HTMLResponse, include_in_schema=False)
def resident_status_get(request: Request):
    return render(
        request,
        "resident_status.html",
        {"error": "", "result": None, "form_data": {}},
    )


@app.post("/resident-status", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def resident_status_post(
    request: Request,
    full_name: str = Form(""),
    birthdate: str = Form(""),
    verifier: str = Form(""),
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "status_lookup", ip, max_requests=15, window_seconds=600
    )
    if limited:
        return render(
            request,
            "resident_status.html",
            {
                "error": f"Too many status checks. Please try again in {retry_after} seconds.",
                "result": None,
                "form_data": {},
            },
            status_code=429,
        )

    cleaned_name = clean_name(full_name.replace("\x00", ""))
    bd_raw = birthdate.strip()
    ver_clean = verifier.replace("\x00", "").strip()[:100]
    form_data = {"full_name": cleaned_name, "birthdate": bd_raw, "verifier": ver_clean}

    bd_obj = parse_date_obj(bd_raw)
    if not cleaned_name or not bd_obj or len(ver_clean) < 4:
        return render(
            request,
            "resident_status.html",
            {
                "error": "Please enter your exact registered Full Name, Birthdate, and the last 4 digits of your mobile number (or your registered email).",
                "result": None,
                "form_data": form_data,
            },
            status_code=400,
        )

    res = _lookup_resident_status(cleaned_name, bd_obj, ver_clean)
    if not res:
        return render(
            request,
            "resident_status.html",
            {
                "error": "No matching registration found. Please check your exact name spelling, birthdate, and last 4 mobile digits or email.",
                "result": None,
                "form_data": form_data,
            },
            status_code=404,
        )

    return render(
        request,
        "resident_status.html",
        {"error": "", "result": res, "form_data": form_data},
    )


# ---------- Dashboard ----------
def _month_bounds(ref: Optional[date] = None) -> Tuple[str, str]:
    d = ref or date.today()
    first = d.replace(day=1)
    if first.month == 12:
        next_first = date(first.year + 1, 1, 1)
    else:
        next_first = date(first.year, first.month + 1, 1)
    last = next_first - timedelta(days=1)
    return first.isoformat(), last.isoformat()


def _get_dashboard_stats() -> Dict[str, Any]:
    today = date.today().isoformat()
    m_start, m_end = _month_bounds()
    return {
        "visits_today": query("SELECT COUNT(*) AS n FROM visits WHERE visit_date = %s", (today,), one=True)["n"],
        "visits_month": query(
            "SELECT COUNT(*) AS n FROM visits WHERE visit_date >= %s AND visit_date <= %s",
            (m_start, m_end),
            one=True,
        )["n"],
        "patients": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Verified'",
            one=True,
        )["n"],
        "pending_verifications": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Pending'",
            one=True,
        )["n"],
        "open_inquiries": get_open_inquiry_count(),
        "completed_checkups": query(
            "SELECT COUNT(*) AS n FROM schedule_attendance WHERE status = 'Done'",
            one=True,
        )["n"],
        "households": query("SELECT COUNT(*) AS n FROM households", one=True)["n"],
        "upcoming": query(
            "SELECT COUNT(*) AS n FROM schedules WHERE status = 'Active' AND sched_date >= %s",
            (today,),
            one=True,
        )["n"],
    }


def _build_automated_summaries() -> Dict[str, Any]:
    today = date.today()
    m_start, m_end = _month_bounds(today)
    cutoff_7d = (today - timedelta(days=6)).isoformat()
    cutoff_6m = (today.replace(day=1) - timedelta(days=155)).replace(day=1).isoformat()

    rows_6m = query(
        "SELECT visit_date, COALESCE(disposition, 'Treated & Discharged') AS disposition "
        "FROM visits WHERE visit_date >= %s ORDER BY visit_date DESC",
        (cutoff_6m,),
    )

    daily_map: Dict[str, int] = {}
    monthly_map: Dict[str, int] = {}
    month_disp_map: Dict[str, int] = {}

    for r in rows_6m:
        v_obj = parse_date_obj(r["visit_date"])
        if not v_obj:
            continue
        v_iso = v_obj.isoformat()
        ym = v_iso[:7]
        monthly_map[ym] = monthly_map.get(ym, 0) + 1
        if v_iso >= cutoff_7d:
            daily_map[v_iso] = daily_map.get(v_iso, 0) + 1
        if m_start <= v_iso <= m_end:
            disp = r["disposition"] or "Treated & Discharged"
            month_disp_map[disp] = month_disp_map.get(disp, 0) + 1

    daily_rows = [
        {"day": k, "count": daily_map[k]}
        for k in sorted(daily_map.keys(), reverse=True)
    ]
    monthly_rows = [
        {
            "month_key": k,
            "month_label": datetime.strptime(k + "-01", "%Y-%m-%d").strftime("%B %Y"),
            "count": monthly_map[k],
        }
        for k in sorted(monthly_map.keys(), reverse=True)[:6]
    ]
    disp_rows = [
        {"disposition": k, "count": v}
        for k, v in sorted(month_disp_map.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "month_name": today.strftime("%B %Y"),
        "daily": daily_rows,
        "monthly": monthly_rows,
        "dispositions": disp_rows,
    }


def _get_upcoming_followups(days_back: int = 7, days_ahead: int = 7) -> List[Dict[str, Any]]:
    today = date.today()
    start_iso = (today - timedelta(days=days_back)).isoformat()
    end_iso = (today + timedelta(days=days_ahead)).isoformat()
    rows = query(
        """
        SELECT v.id AS visit_id, v.patient_id, v.visit_date, v.reason, v.attending_provider,
               v.disposition, v.follow_up_date, v.followup_reminded_at,
               p.full_name, p.priority_group, p.contact, p.email, p.address
        FROM visits v
        JOIN patients p ON p.id = v.patient_id
        WHERE p.verification_status = 'Verified'
          AND v.follow_up_date IS NOT NULL
          AND v.follow_up_date >= %s
          AND v.follow_up_date <= %s
        ORDER BY v.follow_up_date ASC, v.id DESC
        LIMIT 30
        """,
        (start_iso, end_iso),
    )
    out: List[Dict[str, Any]] = []
    for r in rows:
        f_obj = parse_date_obj(r["follow_up_date"])
        if not f_obj:
            continue
        out.append(
            {
                "visit_id": r["visit_id"],
                "patient_id": r["patient_id"],
                "full_name": r["full_name"],
                "priority_group": r.get("priority_group") or "General",
                "contact": r.get("contact") or "",
                "email": (r.get("email") or "").strip(),
                "address": r.get("address") or "",
                "visit_date": str(r["visit_date"]),
                "reason": r["reason"],
                "attending_provider": r.get("attending_provider") or "",
                "disposition": r.get("disposition") or "For Follow-Up",
                "follow_up_date": f_obj.isoformat(),
                "followup_reminded_at": str(r["followup_reminded_at"]) if r.get("followup_reminded_at") else None,
                "is_overdue": f_obj < today,
                "is_today": f_obj == today,
            }
        )
    return out


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    u, resp = require_html_user(request)
    if resp:
        return resp

    today = date.today().isoformat()
    stats = _get_dashboard_stats()
    summaries = _build_automated_summaries()
    followups = _get_upcoming_followups(days_back=7, days_ahead=7)
    nxt = query(
        "SELECT id, service, doctor, sched_date, sched_time, place FROM schedules "
        "WHERE status = 'Active' AND sched_date >= %s ORDER BY sched_date, sched_time LIMIT 5",
        (today,),
    )
    recent = query(
        "SELECT v.visit_date, v.reason, v.disposition, p.id AS patient_id, p.full_name "
        "FROM visits v JOIN patients p ON p.id = v.patient_id "
        "ORDER BY v.visit_date DESC, v.id DESC LIMIT 5"
    )
    return render(
        request,
        "dashboard.html",
        {
            "s": stats,
            "nxt": nxt,
            "recent": recent,
            "summaries": summaries,
            "followups": followups,
        },
        active_page="dashboard",
    )


@app.post("/visits/{vid}/remind-followup", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def visit_remind_followup_post(
    request: Request,
    background_tasks: BackgroundTasks,
    vid: int,
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    row = (
        query(
            """
            SELECT v.id, v.reason, v.attending_provider, v.follow_up_date,
                   p.full_name, p.email, p.verification_status
            FROM visits v
            JOIN patients p ON p.id = v.patient_id
            WHERE v.id = %s
            """,
            (vid,),
            one=True,
        )
        if _is_valid_id(vid)
        else None
    )
    if not row or not row.get("follow_up_date"):
        flash(request, "Follow-up visit record not found.", "error")
        return RedirectResponse("/dashboard", status_code=303)
    if row.get("verification_status") != "Verified":
        flash(request, "Follow-up reminders can only be sent to Verified patients.", "error")
        return RedirectResponse("/dashboard", status_code=303)

    ok_em, info = _can_queue_email(row.get("email"))
    if not ok_em:
        flash(request, f"Could not email reminder to {row['full_name']}: {info}.", "error")
        return RedirectResponse("/dashboard", status_code=303)

    background_tasks.add_task(
        _send_followup_reminder_email_background,
        row["full_name"],
        info,
        str(row["follow_up_date"]),
        row["reason"],
        row.get("attending_provider"),
    )
    run("UPDATE visits SET followup_reminded_at = %s WHERE id = %s", (now_str(), vid))
    flash(request, f"Follow-up reminder email queued for {row['full_name']} ({info}).", "msg")
    return RedirectResponse("/dashboard", status_code=303)


# ---------- Patients & Verification Queue ----------
def _render_patients_page(
    request: Request,
    status_filter: str = "Verified",
    search: str = "",
    error: str = "",
    form_data: Optional[Dict[str, Any]] = None,
    status_code: int = 200,
) -> HTMLResponse:
    if status_filter not in ("Verified", "Pending", "Rejected"):
        status_filter = "Verified"

    search_clean = (search or "").strip()
    rows = query(
        """
        SELECT p.id, p.full_name, p.birthdate, p.sex, p.contact, p.email, p.address,
               p.priority_group, p.allergies, p.verification_status, p.rejection_reason,
               p.preferred_schedule_id,
               ps.service AS preferred_service, ps.sched_date AS preferred_sched_date
        FROM patients p
        LEFT JOIN schedules ps ON ps.id = p.preferred_schedule_id
        WHERE p.verification_status = %s
          AND (
            p.full_name LIKE %s
            OR COALESCE(p.address, '') LIKE %s
            OR COALESCE(p.email, '') LIKE %s
            OR COALESCE(p.contact, '') LIKE %s
          )
        ORDER BY p.id DESC
        LIMIT 200
        """,
        (
            status_filter,
            f"%{search_clean}%",
            f"%{search_clean}%",
            f"%{search_clean}%",
            f"%{search_clean}%",
        ),
    )

    counts = {
        "Verified": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Verified'", one=True
        )["n"],
        "Pending": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Pending'", one=True
        )["n"],
        "Rejected": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Rejected'", one=True
        )["n"],
    }
    households = query("SELECT id, household_no, head_name FROM households ORDER BY household_no")
    return render(
        request,
        "patients.html",
        {
            "error": error,
            "rows": rows,
            "households": households,
            "search": search_clean,
            "status_filter": status_filter,
            "counts": counts,
            "form_data": form_data or {},
        },
        active_page="patients",
        status_code=status_code,
    )


@app.get("/patients", response_class=HTMLResponse, include_in_schema=False)
def patients_get(
    request: Request,
    search: str = Query(""),
    status: str = Query("Verified"),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    return _render_patients_page(request, status_filter=status, search=search)


@app.get("/patients/pending", response_class=HTMLResponse, include_in_schema=False)
def patients_pending_get(request: Request, search: str = Query("")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    return _render_patients_page(request, status_filter="Pending", search=search)


@app.post("/patients", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patients_post(
    request: Request,
    full_name: str = Form(""),
    birthdate: str = Form(""),
    sex: str = Form(""),
    purok: str = Form(""),
    priority_group: str = Form("General"),
    allergies: str = Form(""),
    contact: str = Form(""),
    email: str = Form(""),
    household_id: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    cleaned_name = clean_name(full_name.replace("\x00", ""))
    bd_raw = birthdate.strip()
    bd_obj = parse_date_obj(bd_raw)
    sex_clean = sex.strip()
    address = normalize_purok_address(purok)
    pg_clean = priority_group.strip() or "General"
    allergies_clean, allergy_err = validate_allergies(allergies)
    contact_raw = contact.replace("\x00", "").strip()
    contact_norm = normalize_ph_mobile(contact_raw) if contact_raw else None
    email_clean = email.replace("\x00", "").strip()[:100] or None
    hid_raw = household_id.strip()
    hid: Optional[int] = safe_int(hid_raw, 0) if hid_raw else None
    if hid == 0 or (hid is not None and not _is_valid_id(hid)):
        hid = None

    form_data = {
        "full_name": cleaned_name,
        "birthdate": bd_raw,
        "sex": sex_clean,
        "purok": purok,
        "priority_group": pg_clean,
        "allergies": allergies.strip(),
        "contact": contact_norm or contact_raw,
        "email": email.strip(),
        "household_id": household_id,
    }

    pg_err = validate_clinical_priority(bd_obj, sex_clean, pg_clean) if (bd_obj and sex_clean in ("Male", "Female") and pg_clean in PRIORITY_GROUPS) else None
    error = ""
    if not cleaned_name or len(cleaned_name) < 2 or not bd_obj or not sex_clean or address not in PUROK_OPTIONS:
        error = "Please fill in the full name, valid birthdate, sex, and purok."
    elif len(cleaned_name) > 100:
        error = "Full name must be 100 characters or fewer."
    elif not is_valid_person_name(cleaned_name):
        error = "Full name must contain at least 2 letters and only valid name characters (letters, spaces, . , - ')."
    elif bd_obj > date.today():
        error = "Birthdate cannot be in the future."
    elif bd_obj < date(1900, 1, 1):
        error = "Please enter a realistic birthdate (1900 or later)."
    elif sex_clean not in ("Male", "Female"):
        error = "Please choose Male or Female."
    elif pg_clean not in PRIORITY_GROUPS:
        error = "Invalid priority group selected."
    elif pg_err:
        error = pg_err
    elif allergy_err:
        error = allergy_err
    elif contact_raw and not contact_norm:
        error = "Contact number must be a valid 11-digit Philippine mobile number (e.g. 09123456789) or left blank."
    elif email_clean and not is_valid_email(email_clean):
        error = "Please enter a valid email address (or leave it blank)."
    elif hid_raw and (hid is None or not query("SELECT id FROM households WHERE id = %s", (hid,), one=True)):
        error = "Selected household does not exist."
    else:
        found = query(
            "SELECT full_name, birthdate FROM patients "
            "WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
            (cleaned_name, bd_obj.isoformat()),
            one=True,
        )
        if found:
            error = (
                f"This patient is already recorded: {found['full_name']} "
                f"(born {found['birthdate']}). It was not added again."
            )
        else:
            try:
                insert(
                    """
                    INSERT INTO patients
                    (household_id, full_name, birthdate, sex, contact, address, email,
                     verification_status, priority_group, allergies)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'Verified', %s, %s)
                    """,
                    (
                        hid,
                        cleaned_name,
                        bd_obj.isoformat(),
                        sex_clean,
                        contact_norm,
                        address,
                        email_clean,
                        pg_clean,
                        allergies_clean,
                    ),
                )
                flash(request, f"Patient '{cleaned_name}' added and marked as Verified.", "msg")
                return RedirectResponse("/patients", status_code=303)
            except Exception:
                error = "Could not save patient (duplicate record or invalid reference)."

    return _render_patients_page(
        request, status_filter="Verified", error=error, form_data=form_data, status_code=400
    )


@app.post("/patients/{pid}/verify", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patient_verify_post(
    request: Request,
    background_tasks: BackgroundTasks,
    pid: int,
    next_status: str = Form("Pending"),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not is_admin_role(u["role"]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access only: only an Admin can verify pending resident registrations.",
        )
    safe_next = next_status if next_status in ("Verified", "Pending", "Rejected") else "Pending"
    p = (
        query(
            "SELECT id, full_name, email, preferred_schedule_id, verification_status FROM patients WHERE id = %s",
            (pid,),
            one=True,
        )
        if _is_valid_id(pid)
        else None
    )
    if not p:
        flash(request, "Patient record not found.", "error")
    elif p["verification_status"] == "Verified":
        flash(request, f"{p['full_name']} is already Verified; no changes were made.", "error")
    else:
        run(
            "UPDATE patients SET verification_status = 'Verified', rejection_reason = NULL WHERE id = %s",
            (pid,),
        )
        log_audit(u, "patient_verified", "patient", pid, f"Verified {p['full_name']}")
        queued_info = _auto_queue_preferred_schedule(pid, p.get("preferred_schedule_id"))
        em_queued, em_note = _queue_approval_email(
            background_tasks, p["full_name"], p.get("email"), queued_info
        )
        parts = [f"Approved and verified resident: {p['full_name']}."]
        if queued_info:
            parts.append(
                f"Auto-queued for '{queued_info['service']}' as #{int(queued_info['queue_no']):02d}."
            )
        if em_queued:
            parts.append(f"({em_note}.)")
        else:
            parts.append(f"(email not sent: {em_note}.)")
        flash(request, " ".join(parts), "msg")
    return RedirectResponse(f"/patients?status={safe_next}", status_code=303)


@app.post("/patients/{pid}/reject", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patient_reject_post(
    request: Request,
    background_tasks: BackgroundTasks,
    pid: int,
    rejection_reason: str = Form(""),
    next_status: str = Form("Pending"),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not is_admin_role(u["role"]):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access only: only an Admin can reject pending resident registrations.",
        )
    safe_next = next_status if next_status in ("Verified", "Pending", "Rejected") else "Pending"
    p = (
        query(
            "SELECT id, full_name, email, verification_status FROM patients WHERE id = %s",
            (pid,),
            one=True,
        )
        if _is_valid_id(pid)
        else None
    )
    if not p:
        flash(request, "Patient record not found.", "error")
    elif p["verification_status"] != "Pending":
        flash(
            request,
            f"Only Pending registrations can be rejected; {p['full_name']} is {p['verification_status']}.",
            "error",
        )
    else:
        reason_clean = rejection_reason.replace("\x00", "").strip()[:255] or None
        run(
            "UPDATE patients SET verification_status = 'Rejected', rejection_reason = %s WHERE id = %s",
            (reason_clean, pid),
        )
        log_audit(u, "patient_rejected", "patient", pid, f"Rejected {p['full_name']}")
        queued, note = _queue_rejection_email(
            background_tasks, p["full_name"], p.get("email"), reason_clean
        )
        if queued:
            flash(request, f"Rejected registration for {p['full_name']} ({note}).", "msg")
        else:
            flash(request, f"Rejected registration for {p['full_name']} (email not sent: {note}).", "msg")
    return RedirectResponse(f"/patients?status={safe_next}", status_code=303)


def _fetch_patient_with_household(pid: int) -> Optional[Dict[str, Any]]:
    if not _is_valid_id(pid):
        return None
    return query(
        """
        SELECT p.*, h.household_no, h.head_name AS household_head
        FROM patients p
        LEFT JOIN households h ON h.id = p.household_id
        WHERE p.id = %s
        """,
        (pid,),
        one=True,
    )


@app.post("/patients/{pid}/update", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patient_update_post(
    request: Request,
    pid: int,
    full_name: str = Form(""),
    birthdate: str = Form(""),
    sex: str = Form(""),
    purok: str = Form(""),
    priority_group: str = Form("General"),
    allergies: str = Form(""),
    contact: str = Form(""),
    email: str = Form(""),
    household_id: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    patient = query("SELECT * FROM patients WHERE id = %s", (pid,), one=True) if _is_valid_id(pid) else None
    if not patient:
        flash(request, "Patient record not found.", "error")
        return RedirectResponse("/patients", status_code=303)

    is_clin = is_clinical_role(u["role"])
    addr = normalize_purok_address(purok) if purok.strip() else (patient.get("address") or "")

    # Clinical staff (Admin / Doctor / Nurse) can edit full demographic & clinical details; BHWs edit contact/purok/household
    if is_clin:
        new_name = clean_name(full_name.replace("\x00", "")) if full_name.strip() else patient["full_name"]
        bd_obj = parse_date_obj(birthdate.strip()) if birthdate.strip() else parse_date_obj(patient.get("birthdate"))
        new_sex = sex.strip() if sex.strip() else (patient.get("sex") or "")
        pg_clean = priority_group.strip() or "General"
        allergies_clean, allergy_err = validate_allergies(allergies)
    else:
        new_name = patient["full_name"]
        bd_obj = parse_date_obj(patient.get("birthdate"))
        new_sex = patient.get("sex") or ""
        pg_clean = patient.get("priority_group") or "General"
        allergies_clean, allergy_err = patient.get("allergies"), None

    contact_raw = contact.replace("\x00", "").strip()
    existing_contact = (patient.get("contact") or "").strip()
    if not contact_raw:
        contact_to_save = None
        contact_valid = True
    elif contact_raw == existing_contact:
        contact_to_save = existing_contact
        contact_valid = True
    else:
        contact_to_save = normalize_ph_mobile(contact_raw)
        contact_valid = contact_to_save is not None

    email_clean = email.replace("\x00", "").strip()[:100] or None
    hid_raw = household_id.strip()
    hid: Optional[int] = safe_int(hid_raw, 0) if hid_raw else None
    if hid == 0 or (hid is not None and not _is_valid_id(hid)):
        hid = None

    pg_err = (
        validate_clinical_priority(bd_obj, new_sex, pg_clean)
        if (bd_obj and new_sex in ("Male", "Female") and pg_clean in PRIORITY_GROUPS)
        else None
    )

    earliest_visit = query(
        "SELECT MIN(visit_date) AS min_vd FROM visits WHERE patient_id = %s",
        (pid,),
        one=True,
    )
    min_visit_date = parse_date_obj(earliest_visit.get("min_vd")) if earliest_visit else None

    dup_other = (
        query(
            "SELECT id FROM patients WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s AND id != %s LIMIT 1",
            (new_name, bd_obj.isoformat(), pid),
            one=True,
        )
        if (new_name and bd_obj)
        else None
    )

    if not new_name or len(new_name) < 2 or len(new_name) > 100 or not is_valid_person_name(new_name):
        flash(request, "Full name must contain 2–100 valid name characters (at least 2 letters).", "error")
    elif not bd_obj or bd_obj > date.today() or bd_obj < date(1900, 1, 1):
        flash(request, "Please enter a valid birthdate (1900 up to today).", "error")
    elif min_visit_date and bd_obj > min_visit_date:
        flash(request, f"Birthdate cannot be later than an existing recorded visit ({min_visit_date.isoformat()}).", "error")
    elif new_sex not in ("Male", "Female"):
        flash(request, "Sex must be Male or Female.", "error")
    elif dup_other:
        flash(request, f"Another patient record already exists for '{new_name}' born {bd_obj.isoformat()}.", "error")
    elif addr and addr not in PUROK_OPTIONS:
        flash(request, "Please select a valid Purok (Purok 1 to Purok 10).", "error")
    elif pg_clean not in PRIORITY_GROUPS:
        flash(request, "Invalid priority group selected.", "error")
    elif pg_err:
        flash(request, pg_err, "error")
    elif allergy_err:
        flash(request, allergy_err, "error")
    elif not contact_valid:
        flash(request, "Contact number must be a valid 11-digit Philippine mobile number (e.g. 09123456789).", "error")
    elif email_clean and not is_valid_email(email_clean):
        flash(request, "Please enter a valid email address.", "error")
    elif hid_raw and (hid is None or not query("SELECT id FROM households WHERE id = %s", (hid,), one=True)):
        flash(request, "Selected household does not exist.", "error")
    else:
        old_allergies = (patient.get("allergies") or "").strip()
        new_allergies = (allergies_clean or "").strip()
        changed_fields = []
        if new_name != patient.get("full_name"):
            changed_fields.append(f"name='{patient.get('full_name')}'->'{new_name}'")
        if str(patient.get("birthdate")) != bd_obj.isoformat():
            changed_fields.append(f"birthdate={bd_obj.isoformat()}")
        if new_sex != patient.get("sex"):
            changed_fields.append(f"sex={new_sex}")
        if (addr or patient.get("address")) != patient.get("address"):
            changed_fields.append(f"purok={addr}")
        if pg_clean != (patient.get("priority_group") or "General"):
            changed_fields.append(f"priority={pg_clean}")
        if old_allergies != new_allergies:
            changed_fields.append("allergies")

        run(
            "UPDATE patients SET full_name = %s, birthdate = %s, sex = %s, household_id = %s, "
            "address = %s, priority_group = %s, allergies = %s, contact = %s, email = %s WHERE id = %s",
            (
                new_name,
                bd_obj.isoformat(),
                new_sex,
                hid,
                addr or patient.get("address"),
                pg_clean,
                allergies_clean,
                contact_to_save,
                email_clean,
                pid,
            ),
        )
        detail_summary = ", ".join(changed_fields) if changed_fields else "contact/household fields"
        if old_allergies != new_allergies:
            log_audit(
                u,
                "allergy_updated",
                "patient",
                pid,
                f"Allergies/profile updated for {new_name} ({detail_summary})",
            )
        else:
            log_audit(
                u,
                "patient_profile_updated",
                "patient",
                pid,
                f"Profile updated for {new_name} ({detail_summary})",
            )
        flash(request, "Patient clinical profile updated.", "msg")
    return RedirectResponse(f"/patients/{pid}", status_code=303)


@app.get("/patients/{pid}", response_class=HTMLResponse, include_in_schema=False)
def patient_view_get(request: Request, pid: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    patient = _fetch_patient_with_household(pid)
    if not patient:
        return render(
            request,
            "patient_view.html",
            {"patient": None, "visits": [], "households": [], "error": "Patient not found.", "visit_form": {}, "reopen_amend_modal": None},
            active_page="patients",
            status_code=404,
        )
    visits = query(
        """
        SELECT id, visit_date, reason, schedule_id, attending_provider,
               bp, temperature, weight_kg, diagnosis, treatment, disposition,
               referral_details, follow_up_date
        FROM visits
        WHERE patient_id = %s
        ORDER BY visit_date DESC, id DESC
        """,
        (pid,),
    )
    households = query("SELECT id, household_no, head_name FROM households ORDER BY household_no")
    return render(
        request,
        "patient_view.html",
        {
            "patient": patient,
            "visits": visits,
            "households": households,
            "error": "",
            "today": date.today().isoformat(),
            "visit_form": {},
            "reopen_amend_modal": None,
        },
        active_page="patients",
    )


def _build_visit_amendment_diff(
    existing: Dict[str, Any], updated: Dict[str, Any], amendment_reason: str
) -> str:
    """Build a compact human-readable & auditable before/after diff string for visit amendments."""
    tracked_fields = (
        "visit_date",
        "reason",
        "attending_provider",
        "bp",
        "temperature",
        "weight_kg",
        "diagnosis",
        "treatment",
        "disposition",
        "referral_details",
        "follow_up_date",
    )
    diffs: List[str] = []
    for fld in tracked_fields:
        old_raw = existing.get(fld)
        new_raw = updated.get(fld)
        old_s = "" if old_raw is None else str(old_raw).strip()
        new_s = "" if new_raw is None else str(new_raw).strip()
        if old_s != new_s:
            old_disp = old_s[:500] if old_s else "(empty)"
            new_disp = new_s[:500] if new_s else "(empty)"
            diffs.append(f'{fld}: "{old_disp}" -> "{new_disp}"')
    changes_str = "; ".join(diffs) if diffs else "no field changes"
    return f"Reason: {amendment_reason} | {changes_str}"[:4000]


@app.post("/patients/{pid}", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patient_view_post(
    request: Request,
    pid: int,
    visit_date: str = Form(""),
    reason: str = Form(""),
    attending_provider: str = Form(""),
    bp: str = Form(""),
    temperature: str = Form(""),
    weight_kg: str = Form(""),
    diagnosis: str = Form(""),
    treatment: str = Form(""),
    disposition: str = Form(""),
    confirm_urgent_discharge: Optional[str] = Form(None),
    referral_details: str = Form(""),
    follow_up_date: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not is_clinical_role(u["role"]):
        flash(request, "Clinical access only: only a Doctor, Nurse, or Admin can record clinical visits.", "error")
        return RedirectResponse(f"/patients/{pid}", status_code=303)
    patient = _fetch_patient_with_household(pid)
    if not patient:
        return render(
            request,
            "patient_view.html",
            {
                "patient": None,
                "visits": [],
                "households": [],
                "error": "Patient not found.",
                "visit_form": {},
                "reopen_amend_modal": None,
            },
            active_page="patients",
            status_code=404,
        )

    vdate = parse_date_obj(visit_date)
    patient_bd = parse_date_obj(patient.get("birthdate"))
    reason_clean = reason.replace("\x00", "").strip()[:255]
    provider_clean = clean_name(attending_provider.replace("\x00", ""))[:100]
    bp_norm, bp_err = validate_bp(bp)
    temp_norm, temp_err = validate_temperature(temperature)
    wt_norm, wt_err = validate_weight_kg(weight_kg)
    disp_raw = disposition.strip()
    urgent_confirmed = bool(confirm_urgent_discharge)
    disp_err = validate_urgent_disposition(bp_norm, temp_norm, disp_raw, urgent_confirmed)
    ref_clean = referral_details.replace("\x00", "").strip()[:255] or None
    fup_raw = follow_up_date.strip()
    fup_obj = parse_date_obj(fup_raw) if fup_raw else None

    visit_form = {
        "visit_date": visit_date.strip() or date.today().isoformat(),
        "attending_provider": attending_provider.strip(),
        "reason": reason.strip(),
        "bp": bp.strip(),
        "temperature": temperature.strip(),
        "weight_kg": weight_kg.strip(),
        "diagnosis": diagnosis.strip(),
        "treatment": treatment.strip(),
        "disposition": disp_raw,
        "confirm_urgent_discharge": urgent_confirmed,
        "referral_details": referral_details.strip(),
        "follow_up_date": fup_raw,
    }

    err = ""
    if patient.get("verification_status") != "Verified":
        err = "Visits can only be logged for Verified patients. Please approve and verify this patient first."
    elif not vdate or len(reason_clean) < 2:
        err = "Please fill in a valid visit date and reason (at least 2 characters)."
    elif vdate > date.today():
        err = "Visit date cannot be in the future."
    elif patient_bd and vdate < patient_bd:
        err = "Visit date cannot be earlier than the patient's birthdate."
    elif provider_clean and not is_valid_person_name(provider_clean):
        err = "Attending provider name must contain at least 2 letters and only valid name characters."
    elif bp_err:
        err = bp_err
    elif temp_err:
        err = temp_err
    elif wt_err:
        err = wt_err
    elif disp_err:
        err = disp_err
    elif fup_raw and not fup_obj:
        err = "Please enter a valid follow-up date."
    elif fup_obj and fup_obj < vdate:
        err = "Follow-up date cannot be earlier than the visit date."
    else:
        # Only block accidental rapid double-submit within 10 seconds with identical clinical fields;
        # allow legitimate same-day repeat visits (e.g. afternoon BP recheck or follow-up assessment).
        recent_cutoff = (datetime.now() - timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S")
        dup_visit = query(
            "SELECT id FROM visits WHERE patient_id = %s AND visit_date = %s AND LOWER(reason) = LOWER(%s) "
            "AND COALESCE(bp, '') = %s AND COALESCE(temperature, '') = %s "
            "AND COALESCE(diagnosis, '') = %s AND created_at IS NOT NULL AND created_at >= %s LIMIT 1",
            (
                pid,
                vdate.isoformat(),
                reason_clean,
                bp_norm or "",
                temp_norm or "",
                diagnosis.replace("\x00", "").strip()[:2000],
                recent_cutoff,
            ),
            one=True,
        )
        if dup_visit:
            err = "Duplicate submission ignored: this exact visit was just saved seconds ago."

    if err:
        visits = query(
            """
            SELECT id, visit_date, reason, schedule_id, attending_provider,
                   bp, temperature, weight_kg, diagnosis, treatment, disposition,
                   referral_details, follow_up_date
            FROM visits WHERE patient_id = %s ORDER BY visit_date DESC, id DESC
            """,
            (pid,),
        )
        households = query("SELECT id, household_no, head_name FROM households ORDER BY household_no")
        return render(
            request,
            "patient_view.html",
            {
                "patient": patient,
                "visits": visits,
                "households": households,
                "error": err,
                "today": date.today().isoformat(),
                "visit_form": visit_form,
                "reopen_amend_modal": None,
            },
            active_page="patients",
            status_code=400,
        )

    vid = insert(
        """
        INSERT INTO visits
        (patient_id, visit_date, reason, attending_provider, bp, temperature,
         weight_kg, diagnosis, treatment, disposition, referral_details, follow_up_date, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            pid,
            vdate.isoformat(),
            reason_clean,
            provider_clean or None,
            bp_norm,
            temp_norm,
            wt_norm,
            diagnosis.replace("\x00", "").strip()[:2000] or None,
            treatment.replace("\x00", "").strip()[:2000] or None,
            disp_raw,
            ref_clean,
            fup_obj.isoformat() if fup_obj else None,
            now_str(),
        ),
    )
    audit_note = f"Walk-in visit for {patient['full_name']} ({reason_clean[:80]})"
    if urgent_confirmed and disp_raw == "Treated & Discharged":
        audit_note += " [Urgent vital discharge confirmed]"
    log_audit(u, "visit_recorded", "visit", vid, audit_note)
    flash(request, "Clinical visit recorded.", "msg")
    return RedirectResponse(f"/patients/{pid}", status_code=303)


@app.post("/patients/{pid}/visits/{vid}/edit", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def patient_visit_edit_post(
    request: Request,
    pid: int,
    vid: int,
    visit_date: str = Form(""),
    reason: str = Form(""),
    attending_provider: str = Form(""),
    bp: str = Form(""),
    temperature: str = Form(""),
    weight_kg: str = Form(""),
    diagnosis: str = Form(""),
    treatment: str = Form(""),
    disposition: str = Form(""),
    confirm_urgent_discharge: Optional[str] = Form(None),
    referral_details: str = Form(""),
    follow_up_date: str = Form(""),
    amendment_reason: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not is_clinical_role(u["role"]):
        flash(request, "Clinical access only: only a Doctor, Nurse, or Admin can amend clinical visits.", "error")
        return RedirectResponse(f"/patients/{pid}", status_code=303)

    patient = _fetch_patient_with_household(pid)
    existing_visit = (
        query("SELECT * FROM visits WHERE id = %s AND patient_id = %s", (vid, pid), one=True)
        if (_is_valid_id(pid) and _is_valid_id(vid))
        else None
    )
    if not patient or not existing_visit:
        flash(request, "Visit record not found.", "error")
        return RedirectResponse(f"/patients/{pid}" if patient else "/patients", status_code=303)

    vdate = parse_date_obj(visit_date)
    patient_bd = parse_date_obj(patient.get("birthdate"))
    reason_clean = reason.replace("\x00", "").strip()[:255]
    provider_clean = clean_name(attending_provider.replace("\x00", ""))[:100]
    bp_norm, bp_err = validate_bp(bp)
    temp_norm, temp_err = validate_temperature(temperature)
    wt_norm, wt_err = validate_weight_kg(weight_kg)
    disp_clean = disposition.strip()
    urgent_confirmed = bool(confirm_urgent_discharge)
    disp_err = validate_urgent_disposition(bp_norm, temp_norm, disp_clean, urgent_confirmed)
    ref_clean = referral_details.replace("\x00", "").strip()[:255] or None
    fup_raw = follow_up_date.strip()
    fup_obj = parse_date_obj(fup_raw) if fup_raw else None
    amend_reason_clean = re.sub(r"\s+", " ", amendment_reason.replace("\x00", "")).strip()[:255]

    err = ""
    if not vdate or len(reason_clean) < 2:
        err = "Please enter a valid visit date and reason (at least 2 characters)."
    elif vdate > date.today():
        err = "Visit date cannot be in the future."
    elif patient_bd and vdate < patient_bd:
        err = "Visit date cannot be earlier than the patient's birthdate."
    elif provider_clean and not is_valid_person_name(provider_clean):
        err = "Attending provider name must contain at least 2 letters and only valid name characters."
    elif bp_err:
        err = bp_err
    elif temp_err:
        err = temp_err
    elif wt_err:
        err = wt_err
    elif disp_err:
        err = disp_err
    elif fup_raw and not fup_obj:
        err = "Please enter a valid follow-up date."
    elif fup_obj and fup_obj < vdate:
        err = "Follow-up date cannot be earlier than the visit date."
    elif len(amend_reason_clean) < 3:
        err = "Amendment reason is required (at least 3 characters) to update a saved clinical visit."

    if err:
        visits = query(
            """
            SELECT id, visit_date, reason, schedule_id, attending_provider,
                   bp, temperature, weight_kg, diagnosis, treatment, disposition,
                   referral_details, follow_up_date
            FROM visits WHERE patient_id = %s ORDER BY visit_date DESC, id DESC
            """,
            (pid,),
        )
        households = query("SELECT id, household_no, head_name FROM households ORDER BY household_no")
        return render(
            request,
            "patient_view.html",
            {
                "patient": patient,
                "visits": visits,
                "households": households,
                "error": "",
                "today": date.today().isoformat(),
                "visit_form": {},
                "reopen_amend_modal": {
                    "error": err,
                    "vid": vid,
                    "visit_date": visit_date.strip(),
                    "attending_provider": attending_provider.strip(),
                    "reason": reason.strip(),
                    "bp": bp.strip(),
                    "temperature": temperature.strip(),
                    "weight_kg": weight_kg.strip(),
                    "diagnosis": diagnosis.strip(),
                    "treatment": treatment.strip(),
                    "disposition": disp_clean,
                    "confirm_urgent_discharge": urgent_confirmed,
                    "referral_details": referral_details.strip(),
                    "follow_up_date": fup_raw,
                    "amendment_reason": amend_reason_clean,
                },
            },
            active_page="patients",
            status_code=400,
        )

    new_vals = {
        "visit_date": vdate.isoformat(),
        "reason": reason_clean,
        "attending_provider": provider_clean or None,
        "bp": bp_norm,
        "temperature": temp_norm,
        "weight_kg": wt_norm,
        "diagnosis": diagnosis.replace("\x00", "").strip()[:2000] or None,
        "treatment": treatment.replace("\x00", "").strip()[:2000] or None,
        "disposition": disp_clean,
        "referral_details": ref_clean,
        "follow_up_date": fup_obj.isoformat() if fup_obj else None,
    }
    diff_summary = _build_visit_amendment_diff(existing_visit, new_vals, amend_reason_clean)

    run(
        """
        UPDATE visits
        SET visit_date = %s, reason = %s, attending_provider = %s, bp = %s,
            temperature = %s, weight_kg = %s, diagnosis = %s, treatment = %s,
            disposition = %s, referral_details = %s, follow_up_date = %s
        WHERE id = %s AND patient_id = %s
        """,
        (
            new_vals["visit_date"],
            new_vals["reason"],
            new_vals["attending_provider"],
            new_vals["bp"],
            new_vals["temperature"],
            new_vals["weight_kg"],
            new_vals["diagnosis"],
            new_vals["treatment"],
            new_vals["disposition"],
            new_vals["referral_details"],
            new_vals["follow_up_date"],
            vid,
            pid,
        ),
    )
    log_audit(u, "visit_amended", "visit", vid, diff_summary)
    flash(request, f"Clinical visit #{vid} amended and recorded in the audit log.", "msg")
    return RedirectResponse(f"/patients/{pid}", status_code=303)


# ---------- Households ----------
def _households_with_counts(search: str = "") -> List[Dict[str, Any]]:
    q_clean = (search or "").strip()
    return query(
        """
        SELECT h.id, h.household_no, h.head_name, h.address,
               (SELECT COUNT(*) FROM patients p WHERE p.household_id = h.id AND p.verification_status = 'Verified') AS member_count
        FROM households h
        WHERE h.household_no LIKE %s OR h.head_name LIKE %s OR h.address LIKE %s
        ORDER BY h.household_no ASC
        LIMIT 300
        """,
        (f"%{q_clean}%", f"%{q_clean}%", f"%{q_clean}%"),
    )


@app.get("/households", response_class=HTMLResponse, include_in_schema=False)
def households_get(request: Request, search: str = Query("")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    rows = _households_with_counts(search)
    return render(
        request,
        "households.html",
        {"rows": rows, "search": search.strip(), "error": "", "form_data": {}},
        active_page="households",
    )


@app.post("/households", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def households_post(
    request: Request,
    household_no: str = Form(""),
    head_name: str = Form(""),
    purok: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    hno = household_no.replace("\x00", "").strip().upper()[:30]
    head = clean_name(head_name.replace("\x00", ""))[:100]
    addr = normalize_purok_address(purok)
    form_data = {"household_no": hno, "head_name": head, "purok": purok}

    error = ""
    if not hno or len(hno) < 2 or not head or len(head) < 2 or addr not in PUROK_OPTIONS:
        error = "Please fill in Household Number, Head of Household, and Purok (Purok 1 to Purok 10)."
    elif not is_valid_person_name(head):
        error = "Head of Household name must contain at least 2 letters and only valid name characters."
    elif query("SELECT id FROM households WHERE LOWER(household_no) = LOWER(%s) LIMIT 1", (hno,), one=True):
        error = f"Household number '{hno}' is already registered (duplicate prevented)."
    else:
        try:
            insert(
                "INSERT INTO households (household_no, head_name, address) VALUES (%s, %s, %s)",
                (hno, head, addr),
            )
            flash(request, f"Household {hno} ({head}) added.", "msg")
            return RedirectResponse("/households", status_code=303)
        except Exception:
            error = f"Household number '{hno}' could not be saved (may already exist)."

    return render(
        request,
        "households.html",
        {"rows": _households_with_counts(), "search": "", "error": error, "form_data": form_data},
        active_page="households",
        status_code=400,
    )


# ---------- Schedules ----------
def _schedules_with_counts() -> List[Dict[str, Any]]:
    return query(
        """
        SELECT s.*,
               (SELECT COUNT(*) FROM schedule_attendance sa WHERE sa.schedule_id = s.id) AS queue_total,
               (SELECT COUNT(*) FROM schedule_attendance sa WHERE sa.schedule_id = s.id AND sa.status = 'Done') AS queue_done
        FROM schedules s
        ORDER BY s.sched_date DESC, s.sched_time DESC
        """
    )


@app.get("/schedules", response_class=HTMLResponse, include_in_schema=False)
def schedules_get(request: Request, edit: str = Query("")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    edit_id = safe_int(edit, 0)
    edit_row = query("SELECT * FROM schedules WHERE id = %s", (edit_id,), one=True) if _is_valid_id(edit_id) else None
    if edit_row and not is_clinical_role(u["role"]):
        flash(request, "Only a Nurse or Admin can edit schedules.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if edit_row and edit_row.get("status") == "Cancelled":
        flash(request, "Cancelled schedules cannot be edited.", "error")
        return RedirectResponse("/schedules", status_code=303)
    rows = _schedules_with_counts()
    return render(
        request,
        "schedules.html",
        {"error": "", "edit": edit_row, "rows": rows, "form_data": {}},
        active_page="schedules",
    )


@app.post("/schedules", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedules_post(
    request: Request,
    background_tasks: BackgroundTasks,
    action: str = Form("add"),
    id: str = Form("0"),
    service: str = Form(""),
    doctor: str = Form(""),
    sched_date: str = Form(""),
    sched_time: str = Form(""),
    place: str = Form(""),
    max_slots: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    sid = safe_int(id, 0)

    if action == "cancel":
        if not is_admin_role(u["role"]):
            flash(request, "Admin access only: only the Admin can cancel schedules.", "error")
            return RedirectResponse("/schedules", status_code=303)
        existing = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
        if not existing:
            flash(request, "Schedule not found.", "error")
        elif existing.get("status") == "Cancelled":
            flash(request, "Schedule is already cancelled.", "msg")
        else:
            run("UPDATE schedules SET status = 'Cancelled' WHERE id = %s", (sid,))
            log_audit(u, "schedule_cancelled", "schedule", sid, f"Cancelled '{existing['service']}' ({existing['sched_date']})")
            affected = _collect_affected_schedule_recipients(sid)
            sender, app_pw = _gmail_credentials()
            if affected and sender and app_pw and is_valid_email(sender):
                background_tasks.add_task(
                    _send_schedule_change_emails_background, "cancelled", existing, None, affected
                )
                flash(
                    request,
                    f"Schedule cancelled. Urgent cancellation alert queued for {len(affected)} affected resident(s).",
                    "msg",
                )
            else:
                flash(request, "Schedule cancelled.", "msg")
        return RedirectResponse("/schedules", status_code=303)

    if not is_clinical_role(u["role"]):
        flash(request, "Clinical access only: only a Nurse or Admin can create or edit schedules.", "error")
        return RedirectResponse("/schedules", status_code=303)

    existing_for_update = None
    if action == "update":
        existing_for_update = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
        if not existing_for_update:
            flash(request, "Schedule not found.", "error")
            return RedirectResponse("/schedules", status_code=303)
        if existing_for_update.get("status") == "Cancelled":
            return render(
                request,
                "schedules.html",
                {
                    "error": "Cancelled schedules cannot be edited.",
                    "edit": None,
                    "rows": _schedules_with_counts(),
                    "form_data": {},
                },
                active_page="schedules",
                status_code=400,
            )

    f = {
        "service": service.replace("\x00", "").strip()[:100],
        "doctor": clean_name(doctor.replace("\x00", ""))[:100],
        "sched_date": sched_date.strip(),
        "sched_time": sched_time.strip(),
        "place": place.replace("\x00", "").strip()[:150],
    }
    slots_raw = max_slots.replace("\x00", "").strip()
    slots_val: Optional[int] = None
    slots_err = ""
    if slots_raw:
        if not slots_raw.isdigit() or not (1 <= int(slots_raw) <= 500):
            slots_err = "Slot capacity must be a whole number between 1 and 500 (or leave blank for unlimited)."
        else:
            slots_val = int(slots_raw)

    d_obj = parse_date_obj(f["sched_date"])
    t_parts = parse_time_parts(f["sched_time"])

    err = ""
    if not all(f.values()):
        err = "Please fill in all schedule fields."
    elif len(f["service"]) < 2 or len(f["place"]) < 2:
        err = "Service title and venue must be at least 2 characters."
    elif not is_valid_person_name(f["doctor"]):
        err = "Doctor / Provider name must contain at least 2 letters and only valid name characters."
    elif not d_obj:
        err = "Please enter a valid schedule date."
    elif d_obj < date.today():
        err = "Schedule date cannot be in the past."
    elif not t_parts:
        err = "Please enter a valid schedule time (HH:MM)."
    elif slots_err:
        err = slots_err

    time_sql = f"{t_parts[0]:02d}:{t_parts[1]:02d}:00" if t_parts else ""

    if not err:
        dup_sched = query(
            "SELECT id FROM schedules WHERE status = 'Active' AND LOWER(service) = LOWER(%s) "
            "AND sched_date = %s AND sched_time = %s AND LOWER(place) = LOWER(%s) AND id != %s LIMIT 1",
            (f["service"], d_obj.isoformat(), time_sql, f["place"], sid if action == "update" else 0),
            one=True,
        )
        if dup_sched:
            err = "An active schedule with the exact same service, date, time, and venue already exists."

    if err:
        f_out = dict(f, max_slots=slots_raw)
        return render(
            request,
            "schedules.html",
            {
                "error": err,
                "edit": existing_for_update if action == "update" else None,
                "rows": _schedules_with_counts(),
                "form_data": f_out,
            },
            active_page="schedules",
            status_code=400,
        )

    if action == "update":
        updated = run(
            "UPDATE schedules SET service=%s, doctor=%s, sched_date=%s, sched_time=%s, place=%s, max_slots=%s "
            "WHERE id=%s AND status != 'Cancelled'",
            (f["service"], f["doctor"], d_obj.isoformat(), time_sql, f["place"], slots_val, sid),
        )
        if updated == 0:
            flash(request, "Cancelled schedules cannot be edited.", "error")
        else:
            new_sched = {
                "service": f["service"],
                "doctor": f["doctor"],
                "sched_date": d_obj.isoformat(),
                "sched_time": time_sql,
                "place": f["place"],
            }
            changed = (
                existing_for_update["service"] != new_sched["service"]
                or existing_for_update["doctor"] != new_sched["doctor"]
                or str(existing_for_update["sched_date"]) != new_sched["sched_date"]
                or hhmm(existing_for_update["sched_time"]) != hhmm(new_sched["sched_time"])
                or existing_for_update["place"] != new_sched["place"]
            )
            affected = _collect_affected_schedule_recipients(sid) if changed else []
            sender, app_pw = _gmail_credentials()
            if affected and sender and app_pw and is_valid_email(sender):
                background_tasks.add_task(
                    _send_schedule_change_emails_background,
                    "rescheduled",
                    existing_for_update,
                    new_sched,
                    affected,
                )
                flash(
                    request,
                    f"Schedule updated. Reschedule alert queued for {len(affected)} affected resident(s).",
                    "msg",
                )
            else:
                flash(request, "Schedule updated.", "msg")
    else:
        insert(
            "INSERT INTO schedules (service, doctor, sched_date, sched_time, place, status, max_slots) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', %s)",
            (f["service"], f["doctor"], d_obj.isoformat(), time_sql, f["place"], slots_val),
        )
        flash(request, "Schedule added.", "msg")
    return RedirectResponse("/schedules", status_code=303)


# ---------- Resident Help & Inquiry Desk ----------
INQUIRY_CATEGORIES = (
    "Registration Correction",
    "Schedule Question",
    "Notice / Email Issue",
    "Other Non-Medical Concern",
)


def _render_contact(request: Request, *, error: str = "", success: str = "", form_data=None, status_code: int = 200):
    return render(
        request,
        "contact.html",
        {
            "error": error,
            "success": success,
            "form_data": form_data or {},
            "inquiry_categories": INQUIRY_CATEGORIES,
        },
        status_code=status_code,
    )


@app.get("/contact", response_class=HTMLResponse, include_in_schema=False)
def contact_get(request: Request):
    return _render_contact(request)


@app.post("/contact", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def contact_post(
    request: Request,
    full_name: str = Form(""),
    purok: str = Form(""),
    contact: str = Form(""),
    category: str = Form(""),
    message: str = Form(""),
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "contact_inquiry", ip, max_requests=5, window_seconds=600
    )
    if limited:
        return _render_contact(
            request,
            error=f"Too many inquiries from your network. Please wait {retry_after} seconds before trying again.",
            status_code=429,
        )

    name_clean = clean_name(full_name.replace("\x00", ""))
    purok_clean = normalize_purok_address(purok)
    contact_raw = contact.replace("\x00", "").strip()
    category_clean = category.strip()
    message_clean = message.replace("\x00", "").strip()
    contact_norm = normalize_ph_mobile(contact_raw) if contact_raw else None

    form_data = {
        "full_name": name_clean,
        "purok": purok_clean,
        "contact": contact_raw[:100],
        "category": category_clean,
        "message": message_clean[:1000],
    }

    error = ""
    if not name_clean or not is_valid_person_name(name_clean) or len(name_clean) > 100:
        error = "Please enter your full name (at least 2 letters, 100 characters or fewer)."
    elif purok_clean not in PUROK_OPTIONS:
        error = "Please choose your Purok (Purok 1 to Purok 10)."
    elif not contact_raw or len(contact_raw) > 100:
        error = "Please enter a contact number or email address."
    elif not contact_norm and not is_valid_email(contact_raw):
        error = "Contact must be a valid Philippine mobile number (09XXXXXXXXX) or a valid email address."
    elif category_clean not in INQUIRY_CATEGORIES:
        error = "Please choose a valid category."
    elif len(message_clean) < 10:
        error = "Please describe your concern in at least 10 characters."
    elif len(message_clean) > 1000:
        error = "Your message must be 1000 characters or fewer."

    if error:
        return _render_contact(request, error=error, form_data=form_data, status_code=400)

    insert(
        "INSERT INTO resident_inquiries (full_name, purok, contact, category, message, status, created_at) "
        "VALUES (%s, %s, %s, %s, %s, 'Open', %s)",
        (name_clean, purok_clean, contact_norm or contact_raw, category_clean, message_clean, now_str()),
    )
    return _render_contact(
        request,
        success=(
            "Your inquiry was received. Clinic staff will review it. "
            "Please keep your contact details reachable; staff may reach out to you."
        ),
    )


@app.get("/inquiries", response_class=HTMLResponse, include_in_schema=False)
def inquiries_get(request: Request, status_filter: str = Query("Open", alias="status")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    sf = status_filter if status_filter in ("Open", "Resolved", "All") else "Open"
    if sf == "All":
        rows = query("SELECT * FROM resident_inquiries ORDER BY id DESC LIMIT 500")
    else:
        rows = query(
            "SELECT * FROM resident_inquiries WHERE status = %s ORDER BY id DESC LIMIT 500", (sf,)
        )
    counts = {"Open": 0, "Resolved": 0}
    for r in query("SELECT status, COUNT(*) AS n FROM resident_inquiries GROUP BY status"):
        if r["status"] in counts:
            counts[r["status"]] = int(r["n"])
    counts["All"] = counts["Open"] + counts["Resolved"]
    return render(
        request,
        "inquiries.html",
        {"rows": rows, "counts": counts, "status_filter": sf},
        active_page="inquiries",
    )


@app.post("/inquiries/{inq_id}/resolve", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def inquiry_resolve_post(
    request: Request,
    inq_id: int,
    staff_notes: str = Form(""),
    next_status: str = Form("Open"),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    safe_next = next_status if next_status in ("Open", "Resolved", "All") else "Open"
    row = (
        query("SELECT id, status FROM resident_inquiries WHERE id = %s", (inq_id,), one=True)
        if _is_valid_id(inq_id)
        else None
    )
    if not row:
        flash(request, "Inquiry not found.", "error")
    elif row["status"] == "Resolved":
        flash(request, "This inquiry is already resolved; no changes were made.", "error")
    else:
        notes_clean = staff_notes.replace("\x00", "").strip()[:1000] or None
        updated = run(
            "UPDATE resident_inquiries SET status = 'Resolved', staff_notes = %s, resolved_by = %s, "
            "resolved_at = %s WHERE id = %s AND status = 'Open'",
            (notes_clean, str(u["username"])[:100], now_str(), inq_id),
        )
        if updated:
            log_audit(u, "resolve_inquiry", "resident_inquiry", inq_id, "Resolved resident inquiry")
            flash(request, "Inquiry marked as resolved.", "msg")
        else:
            flash(request, "This inquiry is already resolved; no changes were made.", "error")
    return RedirectResponse(f"/inquiries?status={safe_next}", status_code=303)


# ---------- Schedule Check-Up Queue & Completion Slip ----------
_PRIORITY_LANE_GROUPS = {"Pregnant", "Senior Citizen", "PWD", "Infant/Pediatric"}


def _queue_row_sort_key(r: Dict[str, Any]) -> Tuple[int, int, int, int, int, str, int, int]:
    """
    Active queue clinical acuity + priority sorting:
      For active rows (Waiting / Scheduled):
        1. Urgent clinical vital flag (BP >= 180/120 or < 80/50, Temp >= 39.0°C or < 35.0°C) FIRST
        2. Attention-required clinical vital flag SECOND
        3. Checked-in Waiting ahead of not-yet-arrived Scheduled (when no abnormal vital alert)
        4. Priority Group (Pregnant, Senior Citizen, PWD, Infant/Pediatric) THIRD
        5. Arrival / check-in time (or queue_no) FOURTH
      Completed (Done) and No-Show rows remain ordered below the active queue.
    """
    st = r.get("status") or "Scheduled"
    qno = int(r["queue_no"]) if r.get("queue_no") is not None else 999999
    if st in ("Done", "No-Show"):
        end_rank = 2 if st == "Done" else 3
        return (end_rank, 2, 2, 1, 1, "", qno, int(r["id"]))

    flags = evaluate_vital_review_flags(
        r.get("bp") or r.get("triage_bp"),
        r.get("temperature") or r.get("triage_temperature"),
    )
    if any(f.get("tier") == "urgent" for f in flags):
        vital_rank = 0
    elif any(f.get("tier") == "attention" for f in flags):
        vital_rank = 1
    else:
        vital_rank = 2

    st_sub = 0 if st == "Waiting" else 1
    # Patients with Urgent or Attention vitals bubble ahead of all non-flagged rows;
    # among non-flagged rows, Waiting (in clinic) stays ahead of Scheduled (not arrived).
    active_group = 0 if vital_rank < 2 else st_sub
    pg = (r.get("priority_group") or "General").strip()
    lane_rank = 0 if pg in _PRIORITY_LANE_GROUPS else 1
    arrived = str(r.get("checked_in_at") or "") if st == "Waiting" else ""
    return (0, active_group, vital_rank, lane_rank, st_sub, arrived, qno, int(r["id"]))


def _get_schedule_queue_data(sid: int) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    empty_counts: Dict[str, Any] = {
        "total": 0,
        "scheduled": 0,
        "waiting": 0,
        "done": 0,
        "no_show": 0,
        "max_slots": None,
        "remaining_slots": None,
    }
    if not _is_valid_id(sid):
        return None, [], empty_counts
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)
    if not schedule:
        return None, [], empty_counts

    rows = query(
        """
        SELECT sa.id, sa.schedule_id, sa.patient_id, sa.queue_no, sa.status,
               sa.checked_in_at, sa.completed_at, sa.completed_by, sa.visit_id,
               sa.triage_bp, sa.triage_temperature, sa.triage_weight_kg,
               sa.triage_recorded_by, sa.triage_recorded_at,
               p.full_name, p.birthdate, p.sex, p.address, p.contact, p.email,
               p.priority_group, p.allergies,
               v.bp, v.temperature, v.weight_kg, v.disposition, v.referral_details
        FROM schedule_attendance sa
        JOIN patients p ON p.id = sa.patient_id
        LEFT JOIN visits v ON v.id = sa.visit_id
        WHERE sa.schedule_id = %s
        """,
        (sid,),
    )
    rows.sort(key=_queue_row_sort_key)
    max_slots = int(schedule["max_slots"]) if schedule.get("max_slots") is not None else None
    remaining_slots = max(0, max_slots - len(rows)) if max_slots is not None else None
    counts: Dict[str, Any] = {
        "total": len(rows),
        "scheduled": sum(1 for r in rows if r["status"] == "Scheduled"),
        "waiting": sum(1 for r in rows if r["status"] == "Waiting"),
        "done": sum(1 for r in rows if r["status"] == "Done"),
        "no_show": sum(1 for r in rows if r["status"] == "No-Show"),
        "max_slots": max_slots,
        "remaining_slots": remaining_slots,
    }
    return schedule, rows, counts


def _next_queue_no(sid: int) -> int:
    row = query(
        "SELECT COALESCE(MAX(queue_no), 0) AS mx FROM schedule_attendance WHERE schedule_id = %s",
        (sid,),
        one=True,
    )
    return int(row["mx"] or 0) + 1


def _complete_attendance_record(
    schedule: Dict[str, Any],
    att: Dict[str, Any],
    completed_by: str,
    attending_provider: Optional[str],
    bp: Optional[str],
    temperature: Optional[str],
    weight_kg: Optional[str],
    diagnosis: str,
    treatment: Optional[str],
    disposition: str,
    follow_up_date: Optional[str],
    referral_details: Optional[str] = None,
    confirm_urgent_discharge: bool = False,
) -> Tuple[bool, str, Optional[int]]:
    if schedule.get("status") != "Active":
        return False, "Cannot complete check-ups for a Cancelled schedule.", None

    sched_d = parse_date_obj(schedule.get("sched_date"))
    if sched_d and sched_d > date.today():
        return (
            False,
            f"Cannot mark check-ups as Done for a future-dated schedule ({sched_d.isoformat()}). "
            "Check-ups can only be completed on or after the scheduled service date.",
            None,
        )

    if att["status"] == "Done" or att.get("visit_id"):
        return False, "Check-up is already marked as Done for this patient (duplicate check-up prevented).", None
    if att["status"] == "No-Show":
        return False, "Cannot complete check-up for a 'No-Show' patient. Please check the patient in first.", None

    provider_raw = clean_name((attending_provider or "").replace("\x00", ""))[:100]
    if provider_raw and not is_valid_person_name(provider_raw):
        return False, "Attending provider name must contain at least 2 letters and only valid name characters.", None

    bp_input = bp if (bp and str(bp).strip()) else att.get("triage_bp")
    temp_input = temperature if (temperature and str(temperature).strip()) else att.get("triage_temperature")
    wt_input = weight_kg if (weight_kg and str(weight_kg).strip()) else att.get("triage_weight_kg")

    bp_norm, bp_err = validate_bp(bp_input)
    if bp_err:
        return False, bp_err, None
    temp_norm, temp_err = validate_temperature(temp_input)
    if temp_err:
        return False, temp_err, None
    wt_norm, wt_err = validate_weight_kg(wt_input)
    if wt_err:
        return False, wt_err, None

    disp_clean = (disposition or "").strip()
    disp_err = validate_urgent_disposition(bp_norm, temp_norm, disp_clean, confirm_urgent_discharge)
    if disp_err:
        return False, disp_err, None

    fup_raw = (follow_up_date or "").strip()
    fup = parse_date_obj(fup_raw) if fup_raw else None
    if fup_raw and not fup:
        return False, "Invalid follow-up date format.", None
    if fup and fup < date.today():
        return False, "Follow-up date cannot be in the past.", None

    provider = (provider_raw or schedule["doctor"])[:100]
    ref_clean = (referral_details or "").replace("\x00", "").strip()[:255] or None

    visit_id = insert(
        """
        INSERT INTO visits
        (patient_id, schedule_id, visit_date, reason, attending_provider,
         bp, temperature, weight_kg, diagnosis, treatment, disposition, referral_details, follow_up_date, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            att["patient_id"],
            schedule["id"],
            date.today().isoformat(),
            schedule["service"][:255],
            provider,
            bp_norm,
            temp_norm,
            wt_norm,
            diagnosis.replace("\x00", "").strip()[:2000],
            (treatment or "").replace("\x00", "").strip()[:2000] or None,
            disp_clean,
            ref_clean,
            fup.isoformat() if fup else None,
            now_str(),
        ),
    )

    updated = run(
        """
        UPDATE schedule_attendance
        SET status = 'Done', completed_at = %s, completed_by = %s, visit_id = %s
        WHERE id = %s AND status != 'Done' AND visit_id IS NULL
        """,
        (now_str(), completed_by[:100], visit_id, att["id"]),
    )
    if updated == 0:
        # Guard against concurrent double-click completion by rolling back the duplicate visit
        run("DELETE FROM visits WHERE id = %s", (visit_id,))
        return False, "Check-up was already marked as Done for this patient (duplicate prevented).", None

    return True, "Check-up completed and automatically logged to Visit History.", visit_id


@app.get("/schedules/{sid}/queue", response_class=HTMLResponse, include_in_schema=False)
def schedule_queue_get(request: Request, sid: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule, rows, counts = _get_schedule_queue_data(sid)
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)

    queued_ids = {r["patient_id"] for r in rows}
    all_verified = query(
        "SELECT id, full_name, birthdate, address, priority_group, allergies "
        "FROM patients WHERE verification_status = 'Verified' ORDER BY full_name"
    )
    available_patients = [p for p in all_verified if p["id"] not in queued_ids]

    sched_d = parse_date_obj(schedule.get("sched_date"))
    is_future_schedule = bool(sched_d and sched_d > date.today())

    return render(
        request,
        "schedule_queue.html",
        {
            "schedule": schedule,
            "rows": rows,
            "counts": counts,
            "available_patients": available_patients,
            "is_future_schedule": is_future_schedule,
            "reopen_modal": None,
        },
        active_page="schedules",
    )


@app.post("/schedules/{sid}/queue/add-purok", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_add_purok(request: Request, sid: int, purok: str = Form("ALL")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT id, status, max_slots FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if schedule["status"] != "Active":
        flash(request, "Cannot add patients to a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    purok_clean = purok.strip()
    if purok_clean == "ALL" or not purok_clean:
        candidates = query(
            "SELECT id FROM patients WHERE verification_status = 'Verified' ORDER BY full_name"
        )
        label = "All Puroks"
    else:
        purok_norm = normalize_purok_address(purok_clean)
        purok_short = purok_norm.split(",")[0]  # e.g. "Purok 3"
        candidates = query(
            "SELECT id FROM patients WHERE verification_status = 'Verified' "
            "AND (LOWER(address) = LOWER(%s) OR LOWER(address) LIKE LOWER(%s) OR LOWER(address) LIKE LOWER(%s)) "
            "ORDER BY full_name",
            (purok_short, f"{purok_short},%", f"{purok_short} %"),
        )
        label = purok_norm

    enq = atomic_enqueue_patients(sid, [int(c["id"]) for c in candidates])
    if not enq["found"]:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if not enq["active"]:
        flash(request, "Cannot add patients to a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    added = len(enq["added"])
    skipped_cap = len(enq["skipped_capacity"])
    max_slots = enq["max_slots"]

    if added == 0 and skipped_cap > 0 and max_slots is not None:
        flash(request, f"Queue is full (capacity limit of {max_slots} slots reached).", "error")
    elif added and skipped_cap:
        flash(
            request,
            f"Added {added} verified patient(s) from {label} (stopped at capacity limit of {max_slots}; {skipped_cap} skipped).",
            "msg",
        )
    elif added:
        flash(request, f"Added {added} verified patient(s) from {label} to the queue.", "msg")
    else:
        flash(request, f"No new verified patients from {label} to add (all already queued or none found).", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/add-patient", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_add_patient(request: Request, sid: int, patient_id: str = Form("")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not _is_valid_id(sid):
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)

    pid = safe_int(patient_id, 0)
    if not _is_valid_id(pid):
        flash(request, "Please select a verified patient to add.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    patient = query(
        "SELECT id, full_name, verification_status FROM patients WHERE id = %s",
        (pid,),
        one=True,
    )
    if not patient or patient["verification_status"] != "Verified":
        flash(request, "Only Verified patients can be added to the check-up queue.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    enq = atomic_enqueue_patients(sid, [pid])
    if not enq["found"]:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if not enq["active"]:
        flash(request, "Cannot add walk-in patients to a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)
    if enq["already_queued"]:
        flash(request, f"{patient['full_name']} is already in the queue for this schedule.", "error")
    elif enq["skipped_capacity"]:
        flash(request, f"Queue is full (capacity limit of {enq['max_slots']} slots reached).", "error")
    elif enq["added"]:
        qno = enq["added"][0][1]
        flash(request, f"Added {patient['full_name']} to queue as #{qno:02d}.", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/checkin", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_checkin(request: Request, sid: int, att_id: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT id, status FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if schedule["status"] != "Active":
        flash(request, "Cannot check in patients on a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    att = (
        query(
            "SELECT id, status FROM schedule_attendance WHERE id = %s AND schedule_id = %s",
            (att_id, sid),
            one=True,
        )
        if _is_valid_id(att_id)
        else None
    )
    if not att:
        flash(request, "Queue entry not found.", "error")
    elif att["status"] == "Done":
        flash(request, "Completed check-ups cannot be reverted to Waiting.", "error")
    else:
        run(
            "UPDATE schedule_attendance SET status = 'Waiting', checked_in_at = %s WHERE id = %s",
            (now_str(), att_id),
        )
        flash(request, "Patient checked in (Waiting).", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/noshow", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_noshow(
    request: Request,
    background_tasks: BackgroundTasks,
    sid: int,
    att_id: int,
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if schedule["status"] != "Active":
        flash(request, "Cannot update attendance on a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    att = (
        query(
            """
            SELECT sa.id, sa.status, p.full_name, p.email
            FROM schedule_attendance sa
            JOIN patients p ON p.id = sa.patient_id
            WHERE sa.id = %s AND sa.schedule_id = %s
            """,
            (att_id, sid),
            one=True,
        )
        if _is_valid_id(att_id)
        else None
    )
    if not att:
        flash(request, "Queue entry not found.", "error")
    elif att["status"] == "Done":
        flash(request, "Completed check-ups cannot be marked as No-Show.", "error")
    else:
        run("UPDATE schedule_attendance SET status = 'No-Show' WHERE id = %s", (att_id,))
        ok_em, target_em = _can_queue_email(att.get("email"))
        if ok_em:
            background_tasks.add_task(
                _send_noshow_email_background,
                att["full_name"],
                target_em,
                schedule["service"],
                schedule["sched_date"],
                schedule["sched_time"],
                schedule["place"],
            )
            flash(request, f"Patient marked as No-Show (missed check-up notice queued to {target_em}).", "msg")
        else:
            flash(request, "Patient marked as No-Show.", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/triage", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_triage(
    request: Request,
    sid: int,
    att_id: int,
    bp: str = Form(""),
    temperature: str = Form(""),
    weight_kg: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT id, status FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    if schedule["status"] != "Active":
        flash(request, "Cannot record triage vitals on a Cancelled schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    att = (
        query(
            """
            SELECT sa.id, sa.status, sa.checked_in_at, p.full_name
            FROM schedule_attendance sa
            JOIN patients p ON p.id = sa.patient_id
            WHERE sa.id = %s AND sa.schedule_id = %s
            """,
            (att_id, sid),
            one=True,
        )
        if _is_valid_id(att_id)
        else None
    )
    if not att:
        flash(request, "Queue entry not found.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)
    if att["status"] == "Done":
        flash(request, "Check-up is already Done; amend the visit from the patient's profile instead.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)
    if att["status"] == "No-Show":
        flash(
            request,
            "Cannot record triage vitals for a 'No-Show' patient. Please click Check In to reactivate them to 'Waiting' first.",
            "error",
        )
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    bp_norm, bp_err = validate_bp(bp)
    temp_norm, temp_err = validate_temperature(temperature)
    wt_norm, wt_err = validate_weight_kg(weight_kg)

    if bp_err or temp_err or wt_err:
        flash(request, bp_err or temp_err or wt_err or "Invalid triage vital sign.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)
    if not (bp_norm or temp_norm or wt_norm):
        flash(request, "Please enter at least one triage vital sign (BP, Temperature, or Weight).", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    ts = now_str()
    next_status = "Waiting" if att["status"] in ("Scheduled", "Waiting") else att["status"]
    checked_in = att["checked_in_at"] or ts
    run(
        """
        UPDATE schedule_attendance
        SET status = %s, checked_in_at = %s,
            triage_bp = COALESCE(%s, triage_bp),
            triage_temperature = COALESCE(%s, triage_temperature),
            triage_weight_kg = COALESCE(%s, triage_weight_kg),
            triage_recorded_by = %s, triage_recorded_at = %s
        WHERE id = %s
        """,
        (next_status, checked_in, bp_norm, temp_norm, wt_norm, u["full_name"][:100], ts, att_id),
    )
    log_audit(
        u,
        "triage_recorded",
        "schedule_attendance",
        att_id,
        f"Triage vitals for {att['full_name']} (BP={bp_norm or '-'}, Temp={temp_norm or '-'}, Wt={wt_norm or '-'})",
    )
    flash(request, f"Triage vitals saved for {att['full_name']}.", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/complete", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def schedule_queue_complete(
    request: Request,
    background_tasks: BackgroundTasks,
    sid: int,
    att_id: int,
    attending_provider: str = Form(""),
    bp: str = Form(""),
    temperature: str = Form(""),
    weight_kg: str = Form(""),
    diagnosis: str = Form(""),
    treatment: str = Form(""),
    disposition: str = Form(""),
    referral_details: str = Form(""),
    follow_up_date: str = Form(""),
    confirm_urgent_discharge: Optional[str] = Form(None),
    send_summary_email: Optional[str] = Form(None),
    include_clinical_details: Optional[str] = Form(None),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not is_clinical_role(u["role"]):
        flash(request, "Clinical access only: only a Doctor, Nurse, or Admin can complete check-ups and record diagnoses.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)

    att = (
        query(
            """
            SELECT sa.*, p.full_name, p.birthdate, p.sex, p.allergies, p.priority_group
            FROM schedule_attendance sa
            JOIN patients p ON p.id = sa.patient_id
            WHERE sa.id = %s AND sa.schedule_id = %s
            """,
            (att_id, sid),
            one=True,
        )
        if _is_valid_id(att_id)
        else None
    )
    if not att:
        flash(request, "Queue entry not found.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    def _render_queue_with_modal_error(err_msg: str) -> HTMLResponse:
        sched_data, rows, counts = _get_schedule_queue_data(sid)
        queued_ids = {r["patient_id"] for r in rows}
        all_verified = query(
            "SELECT id, full_name, birthdate, address, priority_group, allergies "
            "FROM patients WHERE verification_status = 'Verified' ORDER BY full_name"
        )
        avail = [p for p in all_verified if p["id"] not in queued_ids]
        sd = parse_date_obj(schedule.get("sched_date"))
        return render(
            request,
            "schedule_queue.html",
            {
                "schedule": sched_data or schedule,
                "rows": rows,
                "counts": counts,
                "available_patients": avail,
                "is_future_schedule": bool(sd and sd > date.today()),
                "reopen_modal": {
                    "error": err_msg,
                    "att_id": att_id,
                    "name": att["full_name"],
                    "age_sex": f"{age_label(att.get('birthdate'))} • {att.get('sex') or ''}",
                    "allergies": att.get("allergies") or "",
                    "allergy_state": allergy_state(att.get("allergies")),
                    "priority": att.get("priority_group") or "General",
                    "attending_provider": attending_provider,
                    "bp": bp,
                    "temperature": temperature,
                    "weight_kg": weight_kg,
                    "diagnosis": diagnosis,
                    "treatment": treatment,
                    "disposition": disposition,
                    "referral_details": referral_details,
                    "follow_up_date": follow_up_date,
                    "confirm_urgent_discharge": bool(confirm_urgent_discharge),
                    "send_summary_email": bool(send_summary_email),
                    "include_clinical_details": bool(include_clinical_details),
                },
            },
            active_page="schedules",
            status_code=400,
        )

    if not diagnosis.strip():
        return _render_queue_with_modal_error("Findings / Diagnosis is required to mark a check-up as Done.")

    ok, msg, visit_id = _complete_attendance_record(
        schedule=schedule,
        att=att,
        completed_by=u["full_name"],
        attending_provider=attending_provider,
        bp=bp,
        temperature=temperature,
        weight_kg=weight_kg,
        diagnosis=diagnosis,
        treatment=treatment,
        disposition=disposition,
        follow_up_date=follow_up_date,
        referral_details=referral_details,
        confirm_urgent_discharge=bool(confirm_urgent_discharge),
    )
    if not ok:
        if att.get("status") == "Done" or schedule.get("status") != "Active":
            flash(request, msg, "error")
            return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)
        return _render_queue_with_modal_error(msg)

    audit_note = f"Completed check-up for schedule #{sid} ({schedule['service'][:80]})"
    if confirm_urgent_discharge and disposition.strip() == "Treated & Discharged":
        audit_note += " [Urgent vital discharge confirmed]"
    log_audit(u, "checkup_completed", "visit", visit_id, audit_note)
    if send_summary_email:
        p = query("SELECT full_name, email FROM patients WHERE id = %s", (att["patient_id"],), one=True)
        if p:
            ok_em, target_em = _can_queue_email(p.get("email"))
            if ok_em:
                prov = (clean_name(attending_provider) or schedule["doctor"])[:100]
                fup_clean = parse_date_obj(follow_up_date)
                background_tasks.add_task(
                    _send_checkup_summary_email_background,
                    p["full_name"],
                    target_em,
                    schedule["service"],
                    date.today().isoformat(),
                    prov,
                    disposition.strip(),
                    fup_clean.isoformat() if fup_clean else None,
                    diagnosis.strip()[:2000],
                    treatment.strip()[:2000] or None,
                    bool(include_clinical_details),
                )
                msg = f"{msg} Digital summary email queued to {target_em}."
    flash(request, msg, "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.get("/schedules/{sid}/queue/{att_id}/slip", response_class=HTMLResponse, include_in_schema=False)
def schedule_queue_slip(request: Request, sid: int, att_id: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not _is_valid_id(sid) or not _is_valid_id(att_id):
        flash(request, "Completion slip not found.", "error")
        return RedirectResponse("/schedules", status_code=303)
    row = query(
        """
        SELECT sa.*, s.service, s.doctor, s.sched_date, s.sched_time, s.place,
               p.full_name, p.birthdate, p.sex, p.address, p.contact, p.priority_group, p.allergies,
               v.visit_date, v.attending_provider, v.bp, v.temperature, v.weight_kg,
               v.diagnosis, v.treatment, v.disposition, v.referral_details, v.follow_up_date
        FROM schedule_attendance sa
        JOIN schedules s ON s.id = sa.schedule_id
        JOIN patients p ON p.id = sa.patient_id
        LEFT JOIN visits v ON v.id = sa.visit_id
        WHERE sa.id = %s AND sa.schedule_id = %s
        """,
        (att_id, sid),
        one=True,
    )
    if not row or row["status"] != "Done":
        flash(request, "Completion slip is only available once the check-up is marked as Done.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    return render(request, "checkup_slip.html", {"r": row, "sid": sid})


# ---------- Notices Module ----------
def _extract_purok_label(address: Optional[str]) -> str:
    if not address:
        return ""
    m = re.search(r"purok\s*(\d{1,2})", address, flags=re.IGNORECASE)
    return f"Purok {int(m.group(1))}" if m else ""


def _fetch_filtered_notices(
    sid: int,
    purok_filter: str = "",
    priority_filter: str = "",
) -> List[Dict[str, Any]]:
    raw_rows = query(
        """
        SELECT n.id, n.schedule_id, n.household_id, n.patient_id, n.received,
               n.email_sent, n.emailed_at, n.email_status, n.email_error,
               p.full_name AS patient_name, p.address AS patient_address,
               p.email AS patient_email, p.contact AS patient_contact,
               p.priority_group AS patient_priority, p.verification_status,
               h.household_no, h.head_name, h.address AS household_address
        FROM notices n
        LEFT JOIN patients p ON p.id = n.patient_id
        LEFT JOIN households h ON h.id = n.household_id
        WHERE n.schedule_id = %s
          AND (n.patient_id IS NULL OR p.verification_status = 'Verified')
        ORDER BY COALESCE(p.full_name, h.head_name) ASC, n.id ASC
        """,
        (sid,),
    )

    # Enrich household-only notices with any verified patient's email/priority if linked
    enriched: List[Dict[str, Any]] = []
    for r in raw_rows:
        display_name = r["patient_name"] or r["head_name"] or "Unnamed Resident"
        address = r["patient_address"] or r["household_address"] or "Brgy. Bayog"
        priority_group = r["patient_priority"] or "General"
        email_addr = (r["patient_email"] or "").strip()
        contact_no = (r["patient_contact"] or "").strip()
        household_no = r["household_no"] or ""

        if r["patient_id"] is None and r["household_id"]:
            linked = query(
                "SELECT email, contact, priority_group FROM patients "
                "WHERE household_id = %s AND verification_status = 'Verified' LIMIT 1",
                (r["household_id"],),
                one=True,
            )
            if linked:
                email_addr = email_addr or (linked.get("email") or "").strip()
                contact_no = contact_no or (linked.get("contact") or "").strip()
                priority_group = linked.get("priority_group") or priority_group

        purok_tag = _extract_purok_label(address)
        item = {
            "id": r["id"],
            "schedule_id": r["schedule_id"],
            "household_id": r["household_id"],
            "patient_id": r["patient_id"],
            "household_no": household_no,
            "recipient_name": display_name,
            "address": address,
            "purok_tag": purok_tag,
            "priority_group": priority_group,
            "email": email_addr,
            "contact": contact_no,
            "received": int(r["received"] or 0),
            "email_sent": int(r["email_sent"] or 0),
            "emailed_at": r["emailed_at"],
            "email_status": r["email_status"] or "Not Sent",
            "email_error": r["email_error"] or "",
        }

        if purok_filter and purok_filter != "ALL":
            wanted_purok = _extract_purok_label(purok_filter) or purok_filter
            if item["purok_tag"].lower() != wanted_purok.lower():
                continue
        if priority_filter and priority_filter != "ALL":
            if item["priority_group"] != priority_filter:
                continue
        enriched.append(item)

    return enriched


def _notices_redirect_url(sid: int, purok: str = "", priority_group: str = "") -> str:
    params: Dict[str, Any] = {"schedule": sid}
    if purok:
        params["purok"] = purok
    if priority_group:
        params["priority_group"] = priority_group
    return "/notices?" + urlencode(params)


@app.get("/notices", response_class=HTMLResponse, include_in_schema=False)
def notices_get(
    request: Request,
    schedule: str = Query(""),
    purok: str = Query(""),
    priority_group: str = Query(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    sid = safe_int(schedule, 0)
    sched = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    all_schedules = query("SELECT id, service, sched_date, status FROM schedules ORDER BY sched_date DESC")
    rows = _fetch_filtered_notices(sid, purok, priority_group) if sched else []
    received = sum(1 for r in rows if r["received"])
    eligible_count = sum(1 for r in rows if r["email"])
    queued_count = sum(1 for r in rows if r["email_status"] == "Queued")
    sent_count = sum(1 for r in rows if r["email_status"] == "Sent")
    failed_count = sum(1 for r in rows if r["email_status"] == "Failed")
    not_sent_count = sum(1 for r in rows if r["email_status"] not in ("Queued", "Sent", "Failed"))

    return render(
        request,
        "notices.html",
        {
            "error": "",
            "sid": sid if sched else 0,
            "schedule": sched,
            "all_schedules": all_schedules,
            "rows": rows,
            "received": received,
            "eligible_count": eligible_count,
            "queued_count": queued_count,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "not_sent_count": not_sent_count,
            "purok_filter": purok,
            "priority_filter": priority_group,
            "email_configured": bool(_gmail_credentials()[0] and _gmail_credentials()[1]),
        },
        active_page="notices",
    )


@app.post("/notices", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def notices_post(
    request: Request,
    action: str = Form(""),
    schedule_id: str = Form("0"),
    notice_id: str = Form("0"),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    sid = safe_int(schedule_id, 0)
    nid = safe_int(notice_id, 0)
    sched = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if action == "prepare":
        if not sched or sched["status"] != "Active":
            flash(request, "Please choose an Active schedule.", "error")
            return RedirectResponse(_notices_redirect_url(sid, purok, priority_group) if _is_valid_id(sid) else "/notices", status_code=303)

        # 1. Add notices for all Verified patients not yet present on this schedule
        verified_patients = query(
            "SELECT id, household_id FROM patients WHERE verification_status = 'Verified'"
        )
        existing_pids = {
            r["patient_id"]
            for r in query(
                "SELECT patient_id FROM notices WHERE schedule_id = %s AND patient_id IS NOT NULL",
                (sid,),
            )
        }
        existing_hids = {
            r["household_id"]
            for r in query(
                "SELECT household_id FROM notices WHERE schedule_id = %s AND household_id IS NOT NULL",
                (sid,),
            )
        }
        added = 0
        for p in verified_patients:
            if p["id"] in existing_pids:
                continue
            # Avoid violating UNIQUE(schedule_id, household_id) if that household already has a notice
            hid_to_use = p["household_id"] if (p["household_id"] and p["household_id"] not in existing_hids) else None
            rc = run(
                insert_ignore_sql(
                    "notices (schedule_id, household_id, patient_id)",
                    "VALUES (%s, %s, %s)",
                ),
                (sid, hid_to_use, p["id"]),
            )
            if rc:
                if hid_to_use:
                    existing_hids.add(hid_to_use)
                existing_pids.add(p["id"])
                added += 1

        # 2. Keep legacy household notices intact / ensure any unlinked households also have notices
        households = query("SELECT id FROM households")
        for h in households:
            if h["id"] not in existing_hids:
                rc = run(
                    insert_ignore_sql(
                        "notices (schedule_id, household_id)", "VALUES (%s, %s)"
                    ),
                    (sid, h["id"]),
                )
                if rc:
                    existing_hids.add(h["id"])
                    added += 1

        flash(
            request,
            f"Notices prepared for verified residents & households ({added} new notice(s) added).",
            "msg",
        )
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)

    elif action == "toggle":
        if _is_valid_id(sid) and _is_valid_id(nid):
            run(
                "UPDATE notices SET received = 1 - received WHERE id = %s AND schedule_id = %s",
                (nid, sid),
            )
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group) if _is_valid_id(sid) else "/notices", status_code=303)

    return RedirectResponse(_notices_redirect_url(sid, purok, priority_group) if _is_valid_id(sid) else "/notices", status_code=303)


def _filter_sendable_notice_ids(
    schedule_id: int, notice_ids: List[int], allow_resend: bool = False
) -> Tuple[List[int], int]:
    """
    Validate notice IDs belong to schedule_id and prevent duplicate email spam by skipping
    notices already in 'Queued' or 'Sent' status (unless allow_resend=True for 'Sent').
    Returns (sendable_ids, skipped_already_sent_or_queued).
    """
    sendable: List[int] = []
    skipped_dup = 0
    for nid in notice_ids:
        if not _is_valid_id(nid):
            continue
        row = query(
            "SELECT id, email_status FROM notices WHERE id = %s AND schedule_id = %s",
            (nid, schedule_id),
            one=True,
        )
        if not row:
            continue
        st = (row.get("email_status") or "Not Sent").strip()
        if st == "Queued":
            skipped_dup += 1
            continue
        if st == "Sent" and not allow_resend:
            skipped_dup += 1
            continue
        sendable.append(nid)
    return sendable, skipped_dup


def _mark_notices_queued(schedule_id: int, notice_ids: List[int]) -> None:
    for nid in notice_ids:
        run(
            "UPDATE notices SET email_status = 'Queued', email_error = NULL "
            "WHERE id = %s AND schedule_id = %s",
            (nid, schedule_id),
        )


@app.post("/notices/email-selected", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def notices_email_selected(
    request: Request,
    background_tasks: BackgroundTasks,
    schedule_id: str = Form("0"),
    notice_ids: List[str] = Form(default=[]),
    resend: str = Form(""),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    sid = safe_int(schedule_id, 0)
    parsed_ids = [safe_int(x, 0) for x in notice_ids]
    unique_ids = list(dict.fromkeys(x for x in parsed_ids if _is_valid_id(x)))
    sched = query("SELECT id, status FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not sched:
        flash(request, "Please select a valid schedule first.", "error")
        return RedirectResponse("/notices", status_code=303)
    if sched["status"] != "Active":
        flash(request, "Cannot send emails for a Cancelled schedule.", "error")
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)
    if not unique_ids:
        flash(request, "Please select at least one notice to email.", "error")
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)

    allow_resend = resend.strip().lower() in ("1", "true", "yes")
    sendable_ids, skipped_dup = _filter_sendable_notice_ids(sid, unique_ids, allow_resend=allow_resend)
    if not sendable_ids:
        msg = (
            f"Skipped {skipped_dup} notice(s) already Queued or Sent to prevent duplicate email spam."
            if skipped_dup
            else "No valid notices found to email for this schedule."
        )
        flash(request, msg, "msg" if skipped_dup else "error")
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)

    _mark_notices_queued(sid, sendable_ids)
    background_tasks.add_task(_send_notice_emails_background, sid, sendable_ids)
    extra = f" ({skipped_dup} already Sent/Queued skipped.)" if skipped_dup else ""
    flash(
        request,
        f"Queued {len(sendable_ids)} notice email(s) — status is Queued until SMTP delivery finishes.{extra} Click Refresh Status in a few seconds to confirm Sent or Failed.",
        "msg",
    )
    return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)


@app.post("/notices/email-unsent", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def notices_email_unsent(
    request: Request,
    background_tasks: BackgroundTasks,
    schedule_id: str = Form("0"),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    sid = safe_int(schedule_id, 0)
    sched = query("SELECT id, status FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not sched:
        flash(request, "Please select a schedule first.", "error")
        return RedirectResponse("/notices", status_code=303)
    if sched["status"] != "Active":
        flash(request, "Cannot send emails for a Cancelled schedule.", "error")
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)

    filtered = _fetch_filtered_notices(sid, purok, priority_group)
    unsent_ids = [r["id"] for r in filtered if r["email_status"] not in ("Sent", "Queued")]
    if not unsent_ids:
        flash(request, "All notices in the current filter have already been sent or queued.", "msg")
        return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)

    _mark_notices_queued(sid, unsent_ids)
    background_tasks.add_task(_send_notice_emails_background, sid, unsent_ids)
    flash(
        request,
        f"Queued {len(unsent_ids)} unsent notice email(s) — status is Queued until SMTP delivery finishes. Click Refresh Status in a few seconds to confirm Sent or Failed.",
        "msg",
    )
    return RedirectResponse(_notices_redirect_url(sid, purok, priority_group), status_code=303)


@app.get("/notices/print/{sid}", response_class=HTMLResponse, include_in_schema=False)
def notice_print(
    request: Request,
    sid: int,
    ids: str = Query(""),
    purok: str = Query(""),
    priority_group: str = Query(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if _is_valid_id(sid) else None
    if not schedule:
        return render(
            request,
            "notice_print.html",
            {"schedule": None, "rows": [], "sid": sid},
            status_code=404,
        )
    rows = _fetch_filtered_notices(sid, purok, priority_group)

    if ids.strip():
        selected_set = {int(x) for x in ids.split(",") if x.strip().isdigit()}
        if selected_set:
            rows = [r for r in rows if r["id"] in selected_set]

    return render(
        request,
        "notice_print.html",
        {"schedule": schedule, "rows": rows, "sid": sid},
    )


# ---------- Import / Export ----------
def read_csv_file(data: bytes) -> List[List[str]]:
    if b"\x00" in data:
        raise ValueError("Binary / NUL bytes detected in CSV upload.")
    text = data.decode("utf-8-sig", errors="replace")
    rows: List[List[str]] = []
    for i, r in enumerate(csv.reader(io.StringIO(text))):
        if i >= MAX_IMPORT_ROWS + 1:
            break
        rows.append([c.strip() for c in r])
    return rows


def read_xlsx_file(data: bytes) -> List[List[str]]:
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        if not wb.worksheets:
            return []
        ws = wb.worksheets[0]
        rows = []
        for i, r in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_IMPORT_ROWS + 1:
                break
            out = []
            for v in r:
                if v is None:
                    out.append("")
                elif hasattr(v, "strftime"):
                    out.append(v.strftime("%Y-%m-%d"))
                elif isinstance(v, float) and v.is_integer():
                    out.append(str(int(v)))
                else:
                    out.append(str(v).strip())
            rows.append(out)
        return rows
    finally:
        wb.close()


def normalize_date(v: str) -> str:
    v = v.strip()
    if not v:
        return ""
    if v.replace(".", "", 1).isdigit():
        try:
            serial = float(v)
            if 1 <= serial <= 60000:
                return (datetime(1899, 12, 30) + timedelta(days=int(serial))).strftime("%Y-%m-%d")
        except (ValueError, OverflowError):
            return ""
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


def _normalize_import_sex(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val in ("m", "male"):
        return "Male"
    if val in ("f", "female"):
        return "Female"
    return ""


@app.get("/import", response_class=HTMLResponse, include_in_schema=False)
def import_get(request: Request):
    u, resp = require_html_admin(request)
    if resp:
        return resp
    return render(request, "import.html", {"error": "", "result": None}, active_page="import")


@app.post("/import", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
async def import_post(
    request: Request,
    type: str = Form(""),
    file: Optional[UploadFile] = File(None),
):
    u, resp = require_html_admin(request)
    if resp:
        return resp

    error, result = "", None
    kind = type.strip()
    data = await file.read() if (file and file.filename) else b""

    if kind not in ("households", "patients"):
        error = "Please choose what to import."
    elif not data:
        error = "Please choose a file."
    elif len(data) > 2 * 1024 * 1024:
        error = "The file is too big. Maximum is 2 MB."
    else:
        ext = Path(file.filename or "").suffix.lower()
        rows = None
        try:
            if ext == ".csv":
                rows = read_csv_file(data)
            elif ext == ".xlsx":
                rows = read_xlsx_file(data)
            else:
                error = "Only .csv or .xlsx files are allowed."
        except Exception:
            rows = None

        if not error and not rows:
            error = "Could not read the file, or the file is empty."
        if not error and rows:
            header = [h.strip().lower().replace(" ", "_") for h in rows[0]]
            required = (
                ["household_no", "head_name", "address"]
                if kind == "households"
                else ["full_name", "birthdate", "sex", "address"]
            )
            missing = [c for c in required if c not in header]
            if missing:
                error = "The first row is missing these column names: " + ", ".join(missing)

        if not error and rows:
            idx = {h: i for i, h in enumerate(header)}
            get_col = lambda r, name: r[idx[name]].replace("\x00", "").strip() if name in idx and idx[name] < len(r) else ""
            imported = dups = incomplete = 0
            problems = []
            for i, row in enumerate(rows[1:], start=2):
                try:
                    if kind == "households":
                        no = get_col(row, "household_no").upper()[:30]
                        head = clean_name(get_col(row, "head_name"))[:100]
                        addr = normalize_purok_address(get_col(row, "address"))[:150]
                        if not (no or head or addr):
                            continue
                        if not (no and len(no) >= 2 and head and addr):
                            incomplete += 1
                            problems.append(f"Row {i}: incomplete (household_no, head_name, and address are required).")
                            continue
                        if not is_valid_person_name(head):
                            incomplete += 1
                            problems.append(f"Row {i}: invalid head_name '{head}' (must contain at least 2 letters and valid name characters).")
                            continue
                        if addr not in PUROK_OPTIONS:
                            incomplete += 1
                            problems.append(f"Row {i}: invalid address '{addr}' (must be Purok 1–10, Brgy. Bayog).")
                            continue
                        if query("SELECT id FROM households WHERE LOWER(household_no) = LOWER(%s)", (no,), one=True):
                            dups += 1
                            problems.append(f"Row {i}: duplicate household number {no} (skipped).")
                            continue
                        insert(
                            "INSERT INTO households (household_no, head_name, address) VALUES (%s, %s, %s)",
                            (no, head, addr),
                        )
                        imported += 1
                    else:
                        name = clean_name(get_col(row, "full_name"))[:100]
                        bd_raw = get_col(row, "birthdate")
                        sex = _normalize_import_sex(get_col(row, "sex"))
                        contact_raw = get_col(row, "contact")[:30]
                        contact = normalize_ph_mobile(contact_raw) if contact_raw else None
                        addr = normalize_purok_address(get_col(row, "address"))[:150]
                        hno = get_col(row, "household_no").upper()
                        email_raw = get_col(row, "email")[:100]
                        email_val = email_raw or None
                        pg_val = get_col(row, "priority_group") or "General"
                        if pg_val not in PRIORITY_GROUPS:
                            pg_val = "General"
                        allergies_val, allergy_err = validate_allergies(get_col(row, "allergies"))
                        if allergy_err:
                            problems.append(f"Row {i}: invalid allergies value was cleared (patient still imported): {allergy_err}")
                            allergies_val = None

                        if not (name or bd_raw or sex or addr or contact_raw):
                            continue
                        bd = normalize_date(bd_raw)
                        bd_obj = parse_date_obj(bd)
                        if (
                            not name
                            or not bd_obj
                            or bd_obj > date.today()
                            or bd_obj < date(1900, 1, 1)
                            or sex not in ("Male", "Female")
                            or not addr
                        ):
                            incomplete += 1
                            problems.append(f"Row {i}: incomplete or invalid (needs name, valid past birthdate, Male/Female, and Purok 1–10 address).")
                            continue
                        if not is_valid_person_name(name):
                            incomplete += 1
                            problems.append(f"Row {i}: invalid full_name '{name}' (must contain at least 2 letters and valid name characters).")
                            continue
                        if addr not in PUROK_OPTIONS:
                            incomplete += 1
                            problems.append(f"Row {i}: address '{addr}' must be between Purok 1 and Purok 10, Brgy. Bayog.")
                            continue
                        pg_err = validate_clinical_priority(bd_obj, sex, pg_val)
                        if pg_err:
                            problems.append(f"Row {i}: '{name}' priority group '{pg_val}' failed clinical check ({pg_err}) — reset to General.")
                            pg_val = "General"
                        if contact_raw and not contact:
                            problems.append(f"Row {i}: invalid PH mobile number '{contact_raw}' was cleared (patient still imported).")
                        if email_val and not is_valid_email(email_val):
                            problems.append(f"Row {i}: invalid email '{email_val}' was cleared (patient still imported).")
                            email_val = None
                        hid = None
                        if hno:
                            h = query("SELECT id FROM households WHERE LOWER(household_no) = LOWER(%s)", (hno,), one=True)
                            if not h:
                                incomplete += 1
                                problems.append(f"Row {i}: household number {hno} not found.")
                                continue
                            hid = h["id"]
                        if query(
                            "SELECT id FROM patients WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s",
                            (name, bd),
                            one=True,
                        ):
                            dups += 1
                            problems.append(f"Row {i}: {name} is already recorded (skipped).")
                            continue
                        insert(
                            """
                            INSERT INTO patients
                            (household_id, full_name, birthdate, sex, contact, address, email,
                             verification_status, priority_group, allergies)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, 'Verified', %s, %s)
                            """,
                            (hid, name, bd, sex, contact, addr, email_val, pg_val, allergies_val),
                        )
                        imported += 1
                except Exception:
                    incomplete += 1
                    problems.append(f"Row {i}: could not be saved.")
            result = dict(imported=imported, duplicates=dups, incomplete=incomplete, problems=problems)
            log_audit(
                u,
                "csv_import",
                "import",
                None,
                f"Imported {imported} {kind} row(s) ({dups} duplicates, {incomplete} errors)",
            )

    return render(
        request,
        "import.html",
        {"error": error, "result": result},
        active_page="import",
        status_code=400 if error else 200,
    )


def _csv_safe(v: Any) -> str:
    s = "" if v is None else str(v)
    if not s:
        return s
    stripped = s.lstrip(" \t\r\n")
    if s[0] in "=+-@\t\r\n" or (stripped and stripped[0] in "=+-@"):
        return "'" + s
    return s


@app.get("/import/template/{kind}", include_in_schema=False)
def import_template_csv(request: Request, kind: str):
    u, resp = require_html_admin(request)
    if resp:
        return resp
    if kind == "households":
        rows = [
            ["household_no", "head_name", "address"],
            ["H-101", "Dela Cruz, Roberto", "Purok 1, Brgy. Bayog"],
            ["H-102", "Villanueva, Clara", "Purok 4, Brgy. Bayog"],
        ]
    elif kind == "patients":
        rows = [
            ["full_name", "birthdate", "sex", "address", "contact", "email", "priority_group", "allergies", "household_no"],
            ["Dela Cruz, Roberto", "1960-04-15", "Male", "Purok 1, Brgy. Bayog", "09171234567", "roberto@gmail.com", "Senior Citizen", "None", ""],
            ["Villanueva, Clara", "1994-09-22", "Female", "Purok 4, Brgy. Bayog", "09187654321", "clara@gmail.com", "Pregnant", "Penicillin", ""],
        ]
    else:
        return Response("Unknown template type.", status_code=400)
    out = io.StringIO()
    w = csv.writer(out)
    for row in rows:
        w.writerow(row)
    return Response(
        "\ufeff" + out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sample_{kind}_template.csv"'},
    )


@app.get("/export/{kind}", include_in_schema=False)
def export_csv(request: Request, kind: str):
    u, resp = require_html_admin(request)
    if resp:
        return resp
    if kind == "monthly-summary":
        today = date.today()
        m_start, m_end = _month_bounds(today)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["Barangay Bayog Health Center - Automated Monthly Clinical Summary"])
        w.writerow(["Period", f"{m_start} to {m_end}", "Generated", now_str()])
        w.writerow([])
        w.writerow(["Metric", "Count"])
        stats = _get_dashboard_stats()
        w.writerow(["Visits Today", stats["visits_today"]])
        w.writerow(["Visits This Month", stats["visits_month"]])
        w.writerow(["Verified Patients", stats["patients"]])
        w.writerow(["Pending Online Registrations", stats["pending_verifications"]])
        w.writerow(["Completed Scheduled Check-Ups (Done)", stats["completed_checkups"]])
        w.writerow(["Registered Households", stats["households"]])
        w.writerow(["Upcoming Active Services", stats["upcoming"]])
        w.writerow([])
        w.writerow(["Monthly Visits by Disposition", "Count"])
        disp_rows = query(
            "SELECT COALESCE(disposition, 'Treated & Discharged') AS disp, COUNT(*) AS n "
            "FROM visits WHERE visit_date >= %s AND visit_date <= %s GROUP BY disp ORDER BY n DESC",
            (m_start, m_end),
        )
        for dr in disp_rows:
            w.writerow([_csv_safe(dr["disp"]), dr["n"]])
        w.writerow([])
        w.writerow(["Verified Patients by Priority Group", "Count"])
        pg_rows = query(
            "SELECT COALESCE(priority_group, 'General') AS pg, COUNT(*) AS n "
            "FROM patients WHERE verification_status = 'Verified' GROUP BY pg ORDER BY n DESC"
        )
        for pr in pg_rows:
            w.writerow([_csv_safe(pr["pg"]), pr["n"]])
        return Response(
            "\ufeff" + out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="monthly_summary_{today.strftime("%Y-%m")}.csv"'},
        )

    sets = {
        "patients": (
            [
                "full_name",
                "birthdate",
                "sex",
                "address",
                "contact",
                "email",
                "priority_group",
                "allergies",
                "verification_status",
                "household_no",
            ],
            "SELECT p.full_name, p.birthdate, p.sex, p.address, p.contact, p.email, "
            "p.priority_group, p.allergies, p.verification_status, h.household_no "
            "FROM patients p LEFT JOIN households h ON h.id = p.household_id ORDER BY p.full_name",
        ),
        "households": (
            ["household_no", "head_name", "address"],
            "SELECT household_no, head_name, address FROM households ORDER BY household_no",
        ),
        "visits": (
            [
                "patient",
                "visit_date",
                "reason",
                "attending_provider",
                "bp",
                "temperature",
                "weight_kg",
                "diagnosis",
                "treatment",
                "disposition",
                "referral_details",
                "follow_up_date",
            ],
            "SELECT p.full_name, v.visit_date, v.reason, v.attending_provider, v.bp, "
            "v.temperature, v.weight_kg, v.diagnosis, v.treatment, v.disposition, v.referral_details, v.follow_up_date "
            "FROM visits v JOIN patients p ON p.id = v.patient_id ORDER BY v.visit_date DESC, v.id DESC",
        ),
    }
    if kind not in sets:
        return Response("Please choose what to export.", status_code=400)
    head, sql = sets[kind]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(head)
    for r in query(sql):
        w.writerow([_csv_safe(v) for v in r.values()])
    return Response(
        "\ufeff" + out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{kind}_{date.today()}.csv"'},
    )


# ---------- Change Password ----------
@app.get("/change-password", response_class=HTMLResponse, include_in_schema=False)
def change_password_get(request: Request):
    u, resp = require_html_user(request)
    if resp:
        return resp
    return render(request, "change_password.html", {"error": ""}, active_page="change_password")


@app.post("/change-password", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)], include_in_schema=False)
def change_password_post(
    request: Request,
    current: str = Form(""),
    new: str = Form(""),
    confirm: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    user = query("SELECT password FROM users WHERE id = %s", (u["id"],), one=True)
    error = ""
    if not user or not check_password(current, user["password"]):
        error = "Your current password is wrong."
    elif len(new) < 8:
        error = "The new password must be at least 8 characters."
    elif not _password_within_bcrypt_limit(new):
        error = "The new password must be 72 characters/bytes or fewer."
    elif new != confirm:
        error = "The new password and the confirmation do not match."
    else:
        run("UPDATE users SET password = %s WHERE id = %s", (make_password(new), u["id"]))
        flash(request, "Password changed.", "msg")
        return RedirectResponse("/change-password", status_code=303)
    return render(request, "change_password.html", {"error": error}, active_page="change_password", status_code=400)


# ---------- Admin: Manage Staff ----------
@app.get("/admin/staff", response_class=HTMLResponse, include_in_schema=False)
def manage_staff_get(request: Request, q: str = Query("")):
    u, resp = require_html_admin(request)
    if resp:
        return resp

    q_clean = q.strip()
    if q_clean:
        like_q = f"%{q_clean}%"
        active_staff = query(
            "SELECT id, full_name, username, email, phone, role, status FROM users "
            "WHERE LOWER(status) = 'active' "
            "AND (full_name LIKE %s OR username LIKE %s OR email LIKE %s OR phone LIKE %s) "
            "ORDER BY role DESC, full_name",
            (like_q, like_q, like_q, like_q),
        )
        archived_staff = query(
            "SELECT id, full_name, username, email, phone, role, status, archived_at FROM users "
            "WHERE LOWER(status) != 'active' "
            "AND (full_name LIKE %s OR username LIKE %s OR email LIKE %s OR phone LIKE %s) "
            "ORDER BY archived_at DESC, full_name",
            (like_q, like_q, like_q, like_q),
        )
    else:
        active_staff = query(
            "SELECT id, full_name, username, email, phone, role, status FROM users "
            "WHERE LOWER(status) = 'active' ORDER BY role DESC, full_name"
        )
        archived_staff = query(
            "SELECT id, full_name, username, email, phone, role, status, archived_at FROM users "
            "WHERE LOWER(status) != 'active' ORDER BY archived_at DESC, full_name"
        )
    codes = query("SELECT id, code, role, is_used, used_by, created_at FROM staff_codes ORDER BY created_at DESC LIMIT 20")
    audit_logs = query(
        "SELECT id, user_id, username, action, target_type, target_id, details, created_at "
        "FROM audit_logs ORDER BY id DESC LIMIT 30"
    )
    for s in active_staff:
        s["role"] = normalize_role(s.get("role"))
    for s in archived_staff:
        s["role"] = normalize_role(s.get("role"))
    for c in codes:
        c["role"] = normalize_role(c.get("role"))
    return render(
        request,
        "manage_staff.html",
        {
            "active_staff": active_staff,
            "archived_staff": archived_staff,
            "q": q_clean,
            "codes": codes,
            "audit_logs": audit_logs,
        },
        active_page="manage_staff",
    )


@app.post("/admin/staff", dependencies=[Depends(verify_csrf)], include_in_schema=False)
def manage_staff_post(
    request: Request,
    action: str = Form(""),
    user_id: str = Form("0"),
    role: str = Form("BHW"),
):
    u, resp = require_html_admin(request)
    if resp:
        return resp

    uid = safe_int(user_id, 0)
    if action == "generate_code":
        code_role = normalize_role(role)
        new_code = "BYG-" + secrets.token_hex(3).upper()
        cid = insert("INSERT INTO staff_codes (code, role) VALUES (%s, %s)", (new_code, code_role))
        log_audit(u, "staff_code_generated", "staff_code", cid, f"Generated {code_role} signup code")
        flash(request, f"New one-time {code_role} Staff Code generated: {new_code}", "msg")
        return RedirectResponse("/admin/staff", status_code=303)

    target = query("SELECT id, full_name, role, status FROM users WHERE id = %s", (uid,), one=True) if _is_valid_id(uid) else None
    if not target:
        flash(request, "Target staff account not found.", "error")
        return RedirectResponse("/admin/staff", status_code=303)

    is_target_admin = is_admin_role(target.get("role"))
    is_target_active = (target.get("status") or "").strip().lower() == "active"

    if uid == u["id"] and action in ("deactivate", "delete", "change_role"):
        flash(request, "You cannot change the role of, deactivate, or delete your own Admin account.", "error")
    elif action == "change_role":
        new_role = normalize_role(role)
        if is_target_admin and is_target_active and new_role != "Admin" and _count_active_admins() <= 1:
            flash(request, "Cannot demote the last active Admin account.", "error")
        else:
            run("UPDATE users SET role = %s WHERE id = %s", (new_role, uid))
            log_audit(u, "staff_role_changed", "staff", uid, f"Changed '{target['full_name']}' role to {new_role}")
            flash(request, f"Updated role for '{target['full_name']}' to {new_role}.", "msg")
    elif action == "deactivate":
        if is_target_admin and is_target_active and _count_active_admins() <= 1:
            flash(request, "Cannot deactivate the last active Admin account.", "error")
        else:
            run(
                "UPDATE users SET status = 'Inactive', archived_at = %s WHERE id = %s",
                (now_str(), uid),
            )
            log_audit(u, "staff_deactivated", "staff", uid, f"Deactivated '{target['full_name']}'")
            flash(request, f"Staff account '{target['full_name']}' moved to Deactivated Archive.", "msg")
    elif action == "reactivate":
        run("UPDATE users SET status = 'Active', archived_at = NULL WHERE id = %s", (uid,))
        log_audit(u, "staff_reactivated", "staff", uid, f"Reactivated '{target['full_name']}'")
        flash(request, f"Staff account '{target['full_name']}' reactivated! They can now sign in again.", "msg")
    elif action == "delete":
        if is_target_active:
            flash(request, "Active accounts must be deactivated before permanent deletion.", "error")
        elif is_target_admin and _count_active_admins() <= 1:
            flash(request, "Cannot delete the last Admin account.", "error")
        else:
            run("DELETE FROM users WHERE id = %s AND LOWER(status) != 'active'", (uid,))
            log_audit(u, "staff_deleted", "staff", uid, f"Permanently deleted archived staff '{target['full_name']}'")
            flash(request, f"Archived staff account '{target['full_name']}' permanently deleted.", "msg")
    return RedirectResponse("/admin/staff", status_code=303)


# ==============================================================================
# Swagger UI (/docs) JSON API Endpoints
# ==============================================================================
@app.get(
    "/api/public/schedules",
    tags=["Public Registration"],
    summary="List upcoming active community health services",
)
def api_public_schedules():
    rows = _upcoming_active_schedules()
    return [
        {
            "id": r["id"],
            "service": r["service"],
            "doctor": r["doctor"],
            "sched_date": str(r["sched_date"]),
            "sched_time": t12(r["sched_time"]),
            "place": r["place"],
        }
        for r in rows
    ]


@app.post(
    "/api/public/register",
    status_code=status.HTTP_201_CREATED,
    tags=["Public Registration"],
    summary="Public resident online self-registration",
)
def api_public_register(
    request: Request,
    payload: PublicResidentRegisterRequest,
    background_tasks: BackgroundTasks,
):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "public_register", ip, max_requests=5, window_seconds=600
    )
    if limited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many registration submissions. Please try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )

    pref_sched_row = None
    if payload.preferred_schedule_id is not None:
        pref_sched_row = query(
            "SELECT id, service, sched_date, sched_time, place FROM schedules "
            "WHERE id = %s AND status = 'Active' AND sched_date >= %s",
            (payload.preferred_schedule_id, date.today().isoformat()),
            one=True,
        )
        if not pref_sched_row:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Selected preferred_schedule_id is not an active upcoming schedule.",
            )

    dup = query(
        "SELECT id FROM patients "
        "WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
        (payload.full_name, payload.birthdate.isoformat()),
        one=True,
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "We could not complete this registration online because a record matching these details may already exist. "
                "Please use Resident Status Lookup or contact Barangay Bayog Health Center for assistance."
            ),
        )

    pid = insert(
        """
        INSERT INTO patients
        (household_id, full_name, birthdate, sex, contact, address, email,
         verification_status, priority_group, allergies, preferred_schedule_id)
        VALUES (NULL, %s, %s, %s, %s, %s, %s, 'Pending', %s, %s, %s)
        """,
        (
            payload.full_name,
            payload.birthdate.isoformat(),
            payload.sex,
            payload.contact,
            payload.purok,
            payload.email,
            payload.priority_group,
            payload.allergies,
            pref_sched_row["id"] if pref_sched_row else None,
        ),
    )
    ok_em, target_em = _can_queue_email(payload.email)
    if ok_em:
        background_tasks.add_task(
            _send_registration_received_email_background,
            payload.full_name,
            target_em,
            pref_sched_row,
        )
    return {
        "id": pid,
        "full_name": payload.full_name,
        "birthdate": payload.birthdate.isoformat(),
        "address": payload.purok,
        "priority_group": payload.priority_group,
        "preferred_schedule_id": pref_sched_row["id"] if pref_sched_row else None,
        "verification_status": "Pending",
        "message": "Registration submitted and awaiting Barangay Bayog Health Center staff verification.",
    }


@app.post(
    "/api/public/status",
    tags=["Public Registration"],
    summary="Check resident registration status (3-factor public lookup)",
)
def api_public_status(request: Request, payload: PublicStatusLookupRequest):
    ip = _client_ip(request)
    limited, retry_after = _rate_limiter.check_and_record(
        "status_lookup", ip, max_requests=15, window_seconds=600
    )
    if limited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many status checks. Please try again in {retry_after} seconds.",
            headers={"Retry-After": str(retry_after)},
        )
    res = _lookup_resident_status(payload.full_name, payload.birthdate, payload.verifier)
    if not res:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No matching registration found for the provided details.",
        )
    return res


@app.get(
    "/api/dashboard/summary",
    tags=["Dashboard"],
    summary="Get live health center summary statistics, daily/monthly summaries, and upcoming follow-ups",
)
def api_dashboard_summary(
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    return {
        "date": date.today().isoformat(),
        "stats": _get_dashboard_stats(),
        "summaries": _build_automated_summaries(),
        "followups": _get_upcoming_followups(days_back=7, days_ahead=7),
    }


@app.post(
    "/api/visits/{visit_id}/remind-followup",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Patients"],
    summary="Queue a follow-up reminder email for a scheduled clinical follow-up visit",
)
def api_remind_followup(
    background_tasks: BackgroundTasks,
    visit_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    row = query(
        """
        SELECT v.id, v.reason, v.attending_provider, v.follow_up_date,
               p.full_name, p.email, p.verification_status
        FROM visits v
        JOIN patients p ON p.id = v.patient_id
        WHERE v.id = %s
        """,
        (visit_id,),
        one=True,
    )
    if not row or not row.get("follow_up_date"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Follow-up visit not found.")
    if row.get("verification_status") != "Verified":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Patient must be Verified.")
    ok_em, info = _can_queue_email(row.get("email"))
    if not ok_em:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot send reminder: {info}.")
    background_tasks.add_task(
        _send_followup_reminder_email_background,
        row["full_name"],
        info,
        str(row["follow_up_date"]),
        row["reason"],
        row.get("attending_provider"),
    )
    reminded_at = now_str()
    run("UPDATE visits SET followup_reminded_at = %s WHERE id = %s", (reminded_at, visit_id))
    return {
        "visit_id": visit_id,
        "patient": row["full_name"],
        "email": info,
        "follow_up_date": str(row["follow_up_date"]),
        "followup_reminded_at": reminded_at,
        "message": "Follow-up reminder email queued.",
    }


@app.get(
    "/api/households",
    tags=["Households"],
    summary="List registered barangay households with verified member counts",
)
def api_list_households(
    search: str = Query(default="", description="Search by household_no, head_name, or purok"),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    rows = _households_with_counts(search)
    return [
        {
            "id": r["id"],
            "household_no": r["household_no"],
            "head_name": r["head_name"],
            "address": r["address"],
            "member_count": int(r["member_count"] or 0),
        }
        for r in rows
    ]


@app.post(
    "/api/households",
    status_code=status.HTTP_201_CREATED,
    tags=["Households"],
    summary="Register a new barangay household (prevents duplicate household_no)",
)
def api_create_household(
    payload: HouseholdCreateRequest,
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    dup = query(
        "SELECT id FROM households WHERE LOWER(household_no) = LOWER(%s) LIMIT 1",
        (payload.household_no,),
        one=True,
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Household number '{payload.household_no}' is already registered.",
        )
    hid = insert(
        "INSERT INTO households (household_no, head_name, address) VALUES (%s, %s, %s)",
        (payload.household_no, payload.head_name, payload.purok),
    )
    return {
        "id": hid,
        "household_no": payload.household_no,
        "head_name": payload.head_name,
        "address": payload.purok,
    }


@app.get(
    "/api/patients",
    tags=["Patients"],
    summary="List patients filtered by verification status and search query",
)
def api_list_patients(
    verification_status: Optional[str] = Query(default=None, description="Verified, Pending, or Rejected"),
    search: str = Query(default="", description="Search by name, purok, or email"),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    search_clean = search.strip()
    if verification_status and verification_status in ("Verified", "Pending", "Rejected"):
        rows = query(
            """
            SELECT id, household_id, full_name, birthdate, sex, contact, email, address,
                   priority_group, allergies, verification_status, rejection_reason
            FROM patients
            WHERE verification_status = %s
              AND (full_name LIKE %s OR COALESCE(address, '') LIKE %s OR COALESCE(email, '') LIKE %s)
            ORDER BY id DESC
            LIMIT 200
            """,
            (verification_status, f"%{search_clean}%", f"%{search_clean}%", f"%{search_clean}%"),
        )
    else:
        rows = query(
            """
            SELECT id, household_id, full_name, birthdate, sex, contact, email, address,
                   priority_group, allergies, verification_status, rejection_reason
            FROM patients
            WHERE full_name LIKE %s OR COALESCE(address, '') LIKE %s OR COALESCE(email, '') LIKE %s
            ORDER BY id DESC
            LIMIT 200
            """,
            (f"%{search_clean}%", f"%{search_clean}%", f"%{search_clean}%"),
        )
    return [
        {
            "id": r["id"],
            "household_id": r["household_id"],
            "full_name": r["full_name"],
            "birthdate": str(r["birthdate"]),
            "age": calc_age(r["birthdate"]),
            "age_label": age_label(r["birthdate"]),
            "sex": r["sex"],
            "contact": r["contact"],
            "email": r["email"],
            "address": r["address"],
            "priority_group": r["priority_group"],
            "allergies": r["allergies"],
            "verification_status": r["verification_status"],
            "rejection_reason": r["rejection_reason"],
        }
        for r in rows
    ]


@app.post(
    "/api/patients",
    status_code=status.HTTP_201_CREATED,
    tags=["Patients"],
    summary="Create a Verified patient record (staff/admin)",
)
def api_create_patient(
    payload: PatientCreateRequest,
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    if payload.household_id is not None:
        h = query("SELECT id FROM households WHERE id = %s", (payload.household_id,), one=True)
        if not h:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household not found.")

    dup = query(
        "SELECT id FROM patients WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
        (payload.full_name, payload.birthdate.isoformat()),
        one=True,
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Patient '{payload.full_name}' (born {payload.birthdate.isoformat()}) already exists.",
        )

    pid = insert(
        """
        INSERT INTO patients
        (household_id, full_name, birthdate, sex, contact, address, email,
         verification_status, priority_group, allergies)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'Verified', %s, %s)
        """,
        (
            payload.household_id,
            payload.full_name,
            payload.birthdate.isoformat(),
            payload.sex,
            payload.contact,
            payload.purok,
            payload.email,
            payload.priority_group,
            payload.allergies,
        ),
    )
    return {
        "id": pid,
        "full_name": payload.full_name,
        "birthdate": payload.birthdate.isoformat(),
        "address": payload.purok,
        "priority_group": payload.priority_group,
        "verification_status": "Verified",
    }


@app.get(
    "/api/patients/{patient_id}",
    tags=["Patients"],
    summary="Get patient clinical profile and full visit history",
)
def api_get_patient(
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    patient = query("SELECT * FROM patients WHERE id = %s", (patient_id,), one=True)
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")

    visits = query(
        """
        SELECT id, visit_date, reason, schedule_id, attending_provider,
               bp, temperature, weight_kg, diagnosis, treatment, disposition,
               referral_details, follow_up_date
        FROM visits WHERE patient_id = %s ORDER BY visit_date DESC, id DESC
        """,
        (patient_id,),
    )
    return {
        "id": patient["id"],
        "household_id": patient["household_id"],
        "full_name": patient["full_name"],
        "birthdate": str(patient["birthdate"]),
        "age": calc_age(patient["birthdate"]),
        "age_label": age_label(patient["birthdate"]),
        "sex": patient["sex"],
        "contact": patient["contact"],
        "email": patient["email"],
        "address": patient["address"],
        "priority_group": patient["priority_group"],
        "allergies": patient["allergies"],
        "allergy_state": allergy_state(patient["allergies"]),
        "verification_status": patient["verification_status"],
        "rejection_reason": patient["rejection_reason"],
        "visits": [
            {
                "id": v["id"],
                "visit_date": str(v["visit_date"]),
                "reason": v["reason"],
                "schedule_id": v["schedule_id"],
                "attending_provider": v["attending_provider"],
                "bp": v["bp"],
                "temperature": v["temperature"],
                "weight_kg": v["weight_kg"],
                "vital_review_flags": evaluate_vital_review_flags(v["bp"], v["temperature"]),
                "diagnosis": v["diagnosis"],
                "treatment": v["treatment"],
                "disposition": v["disposition"],
                "referral_details": v.get("referral_details"),
                "follow_up_date": str(v["follow_up_date"]) if v["follow_up_date"] else None,
            }
            for v in visits
        ],
    }


@app.put(
    "/api/patients/{patient_id}/verify",
    tags=["Patients"],
    summary="Approve or reject a pending resident registration (Admin only)",
)
def api_verify_patient(
    payload: PatientVerifyRequest,
    background_tasks: BackgroundTasks,
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_admin),
):
    patient = query(
        "SELECT id, full_name, email, verification_status, preferred_schedule_id FROM patients WHERE id = %s",
        (patient_id,),
        one=True,
    )
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")

    reason = payload.rejection_reason if payload.status == "Rejected" else None
    run(
        "UPDATE patients SET verification_status = %s, rejection_reason = %s WHERE id = %s",
        (payload.status, reason, patient_id),
    )
    log_audit(
        current_user,
        "patient_verified" if payload.status == "Verified" else "patient_rejected",
        "patient",
        patient_id,
        f"{payload.status} {patient['full_name']} via API",
    )
    notification_queued = False
    notification_note = None
    auto_queued_schedule = None
    if payload.status == "Rejected":
        notification_queued, notification_note = _queue_rejection_email(
            background_tasks, patient["full_name"], patient.get("email"), reason
        )
    elif payload.status == "Verified":
        auto_queued_schedule = _auto_queue_preferred_schedule(
            patient_id, patient.get("preferred_schedule_id")
        )
        notification_queued, notification_note = _queue_approval_email(
            background_tasks, patient["full_name"], patient.get("email"), auto_queued_schedule
        )
    return {
        "id": patient_id,
        "full_name": patient["full_name"],
        "verification_status": payload.status,
        "rejection_reason": reason,
        "verified_by": current_user["full_name"],
        "auto_queued_schedule": auto_queued_schedule,
        "notification_queued": notification_queued,
        "notification_note": notification_note,
    }


@app.put(
    "/api/patients/{patient_id}",
    tags=["Patients"],
    summary="Update patient demographic and clinical profile (Clinical staff only)",
)
def api_update_patient(
    payload: PatientUpdateRequest,
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_clinical),
):
    patient = query("SELECT * FROM patients WHERE id = %s", (patient_id,), one=True)
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    if payload.household_id is not None:
        h = query("SELECT id FROM households WHERE id = %s", (payload.household_id,), one=True)
        if not h:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household not found.")

    dup = query(
        "SELECT id FROM patients WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s AND id != %s LIMIT 1",
        (payload.full_name, payload.birthdate.isoformat(), patient_id),
        one=True,
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Another patient record already exists for '{payload.full_name}' (born {payload.birthdate.isoformat()}).",
        )

    earliest_visit = query("SELECT MIN(visit_date) AS min_vd FROM visits WHERE patient_id = %s", (patient_id,), one=True)
    min_vd = parse_date_obj(earliest_visit.get("min_vd")) if earliest_visit else None
    if min_vd and payload.birthdate > min_vd:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Birthdate cannot be later than an existing recorded visit ({min_vd.isoformat()}).",
        )

    run(
        """
        UPDATE patients
        SET household_id = %s, full_name = %s, birthdate = %s, sex = %s,
            contact = %s, address = %s, email = %s, priority_group = %s, allergies = %s
        WHERE id = %s
        """,
        (
            payload.household_id,
            payload.full_name,
            payload.birthdate.isoformat(),
            payload.sex,
            payload.contact,
            payload.purok,
            payload.email,
            payload.priority_group,
            payload.allergies,
            patient_id,
        ),
    )
    log_audit(
        current_user,
        "allergy_updated" if (patient.get("allergies") or "") != (payload.allergies or "") else "patient_profile_updated",
        "patient",
        patient_id,
        f"API updated profile for {payload.full_name}",
    )
    return {
        "id": patient_id,
        "full_name": payload.full_name,
        "birthdate": payload.birthdate.isoformat(),
        "sex": payload.sex,
        "address": payload.purok,
        "priority_group": payload.priority_group,
        "allergies": payload.allergies,
        "contact": payload.contact,
        "email": payload.email,
        "household_id": payload.household_id,
    }


@app.post(
    "/api/patients/{patient_id}/visits",
    status_code=status.HTTP_201_CREATED,
    tags=["Patients"],
    summary="Record a clinical walk-in visit for a Verified patient",
)
def api_create_patient_visit(
    payload: VisitCreateRequest,
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_clinical),
):
    patient = query(
        "SELECT id, full_name, birthdate, verification_status FROM patients WHERE id = %s",
        (patient_id,),
        one=True,
    )
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    if patient.get("verification_status") != "Verified":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visits can only be logged for Verified patients. Approve and verify the patient first.",
        )
    patient_bd = parse_date_obj(patient.get("birthdate"))
    if patient_bd and payload.visit_date < patient_bd:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visit date cannot be earlier than the patient's birthdate.",
        )

    disp_err = validate_urgent_disposition(
        payload.bp, payload.temperature, payload.disposition, payload.confirm_urgent_discharge
    )
    if disp_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=disp_err)

    recent_cutoff = (datetime.now() - timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S")
    dup_visit = query(
        "SELECT id FROM visits WHERE patient_id = %s AND visit_date = %s AND LOWER(reason) = LOWER(%s) "
        "AND COALESCE(bp, '') = %s AND COALESCE(temperature, '') = %s "
        "AND COALESCE(diagnosis, '') = %s AND created_at IS NOT NULL AND created_at >= %s LIMIT 1",
        (
            patient_id,
            payload.visit_date.isoformat(),
            payload.reason,
            (payload.bp or "").strip(),
            (payload.temperature or "").strip(),
            (payload.diagnosis or "").strip(),
            recent_cutoff,
        ),
        one=True,
    )
    if dup_visit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate submission prevented: this exact visit was just saved seconds ago.",
        )

    vid = insert(
        """
        INSERT INTO visits
        (patient_id, visit_date, reason, attending_provider, bp, temperature,
         weight_kg, diagnosis, treatment, disposition, referral_details, follow_up_date, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            patient_id,
            payload.visit_date.isoformat(),
            payload.reason,
            (payload.attending_provider or "").strip() or current_user["full_name"],
            (payload.bp or "").strip() or None,
            (payload.temperature or "").strip() or None,
            (payload.weight_kg or "").strip() or None,
            (payload.diagnosis or "").strip() or None,
            (payload.treatment or "").strip() or None,
            payload.disposition,
            (payload.referral_details or "").strip()[:255] or None,
            payload.follow_up_date.isoformat() if payload.follow_up_date else None,
            now_str(),
        ),
    )
    log_audit(
        current_user,
        "visit_recorded",
        "visit",
        vid,
        f"API walk-in visit for {patient['full_name']} ({payload.reason[:80]})",
    )
    return {
        "id": vid,
        "patient_id": patient_id,
        "visit_date": payload.visit_date.isoformat(),
        "reason": payload.reason,
        "disposition": payload.disposition,
        "referral_details": payload.referral_details,
        "vital_review_flags": evaluate_vital_review_flags(payload.bp, payload.temperature),
    }


@app.put(
    "/api/patients/{patient_id}/visits/{visit_id}",
    tags=["Patients"],
    summary="Amend an existing clinical visit record with before/after diff audit logging",
)
def api_amend_patient_visit(
    payload: VisitUpdateRequest,
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    visit_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_clinical),
):
    patient = query("SELECT id, full_name, birthdate FROM patients WHERE id = %s", (patient_id,), one=True)
    existing_visit = query(
        "SELECT * FROM visits WHERE id = %s AND patient_id = %s", (visit_id, patient_id), one=True
    )
    if not patient or not existing_visit:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Visit record not found.")

    patient_bd = parse_date_obj(patient.get("birthdate"))
    if patient_bd and payload.visit_date < patient_bd:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Visit date cannot be earlier than the patient's birthdate.",
        )

    disp_err = validate_urgent_disposition(
        payload.bp, payload.temperature, payload.disposition, payload.confirm_urgent_discharge
    )
    if disp_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=disp_err)

    new_vals = {
        "visit_date": payload.visit_date.isoformat(),
        "reason": payload.reason,
        "attending_provider": (payload.attending_provider or "").strip() or current_user["full_name"],
        "bp": (payload.bp or "").strip() or None,
        "temperature": (payload.temperature or "").strip() or None,
        "weight_kg": (payload.weight_kg or "").strip() or None,
        "diagnosis": (payload.diagnosis or "").strip() or None,
        "treatment": (payload.treatment or "").strip() or None,
        "disposition": payload.disposition,
        "referral_details": (payload.referral_details or "").strip()[:255] or None,
        "follow_up_date": payload.follow_up_date.isoformat() if payload.follow_up_date else None,
    }
    diff_summary = _build_visit_amendment_diff(existing_visit, new_vals, payload.amendment_reason)

    run(
        """
        UPDATE visits
        SET visit_date = %s, reason = %s, attending_provider = %s, bp = %s,
            temperature = %s, weight_kg = %s, diagnosis = %s, treatment = %s,
            disposition = %s, referral_details = %s, follow_up_date = %s
        WHERE id = %s AND patient_id = %s
        """,
        (
            new_vals["visit_date"],
            new_vals["reason"],
            new_vals["attending_provider"],
            new_vals["bp"],
            new_vals["temperature"],
            new_vals["weight_kg"],
            new_vals["diagnosis"],
            new_vals["treatment"],
            new_vals["disposition"],
            new_vals["referral_details"],
            new_vals["follow_up_date"],
            visit_id,
            patient_id,
        ),
    )
    log_audit(current_user, "visit_amended", "visit", visit_id, diff_summary)
    return {
        "id": visit_id,
        "patient_id": patient_id,
        "visit_date": new_vals["visit_date"],
        "reason": new_vals["reason"],
        "disposition": new_vals["disposition"],
        "referral_details": new_vals["referral_details"],
        "amendment_reason": payload.amendment_reason,
        "audit_diff": diff_summary,
        "vital_review_flags": evaluate_vital_review_flags(payload.bp, payload.temperature),
    }


@app.delete(
    "/api/patients/{patient_id}",
    tags=["Patients"],
    summary="Permanently delete a patient record (Admin only)",
)
def api_delete_patient(
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    admin_user: Dict[str, Any] = Depends(require_api_admin),
):
    patient = query("SELECT id, full_name FROM patients WHERE id = %s", (patient_id,), one=True)
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    run("DELETE FROM patients WHERE id = %s", (patient_id,))
    log_audit(admin_user, "patient_deleted", "patient", patient_id, f"Deleted {patient['full_name']}")
    return {"deleted": True, "id": patient_id, "full_name": patient["full_name"]}


@app.get(
    "/api/schedules",
    tags=["Schedules"],
    summary="List health service schedules with queue progress counts",
)
def api_list_schedules(
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    rows = _schedules_with_counts()
    return [
        {
            "id": r["id"],
            "service": r["service"],
            "doctor": r["doctor"],
            "sched_date": str(r["sched_date"]),
            "sched_time": t12(r["sched_time"]),
            "place": r["place"],
            "status": r["status"],
            "max_slots": int(r["max_slots"]) if r.get("max_slots") is not None else None,
            "queue_total": int(r["queue_total"] or 0),
            "queue_done": int(r["queue_done"] or 0),
        }
        for r in rows
    ]


@app.post(
    "/api/schedules",
    status_code=status.HTTP_201_CREATED,
    tags=["Schedules"],
    summary="Create a new active health service schedule (rejects past dates and duplicates)",
)
def api_create_schedule(
    payload: ScheduleCreateRequest,
    _current_user: Dict[str, Any] = Depends(require_api_clinical),
):
    dup_sched = query(
        "SELECT id FROM schedules WHERE status = 'Active' AND LOWER(service) = LOWER(%s) "
        "AND sched_date = %s AND sched_time = %s AND LOWER(place) = LOWER(%s) LIMIT 1",
        (payload.service, payload.sched_date.isoformat(), payload.sched_time, payload.place),
        one=True,
    )
    if dup_sched:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active schedule with the exact same service, date, time, and venue already exists.",
        )

    sid = insert(
        "INSERT INTO schedules (service, doctor, sched_date, sched_time, place, status, max_slots) "
        "VALUES (%s, %s, %s, %s, %s, 'Active', %s)",
        (
            payload.service,
            payload.doctor,
            payload.sched_date.isoformat(),
            payload.sched_time,
            payload.place,
            payload.max_slots,
        ),
    )
    return {
        "id": sid,
        "service": payload.service,
        "doctor": payload.doctor,
        "sched_date": payload.sched_date.isoformat(),
        "sched_time": t12(payload.sched_time),
        "place": payload.place,
        "status": "Active",
        "max_slots": payload.max_slots,
    }


@app.delete(
    "/api/schedules/{schedule_id}",
    tags=["Schedules"],
    summary="Permanently delete a schedule (Admin only)",
)
def api_delete_schedule(
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    admin_user: Dict[str, Any] = Depends(require_api_admin),
):
    schedule = query("SELECT id, service FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")
    run("DELETE FROM schedules WHERE id = %s", (schedule_id,))
    log_audit(admin_user, "schedule_deleted", "schedule", schedule_id, f"Deleted '{schedule['service']}'")
    return {"deleted": True, "id": schedule_id, "service": schedule["service"]}


@app.get(
    "/api/schedules/{schedule_id}/queue",
    tags=["Schedule Queue"],
    summary="Get schedule attendance queue and live counts",
)
def api_get_schedule_queue(
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    schedule, rows, counts = _get_schedule_queue_data(schedule_id)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")

    serialized = []
    for r in rows:
        serialized.append(
            {
                "attendance_id": r["id"],
                "queue_no": r["queue_no"],
                "patient_id": r["patient_id"],
                "full_name": r["full_name"],
                "birthdate": str(r["birthdate"]),
                "age": calc_age(r["birthdate"]),
                "age_label": age_label(r["birthdate"]),
                "sex": r["sex"],
                "address": r["address"],
                "priority_group": r["priority_group"],
                "allergies": r["allergies"],
                "status": r["status"],
                "checked_in_at": str(r["checked_in_at"]) if r["checked_in_at"] else None,
                "completed_at": str(r["completed_at"]) if r["completed_at"] else None,
                "completed_by": r["completed_by"],
                "visit_id": r["visit_id"],
                "triage_bp": r.get("triage_bp"),
                "triage_temperature": r.get("triage_temperature"),
                "triage_weight_kg": r.get("triage_weight_kg"),
                "triage_recorded_by": r.get("triage_recorded_by"),
                "vital_review_flags": evaluate_vital_review_flags(
                    r.get("bp") or r.get("triage_bp"),
                    r.get("temperature") or r.get("triage_temperature"),
                ),
                "referral_details": r.get("referral_details"),
            }
        )

    return {
        "schedule": {
            "id": schedule["id"],
            "service": schedule["service"],
            "doctor": schedule["doctor"],
            "sched_date": str(schedule["sched_date"]),
            "sched_time": t12(schedule["sched_time"]),
            "place": schedule["place"],
            "status": schedule["status"],
            "max_slots": int(schedule["max_slots"]) if schedule.get("max_slots") is not None else None,
        },
        "counts": counts,
        "queue": serialized,
    }


@app.post(
    "/api/schedules/{schedule_id}/queue",
    status_code=status.HTTP_201_CREATED,
    tags=["Schedule Queue"],
    summary="Atomically add a Verified patient to a schedule's check-up queue (enforces max_slots capacity)",
)
def api_add_schedule_queue_patient(
    payload: QueueAddPatientRequest,
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    patient = query(
        "SELECT id, full_name, verification_status FROM patients WHERE id = %s",
        (payload.patient_id,),
        one=True,
    )
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")
    if patient["verification_status"] != "Verified":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only Verified patients can be added to the check-up queue.",
        )

    enq = atomic_enqueue_patients(schedule_id, [payload.patient_id])
    if not enq["found"]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")
    if not enq["active"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot add patients to a Cancelled schedule.",
        )
    if enq["already_queued"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{patient['full_name']} is already in the queue for this schedule.",
        )
    if enq["skipped_capacity"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Queue is full (capacity limit of {enq['max_slots']} slots reached).",
        )
    qno = enq["added"][0][1]
    att_row = query(
        "SELECT id FROM schedule_attendance WHERE schedule_id = %s AND patient_id = %s",
        (schedule_id, payload.patient_id),
        one=True,
    )
    return {
        "attendance_id": att_row["id"] if att_row else None,
        "schedule_id": schedule_id,
        "patient_id": payload.patient_id,
        "full_name": patient["full_name"],
        "queue_no": qno,
        "status": "Scheduled",
    }


@app.post(
    "/api/schedules/{schedule_id}/queue/{patient_id}/triage",
    tags=["Schedule Queue"],
    summary="Record triage vital signs (BP, Temperature, Weight) for a queued patient",
)
def api_triage_schedule_patient(
    payload: TriageVitalsRequest,
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_user),
):
    schedule = query("SELECT id, status FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")
    if schedule["status"] != "Active":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot record triage on a Cancelled schedule.")

    att = query(
        "SELECT id, status, checked_in_at, triage_bp, triage_temperature, triage_weight_kg "
        "FROM schedule_attendance WHERE schedule_id = %s AND patient_id = %s",
        (schedule_id, patient_id),
        one=True,
    )
    if not att:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient is not in this schedule's queue.")
    if att["status"] == "Done":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Check-up is already Done; amend the visit record from the patient's profile instead.",
        )
    if att["status"] == "No-Show":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot record triage vitals for a 'No-Show' patient. Please check the patient in to 'Waiting' first.",
        )

    ts = now_str()
    next_status = "Waiting" if att["status"] in ("Scheduled", "Waiting") else att["status"]
    checked_in = att["checked_in_at"] or ts
    run(
        """
        UPDATE schedule_attendance
        SET status = %s, checked_in_at = %s,
            triage_bp = COALESCE(%s, triage_bp),
            triage_temperature = COALESCE(%s, triage_temperature),
            triage_weight_kg = COALESCE(%s, triage_weight_kg),
            triage_recorded_by = %s, triage_recorded_at = %s
        WHERE id = %s
        """,
        (next_status, checked_in, payload.bp, payload.temperature, payload.weight_kg, current_user["full_name"][:100], ts, att["id"]),
    )
    final_bp = payload.bp if payload.bp is not None else att.get("triage_bp")
    final_temp = payload.temperature if payload.temperature is not None else att.get("triage_temperature")
    final_wt = payload.weight_kg if payload.weight_kg is not None else att.get("triage_weight_kg")
    log_audit(
        current_user,
        "triage_recorded",
        "schedule_attendance",
        att["id"],
        f"API triage vitals for patient #{patient_id} on schedule #{schedule_id}",
    )
    return {
        "attendance_id": att["id"],
        "schedule_id": schedule_id,
        "patient_id": patient_id,
        "status": next_status,
        "triage_bp": final_bp,
        "triage_temperature": final_temp,
        "triage_weight_kg": final_wt,
        "triage_recorded_by": current_user["full_name"],
        "vital_review_flags": evaluate_vital_review_flags(final_bp, final_temp),
    }


@app.post(
    "/api/schedules/{schedule_id}/queue/{patient_id}/complete",
    tags=["Schedule Queue"],
    summary="Mark a queued patient's check-up as Done and auto-log clinical visit",
)
def api_complete_schedule_checkup(
    payload: CompleteCheckupRequest,
    background_tasks: BackgroundTasks,
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    patient_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    current_user: Dict[str, Any] = Depends(require_api_clinical),
):
    schedule = query("SELECT * FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")

    att = query(
        "SELECT * FROM schedule_attendance WHERE schedule_id = %s AND patient_id = %s",
        (schedule_id, patient_id),
        one=True,
    )
    if not att:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Patient is not currently in this schedule's queue.",
        )
    if att.get("status") == "No-Show":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot complete check-up for a 'No-Show' patient. Please check the patient in first.",
        )

    ok, msg, visit_id = _complete_attendance_record(
        schedule=schedule,
        att=att,
        completed_by=current_user["full_name"],
        attending_provider=payload.attending_provider,
        bp=payload.bp,
        temperature=payload.temperature,
        weight_kg=payload.weight_kg,
        diagnosis=payload.diagnosis,
        treatment=payload.treatment,
        disposition=payload.disposition,
        follow_up_date=payload.follow_up_date.isoformat() if payload.follow_up_date else None,
        referral_details=payload.referral_details,
        confirm_urgent_discharge=payload.confirm_urgent_discharge,
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=msg)
    eff_bp = payload.bp or att.get("triage_bp")
    eff_temp = payload.temperature or att.get("triage_temperature")
    log_audit(
        current_user,
        "checkup_completed",
        "visit",
        visit_id,
        f"API check-up completed for schedule #{schedule_id} ({schedule['service'][:80]})",
    )

    summary_email_queued = False
    if payload.send_summary_email:
        p = query("SELECT full_name, email FROM patients WHERE id = %s", (patient_id,), one=True)
        if p:
            ok_em, target_em = _can_queue_email(p.get("email"))
            if ok_em:
                prov = (payload.attending_provider or schedule["doctor"])[:100]
                background_tasks.add_task(
                    _send_checkup_summary_email_background,
                    p["full_name"],
                    target_em,
                    schedule["service"],
                    date.today().isoformat(),
                    prov,
                    payload.disposition,
                    payload.follow_up_date.isoformat() if payload.follow_up_date else None,
                    payload.diagnosis,
                    payload.treatment,
                    payload.include_clinical_details,
                )
                summary_email_queued = True

    return {
        "attendance_id": att["id"],
        "schedule_id": schedule_id,
        "patient_id": patient_id,
        "status": "Done",
        "visit_id": visit_id,
        "completed_by": current_user["full_name"],
        "summary_email_queued": summary_email_queued,
        "referral_details": payload.referral_details,
        "vital_review_flags": evaluate_vital_review_flags(eff_bp, eff_temp),
        "message": msg,
    }


@app.get(
    "/api/schedules/{schedule_id}/notices",
    tags=["Notices"],
    summary="List prepared notices for a schedule filtered by Purok and Priority Group",
)
def api_list_schedule_notices(
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    purok: str = Query(default=""),
    priority_group: str = Query(default=""),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    schedule = query("SELECT id, service, sched_date, status FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")
    rows = _fetch_filtered_notices(schedule_id, purok, priority_group)
    return {
        "schedule_id": schedule_id,
        "service": schedule["service"],
        "total": len(rows),
        "notices": rows,
    }


@app.post(
    "/api/schedules/{schedule_id}/notices/email",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Notices"],
    summary="Queue selected notices for non-blocking background email delivery",
)
def api_email_schedule_notices(
    payload: NoticeEmailRequest,
    background_tasks: BackgroundTasks,
    schedule_id: int = FastAPIPath(..., ge=1, le=MAX_DB_INT),
    _current_user: Dict[str, Any] = Depends(require_api_user),
):
    schedule = query("SELECT id, status FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found.")
    if schedule["status"] != "Active":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot email notices for a Cancelled schedule.")

    unique_ids = list(dict.fromkeys(x for x in payload.notice_ids if _is_valid_id(x)))
    if not unique_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one valid notice ID is required.")

    sendable_ids, skipped_dup = _filter_sendable_notice_ids(
        schedule_id, unique_ids, allow_resend=payload.resend
    )
    if not sendable_ids:
        return {
            "queued": 0,
            "skipped": skipped_dup,
            "schedule_id": schedule_id,
            "notice_ids": [],
            "message": (
                "All requested notices were already Queued or Sent (set resend=true to resend Sent notices)."
                if skipped_dup
                else "No matching notices found for this schedule."
            ),
        }

    _mark_notices_queued(schedule_id, sendable_ids)
    background_tasks.add_task(_send_notice_emails_background, schedule_id, sendable_ids)
    return {
        "queued": len(sendable_ids),
        "skipped": skipped_dup,
        "schedule_id": schedule_id,
        "notice_ids": sendable_ids,
        "message": "Notices queued for background email delivery (status is Queued until SMTP finishes).",
    }


@app.get(
    "/api/audit-logs",
    tags=["Governance"],
    summary="List recent lightweight clinical & security audit log events (Admin only)",
)
def api_list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    _admin_user: Dict[str, Any] = Depends(require_api_admin),
):
    rows = query(
        "SELECT id, user_id, username, action, target_type, target_id, details, created_at "
        "FROM audit_logs ORDER BY id DESC LIMIT %s",
        (limit,),
    )
    return [
        {
            "id": r["id"],
            "user_id": r["user_id"],
            "username": r["username"],
            "action": r["action"],
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "details": r["details"],
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]


if __name__ == "__main__":
    import uvicorn

    print("Starting Barangay Bayog Health Center (FastAPI) at http://localhost:8000")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
