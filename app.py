import csv, io, re, secrets, smtplib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from functools import wraps

import bcrypt
import openpyxl
import pymysql
import pymysql.cursors
import requests
from flask import (Flask, Response, flash, g, redirect, render_template,
                   request, session, url_for)

# ---------- Settings ----------
DB = dict(host="localhost", user="root", password="", database="bayog_health", charset="utf8mb4")

# Gmail OTP Settings
GMAIL_SENDER = "cataagcarlo3@gmail.com"
GMAIL_APP_PASSWORD = "vevepaphcascrtuw"

# SMS OTP Settings (Semaphore API - kung naa api ibutang ari naa man bayad)
SEMAPHORE_API_KEY = ""

app = Flask(__name__)
app.secret_key = "bayog-health-center-secret"


# ---------- Email & SMS OTP helpers ----------
def send_otp_email(to_email, otp_code):
    msg = EmailMessage()
    msg["Subject"] = "Bayog Health Center - Password Reset OTP"
    msg["From"] = GMAIL_SENDER
    msg["To"] = to_email
    msg.set_content(
        f"Hello,\n\n"
        f"Your 6-digit OTP code for resetting your Bayog Health Center password is:\n\n"
        f"{otp_code}\n\n"
        f"This code will expire in 5 minutes.\n"
        f"If you did not request this, please ignore this email."
    )
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
        smtp.login(GMAIL_SENDER, GMAIL_APP_PASSWORD)
        smtp.send_message(msg)


def send_otp_sms(mobile_number, otp_code):
    url = "https://api.semaphore.co/api/v4/messages"
    payload = {
        "apikey": SEMAPHORE_API_KEY,
        "number": mobile_number,
        "message": f"Bayog Health Center OTP: {otp_code}. Valid for 5 minutes."
    }
    res = requests.post(url, data=payload, timeout=15)
    res.raise_for_status()


# ---------- Database helpers ----------
def get_db():
    if "db" not in g:
        g.db = pymysql.connect(cursorclass=pymysql.cursors.DictCursor, autocommit=True, **DB)
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def query(sql, args=(), one=False):
    with get_db().cursor() as c:
        c.execute(sql, args or None)
        return c.fetchone() if one else c.fetchall()


def run(sql, args=()):
    with get_db().cursor() as c:
        c.execute(sql, args or None)
        return c.rowcount


# ---------- Passwords ----------
def check_password(plain, stored):
    try:
        return bcrypt.checkpw(plain.encode(), stored.replace("$2y$", "$2b$").encode())
    except ValueError:
        return False


def make_password(plain):
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode().replace("$2b$", "$2y$")


# ---------- Login & Admin guard ----------
def login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if "user_id" not in session:
            return redirect(url_for("login"))
        u = query("SELECT status, role FROM users WHERE id = %s", (session["user_id"],), one=True)
        if not u or (u["status"] or "").strip().lower() != "active":
            session.clear()
            return render_template("login.html", error="Your account has been deactivated by the Admin.", mode="login")
        session["role"] = u["role"]
        return view(*a, **kw)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if "user_id" not in session:
            return redirect(url_for("login"))
        if (session.get("role") or "").lower() != "admin":
            flash("Admin access only.", "msg")
            return redirect(url_for("dashboard"))
        return view(*a, **kw)
    return wrapper


