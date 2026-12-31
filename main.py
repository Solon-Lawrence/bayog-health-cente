import csv
import io
import os
import re
import secrets
import smtplib
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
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
    get_backend,
    init_db,
    insert,
    insert_ignore_sql,
    query,
    run,
)
from models import (
    DISPOSITIONS,
    PRIORITY_GROUPS,
    CompleteCheckupRequest,
    PatientVerifyRequest,
    PublicResidentRegisterRequest,
    is_valid_email,
    normalize_purok_address,
)

load_dotenv(BASE_DIR / ".env")

# ---------- Settings from Environment ----------
SECRET_KEY = os.getenv("BAYOG_SECRET_KEY", "bayog-health-center-secret-key-2026")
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
    description="Clinical, scheduling, verification, queue, and notice management system for Barangay Bayog Health Center.",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax",
    https_only=False,
)

PUBLIC_PATH_PREFIXES = (
    "/static",
    "/login",
    "/register",
    "/forgot-password",
    "/resident-register",
    "/api/public",
    "/docs",
    "/redoc",
    "/openapi.json",
)


@app.middleware("http")
async def no_cache_protected_pages(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if not any(path == p or path.startswith(p + "/") for p in PUBLIC_PATH_PREFIXES):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
basic_security = HTTPBasic(auto_error=False)


# ---------- Template Filters & Helpers ----------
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
    m = re.match(r"^(\d{1,2}):(\d{2})", s)
    if m:
        return int(m.group(1)) % 24, int(m.group(2)) % 60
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
    age = calc_age(v)
    if age is None:
        return "—"
    return f"{age} yr{'s' if age != 1 else ''} old"


templates.env.filters["t12"] = t12
templates.env.filters["hhmm"] = hhmm
templates.env.filters["longdate"] = longdate
templates.env.filters["calc_age"] = calc_age
templates.env.filters["age_label"] = age_label


def clean_name(name: str) -> str:
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", (name or "").strip()))


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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


def render(
    request: Request,
    template_name: str,
    context: Optional[Dict[str, Any]] = None,
    active_page: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    d = date.today()
    ctx: Dict[str, Any] = {
        "request": request,
        "session": request.session,
        "today_text": f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}",
        "today_iso": d.isoformat(),
        "flashes": pop_flashes(request),
        "active_page": active_page,
        "pending_count": get_pending_patient_count(),
        "priority_groups": PRIORITY_GROUPS,
        "dispositions": DISPOSITIONS,
        "purok_options": PUROK_OPTIONS,
        "db_backend": get_backend(),
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)


# ---------- Passwords & Auth ----------
def check_password(plain: str, stored: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), stored.replace("$2y$", "$2b$").encode())
    except ValueError:
        return False


def make_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode().replace("$2b$", "$2y$")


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
    request.session["role"] = u["role"]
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
    if (u["role"] or "").lower() != "admin":
        flash(request, "Admin access only.", "error")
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
        cand = query(
            "SELECT id, username, password, full_name, status, role FROM users WHERE username = %s",
            (credentials.username.strip(),),
            one=True,
        )
        if cand and check_password(credentials.password, cand["password"]):
            if (cand["status"] or "").strip().lower() == "active":
                return cand
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Sign in via the web app or provide HTTP Basic credentials.",
        headers={"WWW-Authenticate": "Basic"},
    )


# ---------- Email & SMS Helpers ----------
def _gmail_credentials() -> Tuple[str, str]:
    sender = os.getenv("BAYOG_GMAIL_SENDER", GMAIL_SENDER).strip()
    app_pw = os.getenv("BAYOG_GMAIL_APP_PASSWORD", GMAIL_APP_PASSWORD).strip()
    return sender, app_pw


def send_otp_email(to_email: str, otp_code: str) -> None:
    sender, app_pw = _gmail_credentials()
    if not sender or not app_pw:
        raise RuntimeError(
            "Email settings are not configured. Set BAYOG_GMAIL_SENDER and BAYOG_GMAIL_APP_PASSWORD in .env."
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


def _send_notice_emails_background(schedule_id: int, notice_ids: List[int]) -> None:
    """Background worker that sends schedule notices via Gmail SMTP and logs delivery status."""
    if not notice_ids:
        return
    schedule = query("SELECT * FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if not schedule:
        return

    sender, app_pw = _gmail_credentials()
    smtp_conn: Optional[smtplib.SMTP_SSL] = None
    smtp_init_error: Optional[str] = None

    if not sender or not app_pw:
        smtp_init_error = "Missing BAYOG_GMAIL_SENDER or BAYOG_GMAIL_APP_PASSWORD in .env"
    elif not is_valid_email(sender):
        smtp_init_error = "Configured BAYOG_GMAIL_SENDER is not a valid email address"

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
                    smtp_init_error = "Gmail SMTP authentication failed. Check App Password in .env."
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


@app.post("/login", response_class=HTMLResponse, include_in_schema=False)
def login_post(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
):
    uname = username.strip()
    user = query(
        "SELECT id, password, full_name, status, role FROM users WHERE username = %s",
        (uname,),
        one=True,
    )
    if user and check_password(password, user["password"]):
        if (user["status"] or "").strip().lower() != "active":
            error = "This account has been deactivated because the staff member is no longer active."
            return render(request, "login.html", {"error": error, "mode": "login"})
        request.session.clear()
        request.session["user_id"] = user["id"]
        request.session["full_name"] = user["full_name"]
        request.session["role"] = user["role"]
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "login.html", {"error": "Wrong username or password.", "mode": "login"})


@app.get("/register", response_class=HTMLResponse, include_in_schema=False)
def register_get(request: Request):
    return render(request, "login.html", {"error": "", "mode": "register", "form_data": {}})


@app.post("/register", response_class=HTMLResponse, include_in_schema=False)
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
    full_name = full_name.strip()
    username = username.strip()
    email = email.strip()
    phone = phone.strip()
    staff_code = staff_code.strip().upper()
    form_data = {
        "full_name": full_name,
        "username": username,
        "email": email,
        "phone": phone,
    }
    code_row = (
        query("SELECT id, is_used FROM staff_codes WHERE code = %s", (staff_code,), one=True)
        if staff_code
        else None
    )

    error = ""
    if not full_name or not username or not email or not phone or not staff_code or not password:
        error = "Please fill in all fields (including the Staff Code)."
    elif not is_valid_email(email):
        error = "Please enter a valid email address."
        form_data["email"] = ""
    elif not phone.isdigit() or len(phone) != 11:
        error = "Mobile number must be exactly 11 digits (e.g. 09123456789)."
        form_data["phone"] = ""
    elif not code_row or code_row["is_used"] == 1:
        error = "Invalid or already used Staff Code. Please ask the Admin for a new code."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif password != confirm:
        error = "Passwords do not match."
    elif query("SELECT id FROM users WHERE username = %s", (username,), one=True):
        error = "That username is already taken."
        form_data["username"] = ""
    elif query("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,), one=True):
        error = "That email address is already registered to another account."
        form_data["email"] = ""
    elif query("SELECT id FROM users WHERE phone = %s", (phone,), one=True):
        error = "That mobile number is already registered to another account."
        form_data["phone"] = ""
    else:
        run(
            "INSERT INTO users (username, password, full_name, email, phone, status, role) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', 'Staff')",
            (username, make_password(password), full_name, email, phone),
        )
        run(
            "UPDATE staff_codes SET is_used = 1, used_by = %s WHERE id = %s",
            (username, code_row["id"]),
        )
        return render(
            request,
            "login.html",
            {"success": "Account created! You can now sign in.", "mode": "login"},
        )

    return render(
        request,
        "login.html",
        {"error": error, "mode": "register", "form_data": form_data},
    )


@app.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
def forgot_password_get(request: Request):
    return render(request, "login.html", {"error": "", "mode": "forgot"})


@app.post("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
def forgot_password_post(
    request: Request,
    step: str = Form("request"),
    contact: str = Form(""),
    otp: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
):
    if step == "request":
        contact_clean = contact.strip()
        if not contact_clean:
            return render(
                request,
                "login.html",
                {"error": "Please enter your registered email or mobile number.", "mode": "forgot"},
            )
        user = query(
            "SELECT id, username, email, phone FROM users "
            "WHERE LOWER(email) = LOWER(%s) OR phone = %s LIMIT 1",
            (contact_clean, contact_clean),
            one=True,
        )
        if not user:
            return render(
                request,
                "login.html",
                {"error": "No account found with that email or mobile number.", "mode": "forgot"},
            )

        otp_code = f"{secrets.randbelow(1000000):06d}"
        use_sms = contact_clean.isdigit() and bool(os.getenv("SEMAPHORE_API_KEY", SEMAPHORE_API_KEY)) and bool(user.get("phone"))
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
                        "error": "Failed to send OTP email. Check BAYOG_GMAIL_SENDER and BAYOG_GMAIL_APP_PASSWORD in .env.",
                        "mode": "forgot",
                    },
                )
            sent_msg = f"A 6-digit OTP has been sent to {target}. Valid for 5 minutes."

        request.session["reset_user_id"] = user["id"]
        request.session["reset_otp"] = otp_code
        request.session["reset_contact"] = target
        request.session["reset_otp_expires"] = (datetime.now() + timedelta(minutes=5)).timestamp()
        return render(
            request,
            "login.html",
            {"mode": "verify_otp", "contact": target, "success": sent_msg},
        )

    elif step == "verify":
        if (
            "reset_user_id" not in request.session
            or "reset_otp" not in request.session
            or "reset_otp_expires" not in request.session
        ):
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "Session expired. Please request a new OTP."},
            )
        if datetime.now().timestamp() > float(request.session["reset_otp_expires"]):
            for k in ("reset_user_id", "reset_otp", "reset_contact", "reset_otp_expires"):
                request.session.pop(k, None)
            return render(
                request,
                "login.html",
                {"mode": "forgot", "error": "OTP has expired. Please request a new one."},
            )
        if otp.strip() != request.session["reset_otp"]:
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": request.session.get("reset_contact", ""),
                    "error": "Invalid OTP code. Please try again.",
                },
            )
        if len(new_password) < 8:
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": request.session.get("reset_contact", ""),
                    "error": "New password must be at least 8 characters.",
                },
            )
        if new_password != confirm_password:
            return render(
                request,
                "login.html",
                {
                    "mode": "verify_otp",
                    "contact": request.session.get("reset_contact", ""),
                    "error": "Passwords do not match.",
                },
            )
        uid = request.session["reset_user_id"]
        run("UPDATE users SET password = %s WHERE id = %s", (make_password(new_password), uid))
        u = query("SELECT username FROM users WHERE id = %s", (uid,), one=True)
        uname = u["username"] if u else "your account"
        for k in ("reset_user_id", "reset_otp", "reset_contact", "reset_otp_expires"):
            request.session.pop(k, None)
        return render(
            request,
            "login.html",
            {
                "success": f"Password reset successful for username: {uname}! You can now sign in.",
                "mode": "login",
            },
        )

    return render(request, "login.html", {"error": "", "mode": "forgot"})


@app.get("/logout", include_in_schema=False)
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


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