# ---------- Template filters ----------
@app.template_filter("t12")
def t12(v):
    if v is None:
        return ""
    if isinstance(v, timedelta):
        secs = int(v.total_seconds())
        h, m = (secs // 3600) % 24, (secs % 3600) // 60
    else:
        h, m = v.hour, v.minute
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


@app.template_filter("hhmm")
def hhmm(v):
    if isinstance(v, timedelta):
        secs = int(v.total_seconds())
        return f"{(secs // 3600) % 24:02d}:{(secs % 3600) // 60:02d}"
    return ""


@app.template_filter("longdate")
def longdate(d):
    return f"{d.strftime('%B')} {d.day}, {d.year}"


@app.context_processor
def inject():
    d = date.today()
    return {"today_text": f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year}"}


def clean_name(name):
    return re.sub(r"\s*,\s*", ", ", re.sub(r"\s+", " ", name.strip()))


# ---------- Login / Sign Up / Forgot Password with OTP / Logout ----------
@app.route("/")
def home():
    return redirect(url_for("dashboard" if "user_id" in session else "login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = query(
            "SELECT id, password, full_name, status, role FROM users WHERE username = %s",
            (username,), one=True
        )
        if user and check_password(password, user["password"]):
            if (user["status"] or "").strip().lower() != "active":
                error = "This account has been deactivated because the staff member is no longer active."
            else:
                session.clear()
                session["user_id"] = user["id"]
                session["full_name"] = user["full_name"]
                session["role"] = user["role"]
                return redirect(url_for("dashboard"))
        else:
            error = "Wrong username or password."
    return render_template("login.html", error=error, mode="login")


@app.route("/register", methods=["GET", "POST"])
def register():
    error = ""
    form_data = {}
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        staff_code = request.form.get("staff_code", "").strip().upper()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        form_data = {
            "full_name": full_name,
            "username": username,
            "email": email,
            "phone": phone,
        }

        code_row = query(
            "SELECT id, is_used FROM staff_codes WHERE code = %s",
            (staff_code,), one=True
        ) if staff_code else None

        if not full_name or not username or not email or not phone or not staff_code or not password:
            error = "Please fill in all fields (including the Staff Code)."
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
                "INSERT INTO users (username, password, full_name, email, phone, status, role) VALUES (%s, %s, %s, %s, %s, 'Active', 'Staff')",
                (username, make_password(password), full_name, email, phone)
            )
            run(
                "UPDATE staff_codes SET is_used = 1, used_by = %s WHERE id = %s",
                (username, code_row["id"])
            )
            return render_template("login.html", success="Account created! You can now sign in.", mode="login")
    return render_template("login.html", error=error, mode="register", form_data=form_data)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    error = ""
    if request.method == "POST":
        step = request.form.get("step", "request")

        if step == "request":
            contact = request.form.get("contact", "").strip()
            if not contact:
                error = "Please enter your registered email or mobile number."
            else:
                user = query(
                    "SELECT id, username, email, phone FROM users WHERE LOWER(email) = LOWER(%s) OR phone = %s LIMIT 1",
                    (contact, contact), one=True
                )
                if not user:
                    error = "No account found with that email or mobile number."
                else:
                    otp = f"{secrets.randbelow(1000000):06d}"
                    use_sms = contact.isdigit() and bool(SEMAPHORE_API_KEY) and bool(user.get("phone"))

                    if use_sms:
                        target = user["phone"].strip()
                        try:
                            send_otp_sms(target, otp)
                        except Exception as e:
                            print(f"[OTP SMS Error]: {e}")
                            error = "Failed to send OTP SMS. Please check your SMS API key or credits."
                            return render_template("login.html", error=error, mode="forgot")
                        sent_msg = f"A 6-digit OTP has been sent via SMS to {target}. Valid for 5 minutes."
                    else:
                        if not user.get("email"):
                            error = "This account does not have a registered email address for OTP."
                            return render_template("login.html", error=error, mode="forgot")
                        target = user["email"].strip()
                        try:
                            send_otp_email(target, otp)
                        except Exception as e:
                            print(f"[OTP Email Error]: {e}")
                            error = "Failed to send OTP email. Please check your internet connection or Gmail settings."
                            return render_template("login.html", error=error, mode="forgot")
                        sent_msg = f"A 6-digit OTP has been sent to your Gmail ({target}). Valid for 5 minutes."

                    session["reset_user_id"] = user["id"]
                    session["reset_otp"] = otp
                    session["reset_contact"] = target
                    session["reset_otp_expires"] = (datetime.now() + timedelta(minutes=5)).timestamp()
                    return render_template(
                        "login.html",
                        mode="verify_otp",
                        contact=target,
                        success=sent_msg
                    )

        elif step == "verify":
            entered_otp = request.form.get("otp", "").strip()
            new_pass = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")

            if "reset_user_id" not in session or "reset_otp" not in session or "reset_otp_expires" not in session:
                return render_template("login.html", mode="forgot", error="Session expired. Please request a new OTP.")

            if datetime.now().timestamp() > session["reset_otp_expires"]:
                session.pop("reset_user_id", None)
                session.pop("reset_otp", None)
                session.pop("reset_contact", None)
                session.pop("reset_otp_expires", None)
                return render_template("login.html", mode="forgot", error="OTP has expired. Please request a new one.")

            if entered_otp != session["reset_otp"]:
                return render_template(
                    "login.html",
                    mode="verify_otp",
                    contact=session.get("reset_contact", ""),
                    error="Invalid OTP code. Please try again."
                )
            elif len(new_pass) < 8:
                return render_template(
                    "login.html",
                    mode="verify_otp",
                    contact=session.get("reset_contact", ""),
                    error="New password must be at least 8 characters."
                )
            elif new_pass != confirm:
                return render_template(
                    "login.html",
                    mode="verify_otp",
                    contact=session.get("reset_contact", ""),
                    error="Passwords do not match."
                )
            else:
                run("UPDATE users SET password = %s WHERE id = %s",
                    (make_password(new_pass), session["reset_user_id"]))
                u = query("SELECT username FROM users WHERE id = %s", (session["reset_user_id"],), one=True)
                uname = u["username"] if u else "your account"
                session.pop("reset_user_id", None)
                session.pop("reset_otp", None)
                session.pop("reset_contact", None)
                session.pop("reset_otp_expires", None)
                return render_template(
                    "login.html",
                    success=f"Password reset successful for username: {uname}! You can now sign in.",
                    mode="login"
                )

    return render_template("login.html", error=error, mode="forgot")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- Dashboard ----------
@app.route("/dashboard")
@login_required
def dashboard():
    today = date.today()
    month = today.strftime("%Y-%m")
    stats = {
        "visits_today": query("SELECT COUNT(*) AS n FROM visits WHERE visit_date = %s", (today,), one=True)["n"],
        "visits_month": query("SELECT COUNT(*) AS n FROM visits WHERE DATE_FORMAT(visit_date, '%%Y-%%m') = %s", (month,), one=True)["n"],
        "patients": query("SELECT COUNT(*) AS n FROM patients", one=True)["n"],
        "households": query("SELECT COUNT(*) AS n FROM households", one=True)["n"],
        "upcoming": query("SELECT COUNT(*) AS n FROM schedules WHERE status = 'Active' AND sched_date >= %s", (today,), one=True)["n"],
    }
    nxt = query("SELECT service, doctor, sched_date, sched_time, place FROM schedules "
                "WHERE status = 'Active' AND sched_date >= %s ORDER BY sched_date, sched_time LIMIT 5", (today,))
    recent = query("SELECT v.visit_date, v.reason, p.full_name FROM visits v JOIN patients p ON p.id = v.patient_id "
                   "ORDER BY v.visit_date DESC, v.id DESC LIMIT 5")
    return render_template("dashboard.html", s=stats, nxt=nxt, recent=recent)


# ---------- Patients ----------
@app.route("/patients", methods=["GET", "POST"])
@login_required
def patients():
    error = ""
    if request.method == "POST":
        full_name = clean_name(request.form.get("full_name", ""))
        birthdate = request.form.get("birthdate", "")
        sex = request.form.get("sex", "")
        contact = request.form.get("contact", "").strip()
        try:
            purok = int(request.form.get("purok") or 0)
        except ValueError:
            purok = 0
        address = f"Purok {purok}, Brgy. Bayog" if 1 <= purok <= 10 else ""
        hid = request.form.get("household_id") or None

        if not full_name or not birthdate or not sex or not address:
            error = "Please fill in the name, birthdate, sex, and purok."
        else:
            found = query("SELECT full_name, birthdate FROM patients WHERE full_name = %s LIMIT 1", (full_name,), one=True)
            if found:
                error = f"This name is already recorded: {found['full_name']} (born {found['birthdate']}). It was not added again."
            else:
                run("INSERT INTO patients (household_id, full_name, birthdate, sex, contact, address) VALUES (%s,%s,%s,%s,%s,%s)",
                    (hid, full_name, birthdate, sex, contact, address))
                flash("Patient added.", "msg")
                return redirect(url_for("patients"))

    search = request.args.get("search", "").strip()
    rows = query("SELECT id, full_name, birthdate, sex, contact FROM patients WHERE full_name LIKE %s ORDER BY full_name LIMIT 100",
                 (f"%{search}%",))
    households = query("SELECT id, household_no, head_name FROM households ORDER BY household_no")
    return render_template("patients.html", error=error, rows=rows, households=households, search=search)


@app.route("/patients/<int:pid>", methods=["GET", "POST"])
@login_required
def patient_view(pid):
    patient = query("SELECT * FROM patients WHERE id = %s", (pid,), one=True)
    if not patient:
        return render_template("patient_view.html", patient=None, visits=[], error="Patient not found.")
    error = ""
    if request.method == "POST":
        visit_date = request.form.get("visit_date", "")
        reason = request.form.get("reason", "").strip()
        if not visit_date or not reason:
            error = "Please fill in the date and the reason for the visit."
        else:
            run("INSERT INTO visits (patient_id, visit_date, reason) VALUES (%s,%s,%s)", (pid, visit_date, reason))
            flash("Visit recorded.", "msg")
            return redirect(url_for("patient_view", pid=pid))
    visits = query("SELECT visit_date, reason FROM visits WHERE patient_id = %s ORDER BY visit_date DESC, id DESC", (pid,))
    return render_template("patient_view.html", patient=patient, visits=visits, error=error, today=date.today().isoformat())


# ---------- Schedules ----------
@app.route("/schedules", methods=["GET", "POST"])
@login_required
def schedules():
    error = ""
    if request.method == "POST":
        action = request.form.get("action", "")
        sid = int(request.form.get("id") or 0)
        if action == "cancel":
            run("UPDATE schedules SET status = 'Cancelled' WHERE id = %s", (sid,))
            flash("Schedule cancelled.", "msg")
            return redirect(url_for("schedules"))
        f = {k: request.form.get(k, "").strip() for k in ("service", "doctor", "sched_date", "sched_time", "place")}
        if not all(f.values()):
            error = "Please fill in all the boxes."
        elif action == "update":
            run("UPDATE schedules SET service=%s, doctor=%s, sched_date=%s, sched_time=%s, place=%s WHERE id=%s",
                (f["service"], f["doctor"], f["sched_date"], f["sched_time"], f["place"], sid))
            flash("Schedule updated.", "msg")
            return redirect(url_for("schedules"))
        else:
            run("INSERT INTO schedules (service, doctor, sched_date, sched_time, place) VALUES (%s,%s,%s,%s,%s)",
                (f["service"], f["doctor"], f["sched_date"], f["sched_time"], f["place"]))
            flash("Schedule added.", "msg")
            return redirect(url_for("schedules"))

    edit = None
    if request.args.get("edit"):
        edit = query("SELECT * FROM schedules WHERE id = %s", (int(request.args["edit"]),), one=True)
    rows = query("SELECT * FROM schedules ORDER BY sched_date DESC, sched_time DESC")
    return render_template("schedules.html", error=error, edit=edit, rows=rows)


# ---------- Notices ----------
@app.route("/notices", methods=["GET", "POST"])
@login_required
def notices():
    error = ""
    sid = int(request.values.get("schedule") or request.values.get("schedule_id") or 0)
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)

    if request.method == "POST":
        action = request.form.get("action", "")
        if action == "prepare":
            if not schedule or schedule["status"] != "Active":
                error = "Please choose an Active schedule."
            else:
                run("INSERT IGNORE INTO notices (schedule_id, household_id) SELECT %s, id FROM households", (sid,))
                flash("Notices are ready for all households.", "msg")
                return redirect(url_for("notices", schedule=sid))
        elif action == "toggle":
            run("UPDATE notices SET received = 1 - received WHERE id = %s AND schedule_id = %s",
                (int(request.form.get("notice_id") or 0), sid))
            return redirect(url_for("notices", schedule=sid))

    all_schedules = query("SELECT id, service, sched_date, status FROM schedules ORDER BY sched_date DESC")
    rows, received = [], 0
    if schedule:
        rows = query("SELECT n.id, n.received, h.household_no, h.head_name, h.address FROM notices n "
                     "JOIN households h ON h.id = n.household_id WHERE n.schedule_id = %s ORDER BY h.household_no", (sid,))
        received = sum(1 for r in rows if r["received"])
    return render_template("notices.html", error=error, sid=sid, schedule=schedule,
                           all_schedules=all_schedules, rows=rows, received=received)