@app.post("/resident-register", response_class=HTMLResponse, include_in_schema=False)
def resident_register_post(
    request: Request,
    full_name: str = Form(""),
    birthdate: str = Form(""),
    sex: str = Form(""),
    purok: str = Form(""),
    priority_group: str = Form("General"),
    allergies: str = Form(""),
    contact: str = Form(""),
    email: str = Form(""),
    consent: Optional[str] = Form(None),
):
    cleaned_name = clean_name(full_name)
    bd_raw = birthdate.strip()
    sex_clean = sex.strip()
    purok_clean = normalize_purok_address(purok)
    pg_clean = priority_group.strip() or "General"
    allergies_clean = allergies.strip() or None
    contact_clean = contact.strip() or None
    email_clean = email.strip() or None

    form_data = {
        "full_name": cleaned_name,
        "birthdate": bd_raw,
        "sex": sex_clean,
        "purok": purok_clean,
        "priority_group": pg_clean,
        "allergies": allergies.strip(),
        "contact": contact.strip(),
        "email": email.strip(),
        "consent": bool(consent),
    }

    error = ""
    bd_obj = parse_date_obj(bd_raw)

    if not cleaned_name:
        error = "Full Name is required."
    elif not bd_obj:
        error = "Please enter a valid Birthdate."
    elif bd_obj > date.today():
        error = "Birthdate cannot be in the future."
    elif sex_clean not in ("Male", "Female"):
        error = "Please select Sex (Male or Female)."
    elif purok_clean not in PUROK_OPTIONS:
        error = "Please select your Purok (Purok 1 to Purok 10, Brgy. Bayog)."
    elif pg_clean not in PRIORITY_GROUPS:
        error = "Please select a valid Priority Group."
    elif not contact_clean and not email_clean:
        error = "Please provide at least a Contact Number or an Email Address."
    elif email_clean and not is_valid_email(email_clean):
        error = "Please enter a valid Email Address (e.g. resident@gmail.com)."
    elif not consent:
        error = "You must agree to the Data Privacy Act (RA 10173) consent checkbox to register."
    else:
        dup = query(
            "SELECT id, verification_status FROM patients "
            "WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
            (cleaned_name, bd_obj.isoformat()),
            one=True,
        )
        if dup:
            status_note = dup.get("verification_status", "Verified")
            error = (
                f"A registration for {cleaned_name} (born {bd_obj.isoformat()}) already exists "
                f"(Current status: {status_note}). Please contact the Barangay Bayog Health Center if you need assistance."
            )
        else:
            insert(
                """
                INSERT INTO patients
                (household_id, full_name, birthdate, sex, contact, address, email,
                 verification_status, priority_group, allergies)
                VALUES (NULL, %s, %s, %s, %s, %s, %s, 'Pending', %s, %s)
                """,
                (
                    cleaned_name,
                    bd_obj.isoformat(),
                    sex_clean,
                    contact_clean,
                    purok_clean,
                    email_clean,
                    pg_clean,
                    allergies_clean,
                ),
            )
            return render(
                request,
                "resident_register.html",
                {
                    "upcoming_schedules": _upcoming_active_schedules(),
                    "error": "",
                    "success": (
                        f"Thank you, {cleaned_name}! Your online registration has been submitted and is now "
                        "awaiting verification by Barangay Bayog Health Center staff. Once verified, you will be "
                        "included in health service queues and official announcements."
                    ),
                    "form_data": {},
                },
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
    )


# ---------- Dashboard ----------
@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    u, resp = require_html_user(request)
    if resp:
        return resp

    today = date.today().isoformat()
    month_prefix = f"{date.today().strftime('%Y-%m')}%"
    stats = {
        "visits_today": query("SELECT COUNT(*) AS n FROM visits WHERE visit_date = %s", (today,), one=True)["n"],
        "visits_month": query("SELECT COUNT(*) AS n FROM visits WHERE visit_date LIKE %s", (month_prefix,), one=True)["n"],
        "patients": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Verified'",
            one=True,
        )["n"],
        "pending_verifications": query(
            "SELECT COUNT(*) AS n FROM patients WHERE verification_status = 'Pending'",
            one=True,
        )["n"],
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
        {"s": stats, "nxt": nxt, "recent": recent},
        active_page="dashboard",
    )


# ---------- Patients & Verification Queue ----------
def _render_patients_page(
    request: Request,
    status_filter: str = "Verified",
    search: str = "",
    error: str = "",
    form_data: Optional[Dict[str, Any]] = None,
) -> HTMLResponse:
    if status_filter not in ("Verified", "Pending", "Rejected"):
        status_filter = "Verified"

    search_clean = (search or "").strip()
    rows = query(
        """
        SELECT id, full_name, birthdate, sex, contact, email, address,
               priority_group, allergies, verification_status, rejection_reason
        FROM patients
        WHERE verification_status = %s
          AND (full_name LIKE %s OR COALESCE(address, '') LIKE %s OR COALESCE(email, '') LIKE %s)
        ORDER BY id DESC
        LIMIT 200
        """,
        (status_filter, f"%{search_clean}%", f"%{search_clean}%", f"%{search_clean}%"),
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


@app.post("/patients", response_class=HTMLResponse, include_in_schema=False)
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

    cleaned_name = clean_name(full_name)
    bd_raw = birthdate.strip()
    bd_obj = parse_date_obj(bd_raw)
    sex_clean = sex.strip()
    address = normalize_purok_address(purok)
    pg_clean = priority_group.strip() or "General"
    allergies_clean = allergies.strip() or None
    contact_clean = contact.strip() or None
    email_clean = email.strip() or None
    hid = int(household_id) if household_id.strip().isdigit() else None

    form_data = {
        "full_name": cleaned_name,
        "birthdate": bd_raw,
        "sex": sex_clean,
        "purok": purok,
        "priority_group": pg_clean,
        "allergies": allergies.strip(),
        "contact": contact.strip(),
        "email": email.strip(),
        "household_id": household_id,
    }

    error = ""
    if not cleaned_name or not bd_obj or not sex_clean or address not in PUROK_OPTIONS:
        error = "Please fill in the full name, valid birthdate, sex, and purok."
    elif bd_obj > date.today():
        error = "Birthdate cannot be in the future."
    elif sex_clean not in ("Male", "Female"):
        error = "Please choose Male or Female."
    elif pg_clean not in PRIORITY_GROUPS:
        error = "Invalid priority group selected."
    elif email_clean and not is_valid_email(email_clean):
        error = "Please enter a valid email address (or leave it blank)."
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
                    contact_clean,
                    address,
                    email_clean,
                    pg_clean,
                    allergies_clean,
                ),
            )
            flash(request, f"Patient '{cleaned_name}' added and marked as Verified.", "msg")
            return RedirectResponse("/patients", status_code=303)

    return _render_patients_page(request, status_filter="Verified", error=error, form_data=form_data)


@app.post("/patients/{pid}/verify", include_in_schema=False)
def patient_verify_post(request: Request, pid: int, next_status: str = Form("Pending")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    p = query("SELECT id, full_name FROM patients WHERE id = %s", (pid,), one=True)
    if not p:
        flash(request, "Patient record not found.", "error")
    else:
        run(
            "UPDATE patients SET verification_status = 'Verified', rejection_reason = NULL WHERE id = %s",
            (pid,),
        )
        flash(request, f"Approved and verified resident: {p['full_name']}.", "msg")
    return RedirectResponse(f"/patients?status={next_status}", status_code=303)


@app.post("/patients/{pid}/reject", include_in_schema=False)
def patient_reject_post(
    request: Request,
    pid: int,
    rejection_reason: str = Form(""),
    next_status: str = Form("Pending"),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    p = query("SELECT id, full_name FROM patients WHERE id = %s", (pid,), one=True)
    if not p:
        flash(request, "Patient record not found.", "error")
    else:
        reason_clean = rejection_reason.strip()[:255] or None
        run(
            "UPDATE patients SET verification_status = 'Rejected', rejection_reason = %s WHERE id = %s",
            (reason_clean, pid),
        )
        flash(request, f"Rejected registration for {p['full_name']}.", "msg")
    return RedirectResponse(f"/patients?status={next_status}", status_code=303)


@app.get("/patients/{pid}", response_class=HTMLResponse, include_in_schema=False)
def patient_view_get(request: Request, pid: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    patient = query("SELECT * FROM patients WHERE id = %s", (pid,), one=True)
    if not patient:
        return render(
            request,
            "patient_view.html",
            {"patient": None, "visits": [], "error": "Patient not found."},
            active_page="patients",
        )
    visits = query(
        """
        SELECT id, visit_date, reason, schedule_id, attending_provider,
               bp, temperature, weight_kg, diagnosis, treatment, disposition, follow_up_date
        FROM visits
        WHERE patient_id = %s
        ORDER BY visit_date DESC, id DESC
        """,
        (pid,),
    )
    return render(
        request,
        "patient_view.html",
        {"patient": patient, "visits": visits, "error": "", "today": date.today().isoformat()},
        active_page="patients",
    )


@app.post("/patients/{pid}", response_class=HTMLResponse, include_in_schema=False)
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
    disposition: str = Form("Treated & Discharged"),
    follow_up_date: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    patient = query("SELECT * FROM patients WHERE id = %s", (pid,), one=True)
    if not patient:
        return render(
            request,
            "patient_view.html",
            {"patient": None, "visits": [], "error": "Patient not found."},
            active_page="patients",
        )

    vdate = parse_date_obj(visit_date)
    reason_clean = reason.strip()
    disp_clean = disposition.strip() if disposition.strip() in DISPOSITIONS else "Treated & Discharged"
    fup_obj = parse_date_obj(follow_up_date) if follow_up_date.strip() else None

    if not vdate or not reason_clean:
        visits = query(
            """
            SELECT id, visit_date, reason, schedule_id, attending_provider,
                   bp, temperature, weight_kg, diagnosis, treatment, disposition, follow_up_date
            FROM visits WHERE patient_id = %s ORDER BY visit_date DESC, id DESC
            """,
            (pid,),
        )
        return render(
            request,
            "patient_view.html",
            {
                "patient": patient,
                "visits": visits,
                "error": "Please fill in the visit date and reason.",
                "today": date.today().isoformat(),
            },
            active_page="patients",
        )

    insert(
        """
        INSERT INTO visits
        (patient_id, visit_date, reason, attending_provider, bp, temperature,
         weight_kg, diagnosis, treatment, disposition, follow_up_date)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            pid,
            vdate.isoformat(),
            reason_clean,
            attending_provider.strip() or None,
            bp.strip() or None,
            temperature.strip() or None,
            weight_kg.strip() or None,
            diagnosis.strip() or None,
            treatment.strip() or None,
            disp_clean,
            fup_obj.isoformat() if fup_obj else None,
        ),
    )
    flash(request, "Clinical visit recorded.", "msg")
    return RedirectResponse(f"/patients/{pid}", status_code=303)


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
def schedules_get(request: Request, edit: Optional[int] = Query(None)):
    u, resp = require_html_user(request)
    if resp:
        return resp
    edit_row = query("SELECT * FROM schedules WHERE id = %s", (edit,), one=True) if edit else None
    rows = _schedules_with_counts()
    return render(
        request,
        "schedules.html",
        {"error": "", "edit": edit_row, "rows": rows},
        active_page="schedules",
    )


@app.post("/schedules", response_class=HTMLResponse, include_in_schema=False)
def schedules_post(
    request: Request,
    action: str = Form("add"),
    id: str = Form("0"),
    service: str = Form(""),
    doctor: str = Form(""),
    sched_date: str = Form(""),
    sched_time: str = Form(""),
    place: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    sid = int(id) if id.strip().isdigit() else 0

    if action == "cancel":
        run("UPDATE schedules SET status = 'Cancelled' WHERE id = %s", (sid,))
        flash(request, "Schedule cancelled.", "msg")
        return RedirectResponse("/schedules", status_code=303)

    f = {
        "service": service.strip(),
        "doctor": doctor.strip(),
        "sched_date": sched_date.strip(),
        "sched_time": sched_time.strip(),
        "place": place.strip(),
    }
    if not all(f.values()):
        edit_row = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True) if action == "update" else None
        return render(
            request,
            "schedules.html",
            {"error": "Please fill in all the boxes.", "edit": edit_row, "rows": _schedules_with_counts()},
            active_page="schedules",
        )

    if action == "update":
        run(
            "UPDATE schedules SET service=%s, doctor=%s, sched_date=%s, sched_time=%s, place=%s WHERE id=%s",
            (f["service"], f["doctor"], f["sched_date"], f["sched_time"], f["place"], sid),
        )
        flash(request, "Schedule updated.", "msg")
    else:
        insert(
            "INSERT INTO schedules (service, doctor, sched_date, sched_time, place, status) "
            "VALUES (%s, %s, %s, %s, %s, 'Active')",
            (f["service"], f["doctor"], f["sched_date"], f["sched_time"], f["place"]),
        )
        flash(request, "Schedule added.", "msg")
    return RedirectResponse("/schedules", status_code=303)


# ---------- Schedule Check-Up Queue & Completion Slip ----------
def _get_schedule_queue_data(sid: int) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)
    if not schedule:
        return None, [], {"total": 0, "scheduled": 0, "waiting": 0, "done": 0, "no_show": 0}

    rows = query(
        """
        SELECT sa.id, sa.schedule_id, sa.patient_id, sa.queue_no, sa.status,
               sa.checked_in_at, sa.completed_at, sa.completed_by, sa.visit_id,
               p.full_name, p.birthdate, p.sex, p.address, p.contact, p.email,
               p.priority_group, p.allergies
        FROM schedule_attendance sa
        JOIN patients p ON p.id = sa.patient_id
        WHERE sa.schedule_id = %s
        ORDER BY COALESCE(sa.queue_no, 999999) ASC, sa.id ASC
        """,
        (sid,),
    )
    counts = {
        "total": len(rows),
        "scheduled": sum(1 for r in rows if r["status"] == "Scheduled"),
        "waiting": sum(1 for r in rows if r["status"] == "Waiting"),
        "done": sum(1 for r in rows if r["status"] == "Done"),
        "no_show": sum(1 for r in rows if r["status"] == "No-Show"),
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
) -> Tuple[bool, str, Optional[int]]:
    if att["status"] == "Done" or att.get("visit_id"):
        return False, "Check-up is already marked as Done for this patient (duplicate check-up prevented).", None

    provider = (attending_provider or "").strip() or schedule["doctor"]
    disp = disposition if disposition in DISPOSITIONS else "Treated & Discharged"
    fup = parse_date_obj(follow_up_date) if follow_up_date else None

    visit_id = insert(
        """
        INSERT INTO visits
        (patient_id, schedule_id, visit_date, reason, attending_provider,
         bp, temperature, weight_kg, diagnosis, treatment, disposition, follow_up_date)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            att["patient_id"],
            schedule["id"],
            date.today().isoformat(),
            schedule["service"],
            provider,
            (bp or "").strip() or None,
            (temperature or "").strip() or None,
            (weight_kg or "").strip() or None,
            diagnosis.strip(),
            (treatment or "").strip() or None,
            disp,
            fup.isoformat() if fup else None,
        ),
    )

    run(
        """
        UPDATE schedule_attendance
        SET status = 'Done', completed_at = %s, completed_by = %s, visit_id = %s
        WHERE id = %s
        """,
        (now_str(), completed_by, visit_id, att["id"]),
    )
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

    return render(
        request,
        "schedule_queue.html",
        {
            "schedule": schedule,
            "rows": rows,
            "counts": counts,
            "available_patients": available_patients,
        },
        active_page="schedules",
    )


@app.post("/schedules/{sid}/queue/add-purok", include_in_schema=False)
def schedule_queue_add_purok(request: Request, sid: int, purok: str = Form("ALL")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    schedule = query("SELECT id, status FROM schedules WHERE id = %s", (sid,), one=True)
    if not schedule:
        flash(request, "Schedule not found.", "error")
        return RedirectResponse("/schedules", status_code=303)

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
            "AND (LOWER(address) LIKE LOWER(%s) OR LOWER(address) LIKE LOWER(%s)) "
            "ORDER BY full_name",
            (f"{purok_short},%", f"{purok_short} %"),
        )
        label = purok_norm

    existing_rows = query(
        "SELECT patient_id FROM schedule_attendance WHERE schedule_id = %s",
        (sid,),
    )
    existing_ids = {r["patient_id"] for r in existing_rows}

    next_no = _next_queue_no(sid)
    added = 0
    for c in candidates:
        if c["id"] in existing_ids:
            continue
        run(
            insert_ignore_sql(
                "schedule_attendance (schedule_id, patient_id, queue_no, status)",
                "VALUES (%s, %s, %s, 'Scheduled')",
            ),
            (sid, c["id"], next_no),
        )
        next_no += 1
        added += 1

    if added:
        flash(request, f"Added {added} verified patient(s) from {label} to the queue.", "msg")
    else:
        flash(request, f"No new verified patients from {label} to add (all already queued or none found).", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/add-patient", include_in_schema=False)
def schedule_queue_add_patient(request: Request, sid: int, patient_id: str = Form("")):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not patient_id.strip().isdigit():
        flash(request, "Please select a verified patient to add.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    pid = int(patient_id.strip())
    patient = query(
        "SELECT id, full_name, verification_status FROM patients WHERE id = %s",
        (pid,),
        one=True,
    )
    if not patient or patient["verification_status"] != "Verified":
        flash(request, "Only Verified patients can be added to the check-up queue.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    exists = query(
        "SELECT id FROM schedule_attendance WHERE schedule_id = %s AND patient_id = %s",
        (sid, pid),
        one=True,
    )
    if exists:
        flash(request, f"{patient['full_name']} is already in the queue for this schedule.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    qno = _next_queue_no(sid)
    insert(
        "INSERT INTO schedule_attendance (schedule_id, patient_id, queue_no, status) "
        "VALUES (%s, %s, %s, 'Scheduled')",
        (sid, pid, qno),
    )
    flash(request, f"Added {patient['full_name']} to queue as #{qno:02d}.", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/checkin", include_in_schema=False)
def schedule_queue_checkin(request: Request, sid: int, att_id: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    att = query(
        "SELECT id, status FROM schedule_attendance WHERE id = %s AND schedule_id = %s",
        (att_id, sid),
        one=True,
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


@app.post("/schedules/{sid}/queue/{att_id}/noshow", include_in_schema=False)
def schedule_queue_noshow(request: Request, sid: int, att_id: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    att = query(
        "SELECT id, status FROM schedule_attendance WHERE id = %s AND schedule_id = %s",
        (att_id, sid),
        one=True,
    )
    if not att:
        flash(request, "Queue entry not found.", "error")
    elif att["status"] == "Done":
        flash(request, "Completed check-ups cannot be marked as No-Show.", "error")
    else:
        run("UPDATE schedule_attendance SET status = 'No-Show' WHERE id = %s", (att_id,))
        flash(request, "Patient marked as No-Show.", "msg")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.post("/schedules/{sid}/queue/{att_id}/complete", include_in_schema=False)
def schedule_queue_complete(
    request: Request,
    sid: int,
    att_id: int,
    attending_provider: str = Form(""),
    bp: str = Form(""),
    temperature: str = Form(""),
    weight_kg: str = Form(""),
    diagnosis: str = Form(""),
    treatment: str = Form(""),
    disposition: str = Form("Treated & Discharged"),
    follow_up_date: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)
    att = query(
        "SELECT * FROM schedule_attendance WHERE id = %s AND schedule_id = %s",
        (att_id, sid),
        one=True,
    )
    if not schedule or not att:
        flash(request, "Schedule or queue entry not found.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    if not diagnosis.strip():
        flash(request, "Findings / Diagnosis is required to mark a check-up as Done.", "error")
        return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)

    ok, msg, _visit_id = _complete_attendance_record(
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
    )
    flash(request, msg, "msg" if ok else "error")
    return RedirectResponse(f"/schedules/{sid}/queue", status_code=303)


@app.get("/schedules/{sid}/queue/{att_id}/slip", response_class=HTMLResponse, include_in_schema=False)
def schedule_queue_slip(request: Request, sid: int, att_id: int):
    u, resp = require_html_user(request)
    if resp:
        return resp
    row = query(
        """
        SELECT sa.*, s.service, s.doctor, s.sched_date, s.sched_time, s.place,
               p.full_name, p.birthdate, p.sex, p.address, p.contact, p.priority_group, p.allergies,
               v.visit_date, v.attending_provider, v.bp, v.temperature, v.weight_kg,
               v.diagnosis, v.treatment, v.disposition, v.follow_up_date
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
    schedule: int = Query(0),
    purok: str = Query(""),
    priority_group: str = Query(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    sched = query("SELECT * FROM schedules WHERE id = %s", (schedule,), one=True) if schedule else None
    all_schedules = query("SELECT id, service, sched_date, status FROM schedules ORDER BY sched_date DESC")
    rows = _fetch_filtered_notices(schedule, purok, priority_group) if sched else []
    received = sum(1 for r in rows if r["received"])
    sent_count = sum(1 for r in rows if r["email_status"] == "Sent")
    failed_count = sum(1 for r in rows if r["email_status"] == "Failed")

    return render(
        request,
        "notices.html",
        {
            "error": "",
            "sid": schedule,
            "schedule": sched,
            "all_schedules": all_schedules,
            "rows": rows,
            "received": received,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "purok_filter": purok,
            "priority_filter": priority_group,
            "email_configured": bool(_gmail_credentials()[0] and _gmail_credentials()[1]),
        },
        active_page="notices",
    )


@app.post("/notices", include_in_schema=False)
def notices_post(
    request: Request,
    action: str = Form(""),
    schedule_id: int = Form(0),
    notice_id: int = Form(0),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp

    sched = query("SELECT * FROM schedules WHERE id = %s", (schedule_id,), one=True)
    if action == "prepare":
        if not sched or sched["status"] != "Active":
            flash(request, "Please choose an Active schedule.", "error")
            return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)

        # 1. Add notices for all Verified patients not yet present on this schedule
        verified_patients = query(
            "SELECT id, household_id FROM patients WHERE verification_status = 'Verified'"
        )
        existing_pids = {
            r["patient_id"]
            for r in query(
                "SELECT patient_id FROM notices WHERE schedule_id = %s AND patient_id IS NOT NULL",
                (schedule_id,),
            )
        }
        existing_hids = {
            r["household_id"]
            for r in query(
                "SELECT household_id FROM notices WHERE schedule_id = %s AND household_id IS NOT NULL",
                (schedule_id,),
            )
        }
        added = 0
        for p in verified_patients:
            if p["id"] in existing_pids:
                continue
            # Avoid violating UNIQUE(schedule_id, household_id) if that household already has a notice
            hid_to_use = p["household_id"] if (p["household_id"] and p["household_id"] not in existing_hids) else None
            insert(
                "INSERT INTO notices (schedule_id, household_id, patient_id) VALUES (%s, %s, %s)",
                (schedule_id, hid_to_use, p["id"]),
            )
            if hid_to_use:
                existing_hids.add(hid_to_use)
            added += 1

        # 2. Keep legacy household notices intact / ensure any unlinked households also have notices
        households = query("SELECT id FROM households")
        for h in households:
            if h["id"] not in existing_hids:
                run(
                    insert_ignore_sql(
                        "notices (schedule_id, household_id)", "VALUES (%s, %s)"
                    ),
                    (schedule_id, h["id"]),
                )
                existing_hids.add(h["id"])
                added += 1

        flash(
            request,
            f"Notices prepared for verified residents & households ({added} new notice(s) added).",
            "msg",
        )
        return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)

    elif action == "toggle":
        run(
            "UPDATE notices SET received = 1 - received WHERE id = %s AND schedule_id = %s",
            (notice_id, schedule_id),
        )
        return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)

    return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)


@app.post("/notices/email-selected", include_in_schema=False)
def notices_email_selected(
    request: Request,
    background_tasks: BackgroundTasks,
    schedule_id: int = Form(0),
    notice_ids: List[int] = Form(default=[]),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not schedule_id or not notice_ids:
        flash(request, "Please select at least one notice to email.", "error")
        return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)

    unique_ids = list(dict.fromkeys(notice_ids))
    background_tasks.add_task(_send_notice_emails_background, schedule_id, unique_ids)
    flash(
        request,
        f"Queued {len(unique_ids)} notice email(s) for delivery. Refresh in a few seconds to view delivery status.",
        "msg",
    )
    return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)


@app.post("/notices/email-unsent", include_in_schema=False)
def notices_email_unsent(
    request: Request,
    background_tasks: BackgroundTasks,
    schedule_id: int = Form(0),
    purok: str = Form(""),
    priority_group: str = Form(""),
):
    u, resp = require_html_user(request)
    if resp:
        return resp
    if not schedule_id:
        flash(request, "Please select a schedule first.", "error")
        return RedirectResponse("/notices", status_code=303)

    filtered = _fetch_filtered_notices(schedule_id, purok, priority_group)
    unsent_ids = [r["id"] for r in filtered if r["email_status"] != "Sent"]
    if not unsent_ids:
        flash(request, "All notices in the current filter have already been sent.", "msg")
        return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)

    background_tasks.add_task(_send_notice_emails_background, schedule_id, unsent_ids)
    flash(
        request,
        f"Queued {len(unsent_ids)} unsent notice email(s) for delivery. Refresh in a few seconds to view delivery status.",
        "msg",
    )
    return RedirectResponse(_notices_redirect_url(schedule_id, purok, priority_group), status_code=303)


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
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)
    rows = _fetch_filtered_notices(sid, purok, priority_group) if schedule else []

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
    text = data.decode("utf-8-sig", errors="replace")
    return [[c.strip() for c in r] for r in csv.reader(io.StringIO(text))]


def read_xlsx_file(data: bytes) -> List[List[str]]:
    ws = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
    rows = []
    for r in ws.iter_rows(values_only=True):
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


def normalize_date(v: str) -> str:
    v = v.strip()
    if not v:
        return ""
    if v.replace(".", "", 1).isdigit() and float(v) > 20000:
        return (datetime(1899, 12, 30) + timedelta(days=int(float(v)))).strftime("%Y-%m-%d")
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return ""


@app.get("/import", response_class=HTMLResponse, include_in_schema=False)
def import_get(request: Request):
    u, resp = require_html_user(request)
    if resp:
        return resp
    return render(request, "import.html", {"error": "", "result": None}, active_page="import")


@app.post("/import", response_class=HTMLResponse, include_in_schema=False)
async def import_post(
    request: Request,
    type: str = Form(""),
    file: Optional[UploadFile] = File(None),
):
    u, resp = require_html_user(request)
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
        ext = (file.filename or "").rsplit(".", 1)[-1].lower()
        rows = None
        try:
            if ext == "csv":
                rows = read_csv_file(data)
            elif ext == "xlsx":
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
            get_col = lambda r, name: r[idx[name]].strip() if name in idx and idx[name] < len(r) else ""
            imported = dups = incomplete = 0
            problems = []
            for i, row in enumerate(rows[1:], start=2):
                try:
                    if kind == "households":
                        no, head, addr = get_col(row, "household_no"), get_col(row, "head_name"), get_col(row, "address")
                        if not (no or head or addr):
                            continue
                        if not (no and head and addr):
                            incomplete += 1
                            problems.append(f"Row {i}: incomplete (household_no, head_name, and address are required).")
                            continue
                        if query("SELECT id FROM households WHERE household_no = %s", (no,), one=True):
                            dups += 1
                            problems.append(f"Row {i}: duplicate household number {no} (skipped).")
                            continue
                        insert(
                            "INSERT INTO households (household_no, head_name, address) VALUES (%s, %s, %s)",
                            (no, head, addr),
                        )
                        imported += 1
                    else:
                        name = get_col(row, "full_name")
                        bd_raw = get_col(row, "birthdate")
                        sex = get_col(row, "sex").capitalize()
                        contact = get_col(row, "contact") or None
                        addr = normalize_purok_address(get_col(row, "address"))
                        hno = get_col(row, "household_no")
                        email_val = get_col(row, "email") or None
                        pg_val = get_col(row, "priority_group") or "General"
                        if pg_val not in PRIORITY_GROUPS:
                            pg_val = "General"
                        allergies_val = get_col(row, "allergies") or None

                        if not (name or bd_raw or sex or addr or contact):
                            continue
                        bd = normalize_date(bd_raw)
                        bd_obj = parse_date_obj(bd)
                        if not name or not bd_obj or bd_obj > date.today() or sex not in ("Male", "Female") or not addr:
                            incomplete += 1
                            problems.append(f"Row {i}: incomplete or invalid (needs name, valid past birthdate, Male/Female, and address).")
                            continue
                        if email_val and not is_valid_email(email_val):
                            email_val = None
                        hid = None
                        if hno:
                            h = query("SELECT id FROM households WHERE household_no = %s", (hno,), one=True)
                            if not h:
                                incomplete += 1
                                problems.append(f"Row {i}: household number {hno} not found.")
                                continue
                            hid = h["id"]
                        name = clean_name(name)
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

    return render(request, "import.html", {"error": error, "result": result}, active_page="import")


def _csv_safe(v: Any) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s and s[0] in "=+-@\t\r" else s


@app.get("/export/{kind}", include_in_schema=False)
def export_csv(request: Request, kind: str):
    u, resp = require_html_user(request)
    if resp:
        return resp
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
                "follow_up_date",
            ],
            "SELECT p.full_name, v.visit_date, v.reason, v.attending_provider, v.bp, "
            "v.temperature, v.weight_kg, v.diagnosis, v.treatment, v.disposition, v.follow_up_date "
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


@app.post("/change-password", response_class=HTMLResponse, include_in_schema=False)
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
    elif new != confirm:
        error = "The new password and the confirmation do not match."
    else:
        run("UPDATE users SET password = %s WHERE id = %s", (make_password(new), u["id"]))
        flash(request, "Password changed.", "msg")
        return RedirectResponse("/change-password", status_code=303)
    return render(request, "change_password.html", {"error": error}, active_page="change_password")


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
    codes = query("SELECT id, code, is_used, used_by, created_at FROM staff_codes ORDER BY created_at DESC LIMIT 20")
    return render(
        request,
        "manage_staff.html",
        {
            "active_staff": active_staff,
            "archived_staff": archived_staff,
            "q": q_clean,
            "codes": codes,
        },
        active_page="manage_staff",
    )


@app.post("/admin/staff", include_in_schema=False)
def manage_staff_post(
    request: Request,
    action: str = Form(""),
    user_id: int = Form(0),
):
    u, resp = require_html_admin(request)
    if resp:
        return resp

    if action == "generate_code":
        new_code = "BYG-" + secrets.token_hex(3).upper()
        insert("INSERT INTO staff_codes (code) VALUES (%s)", (new_code,))
        flash(request, f"New one-time Staff Code generated: {new_code}", "msg")
    elif user_id == u["id"] and action in ("deactivate", "delete"):
        flash(request, "You cannot deactivate or delete your own Admin account.", "error")
    elif action == "deactivate":
        run(
            "UPDATE users SET status = 'Inactive', archived_at = %s WHERE id = %s",
            (now_str(), user_id),
        )
        flash(request, "Staff account moved to Deactivated Archive.", "msg")
    elif action == "reactivate":
        run("UPDATE users SET status = 'Active', archived_at = NULL WHERE id = %s", (user_id,))
        flash(request, "Staff account reactivated! They can now sign in again.", "msg")
    elif action == "delete":
        run("DELETE FROM users WHERE id = %s AND LOWER(status) != 'active'", (user_id,))
        flash(request, "Archived staff account permanently deleted.", "msg")
    return RedirectResponse("/admin/staff", status_code=303)


# ==============================================================================
# Swagger UI (/docs) JSON API Endpoints
# ==============================================================================
@app.post(
    "/api/public/register",
    status_code=status.HTTP_201_CREATED,
    tags=["Public Registration"],
    summary="Public resident online self-registration",
)
def api_public_register(payload: PublicResidentRegisterRequest):
    dup = query(
        "SELECT id, verification_status FROM patients "
        "WHERE LOWER(full_name) = LOWER(%s) AND birthdate = %s LIMIT 1",
        (payload.full_name, payload.birthdate.isoformat()),
        one=True,
    )
    if dup:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Resident '{payload.full_name}' (born {payload.birthdate.isoformat()}) is already registered (status: {dup['verification_status']}).",
        )

    pid = insert(
        """
        INSERT INTO patients
        (household_id, full_name, birthdate, sex, contact, address, email,
         verification_status, priority_group, allergies)
        VALUES (NULL, %s, %s, %s, %s, %s, %s, 'Pending', %s, %s)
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
        ),
    )
    return {
        "id": pid,
        "full_name": payload.full_name,
        "birthdate": payload.birthdate.isoformat(),
        "address": payload.purok,
        "priority_group": payload.priority_group,
        "verification_status": "Pending",
        "message": "Registration submitted and awaiting Barangay Bayog Health Center staff verification.",
    }


@app.put(
    "/api/patients/{patient_id}/verify",
    tags=["Patients"],
    summary="Approve or reject a pending resident registration",
)
def api_verify_patient(
    patient_id: int,
    payload: PatientVerifyRequest,
    current_user: Dict[str, Any] = Depends(require_api_user),
):
    patient = query("SELECT id, full_name, verification_status FROM patients WHERE id = %s", (patient_id,), one=True)
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found.")

    reason = payload.rejection_reason if payload.status == "Rejected" else None
    run(
        "UPDATE patients SET verification_status = %s, rejection_reason = %s WHERE id = %s",
        (payload.status, reason, patient_id),
    )
    return {
        "id": patient_id,
        "full_name": patient["full_name"],
        "verification_status": payload.status,
        "rejection_reason": reason,
        "verified_by": current_user["full_name"],
    }


@app.get(
    "/api/schedules/{schedule_id}/queue",
    tags=["Schedule Queue"],
    summary="Get schedule attendance queue and live counts",
)
def api_get_schedule_queue(
    schedule_id: int,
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
                "sex": r["sex"],
                "address": r["address"],
                "priority_group": r["priority_group"],
                "allergies": r["allergies"],
                "status": r["status"],
                "checked_in_at": str(r["checked_in_at"]) if r["checked_in_at"] else None,
                "completed_at": str(r["completed_at"]) if r["completed_at"] else None,
                "completed_by": r["completed_by"],
                "visit_id": r["visit_id"],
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
        },
        "counts": counts,
        "queue": serialized,
    }


@app.post(
    "/api/schedules/{schedule_id}/queue/{patient_id}/complete",
    tags=["Schedule Queue"],
    summary="Mark a queued patient's check-up as Done and auto-log clinical visit",
)
def api_complete_schedule_checkup(
    schedule_id: int,
    patient_id: int,
    payload: CompleteCheckupRequest,
    current_user: Dict[str, Any] = Depends(require_api_user),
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
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=msg)

    return {
        "attendance_id": att["id"],
        "schedule_id": schedule_id,
        "patient_id": patient_id,
        "status": "Done",
        "visit_id": visit_id,
        "completed_by": current_user["full_name"],
        "message": msg,
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting Barangay Bayog Health Center (FastAPI) at http://localhost:8000")
    print("Swagger UI available at http://localhost:8000/docs")
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