@app.route("/notices/print/<int:sid>")
@login_required
def notice_print(sid):
    schedule = query("SELECT * FROM schedules WHERE id = %s", (sid,), one=True)
    rows = query("SELECT h.household_no, h.head_name, h.address FROM notices n JOIN households h ON h.id = n.household_id "
                 "WHERE n.schedule_id = %s ORDER BY h.household_no", (sid,)) if schedule else []
    return render_template("notice_print.html", schedule=schedule, rows=rows, sid=sid)


# ---------- Import ----------
def read_csv_file(data):
    text = data.decode("utf-8-sig", errors="replace")
    return [[c.strip() for c in r] for r in csv.reader(io.StringIO(text))]


def read_xlsx_file(data):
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


def normalize_date(v):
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


@app.route("/import", methods=["GET", "POST"])
@login_required
def import_records():
    error, result = "", None
    if request.method == "POST":
        kind = request.form.get("type", "")
        f = request.files.get("file")
        data = f.read() if f and f.filename else b""
        if kind not in ("households", "patients"):
            error = "Please choose what to import."
        elif not data:
            error = "Please choose a file."
        elif len(data) > 2 * 1024 * 1024:
            error = "The file is too big. Maximum is 2 MB."
        else:
            ext = f.filename.rsplit(".", 1)[-1].lower()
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
                error = "Could not read the file, or the file is empty. If it is an Excel file, try saving it as CSV."
            if not error:
                header = [h.strip().lower().replace(" ", "_") for h in rows[0]]
                required = ["household_no", "head_name", "address"] if kind == "households" \
                    else ["full_name", "birthdate", "sex", "address"]
                missing = [c for c in required if c not in header]
                if missing:
                    error = "The first row is missing these column names: " + ", ".join(missing)
            if not error:
                idx = {h: i for i, h in enumerate(header)}
                get = lambda row, name: row[idx[name]].strip() if name in idx and idx[name] < len(row) else ""
                imported = dups = incomplete = 0
                problems = []
                for i, row in enumerate(rows[1:], start=2):
                    try:
                        if kind == "households":
                            no, head, addr = get(row, "household_no"), get(row, "head_name"), get(row, "address")
                            if not (no or head or addr):
                                continue
                            if not (no and head and addr):
                                incomplete += 1
                                problems.append(f"Row {i}: incomplete (household_no, head_name, and address are all needed).")
                                continue
                            if query("SELECT id FROM households WHERE household_no = %s", (no,), one=True):
                                dups += 1
                                problems.append(f"Row {i}: duplicate household number {no} (skipped).")
                                continue
                            run("INSERT INTO households (household_no, head_name, address) VALUES (%s,%s,%s)", (no, head, addr))
                            imported += 1
                        else:
                            name, bd_raw = get(row, "full_name"), get(row, "birthdate")
                            sex = get(row, "sex").capitalize()
                            contact, addr, hno = get(row, "contact"), get(row, "address"), get(row, "household_no")
                            if not (name or bd_raw or sex or addr or contact):
                                continue
                            bd = normalize_date(bd_raw)
                            if not name or not bd or sex not in ("Male", "Female") or not addr:
                                incomplete += 1
                                problems.append(f"Row {i}: incomplete or wrong (needs name, valid birthdate, Male/Female, and address).")
                                continue
                            hid = None
                            if hno:
                                h = query("SELECT id FROM households WHERE household_no = %s", (hno,), one=True)
                                if not h:
                                    incomplete += 1
                                    problems.append(f"Row {i}: household number {hno} was not found. Import households first.")
                                    continue
                                hid = h["id"]
                            name = clean_name(name)
                            if query("SELECT id FROM patients WHERE full_name = %s", (name,), one=True):
                                dups += 1
                                problems.append(f"Row {i}: {name} is already recorded (skipped).")
                                continue
                            run("INSERT INTO patients (household_id, full_name, birthdate, sex, contact, address) VALUES (%s,%s,%s,%s,%s,%s)",
                                (hid, name, bd, sex, contact, addr))
                            imported += 1
                    except pymysql.MySQLError:
                        incomplete += 1
                        problems.append(f"Row {i}: could not be saved (a value may be too long).")
                result = dict(imported=imported, duplicates=dups, incomplete=incomplete, problems=problems)
    return render_template("import.html", error=error, result=result)


# ---------- Export ----------
def safe(v):
    v = "" if v is None else str(v)
    return "'" + v if v and v[0] in "=+-@\t\r" else v


@app.route("/export/<kind>")
@login_required
def export(kind):
    sets = {
        "patients": (["full_name", "birthdate", "sex", "address", "contact", "household_no"],
                     "SELECT p.full_name, p.birthdate, p.sex, p.address, p.contact, h.household_no FROM patients p "
                     "LEFT JOIN households h ON h.id = p.household_id ORDER BY p.full_name"),
        "households": (["household_no", "head_name", "address"],
                       "SELECT household_no, head_name, address FROM households ORDER BY household_no"),
        "visits": (["patient", "visit_date", "reason"],
                   "SELECT p.full_name, v.visit_date, v.reason FROM visits v JOIN patients p ON p.id = v.patient_id "
                   "ORDER BY v.visit_date DESC, v.id DESC"),
    }
    if kind not in sets:
        return "Please choose what to export.", 400
    head, sql = sets[kind]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(head)
    for r in query(sql):
        w.writerow([safe(v) for v in r.values()])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{kind}_{date.today()}.csv"'})


# ---------- Change password ----------
@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    error = ""
    if request.method == "POST":
        cur, new, conf = request.form.get("current", ""), request.form.get("new", ""), request.form.get("confirm", "")
        user = query("SELECT password FROM users WHERE id = %s", (session["user_id"],), one=True)
        if not check_password(cur, user["password"]):
            error = "Your current password is wrong."
        elif len(new) < 8:
            error = "The new password must be at least 8 characters."
        elif new != conf:
            error = "The new password and the confirmation do not match."
        else:
            run("UPDATE users SET password = %s WHERE id = %s", (make_password(new), session["user_id"]))
            flash("Password changed.", "msg")
            return redirect(url_for("change_password"))
    return render_template("change_password.html", error=error)


# ---------- Admin: Manage Staff & Deactivated Archive ----------
@app.route("/admin/staff", methods=["GET", "POST"])
@login_required
@admin_required
def manage_staff():
    if request.method == "POST":
        action = request.form.get("action", "")
        target_id = int(request.form.get("user_id") or 0)

        if action == "generate_code":
            new_code = "BYG-" + secrets.token_hex(3).upper()
            run("INSERT INTO staff_codes (code) VALUES (%s)", (new_code,))
            flash(f"New one-time Staff Code generated: {new_code}", "msg")
        elif target_id == session["user_id"] and action in ("deactivate", "delete"):
            flash("You cannot deactivate or delete your own Admin account.", "msg")
        elif action == "deactivate":
            run("UPDATE users SET status = 'Inactive', archived_at = NOW() WHERE id = %s", (target_id,))
            flash("Staff account moved to Deactivated Archive.", "msg")
        elif action == "reactivate":
            run("UPDATE users SET status = 'Active', archived_at = NULL WHERE id = %s", (target_id,))
            flash("Staff account reactivated! They can now sign in again.", "msg")
        elif action == "delete":
            run("DELETE FROM users WHERE id = %s AND LOWER(status) != 'active'", (target_id,))
            flash("Archived staff account permanently deleted.", "msg")
        return redirect(url_for("manage_staff"))

    q = request.args.get("q", "").strip()
    if q:
        like_q = f"%{q}%"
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

    return render_template(
        "manage_staff.html",
        active_staff=active_staff,
        archived_staff=archived_staff,
        q=q,
        codes=codes,
    )


if __name__ == "__main__":
    print("Open http://localhost:5000 on this PC, or use your IPv4 address on other devices")
    app.run(host="0.0.0.0", port=5000, debug=False)
