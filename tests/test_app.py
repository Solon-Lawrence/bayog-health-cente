"""
Permanent self-terminating automated test suite for Barangay Bayog Health Center.

Runs against an isolated temporary SQLite database (NEVER touches bayog_health.db,
.env, or .secret_key). Uses FastAPI TestClient when httpx is installed, and falls
back to a built-in thread-safe ASGI client when httpx is absent.

Run:
    .\\.venv\\Scripts\\python.exe tests\\test_app.py
    .\\.venv\\Scripts\\python.exe -m unittest tests/test_app.py -v
"""

import asyncio
import base64
import concurrent.futures
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

# Isolate database BEFORE importing database / main
_TMP_DIR = tempfile.TemporaryDirectory(prefix="bayog_test_")
_TMP_DB = os.path.join(_TMP_DIR.name, "test_bayog.db")
os.environ["BAYOG_DB_MODE"] = "sqlite"
os.environ["DB_MODE"] = "sqlite"
os.environ["SQLITE_PATH"] = _TMP_DB

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import database  # noqa: E402
import main  # noqa: E402

try:
    import httpx as _httpx  # noqa: F401
    from fastapi.testclient import TestClient as _FastAPITestClient
except Exception:
    _FastAPITestClient = None


class _ASGIResponse:
    def __init__(self, status_code: int, headers: dict, body: bytes):
        self.status_code = status_code
        self.headers = headers
        self.content = body
        self.text = body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class _FallbackASGITestClient:
    """Thread-safe ASGI TestClient fallback exercising the full FastAPI/Starlette middleware stack."""

    def __init__(self, app, client_ip: str = "127.0.0.1"):
        self.app = app
        self.client_ip = client_ip
        self.cookies: dict = {}

    def request(
        self,
        method: str,
        url: str,
        *,
        data=None,
        json_body=None,
        auth=None,
        headers=None,
        follow_redirects: bool = True,
        files=None,
    ) -> _ASGIResponse:
        parts = urlsplit(url)
        path = parts.path or "/"
        qs = parts.query.encode("utf-8")
        req_headers = [(b"host", b"testserver")]
        body = b""

        if auth is not None:
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
            req_headers.append((b"authorization", f"Basic {token}".encode("ascii")))

        for hk, hv in (headers or {}).items():
            req_headers.append((hk.lower().encode("latin-1"), str(hv).encode("latin-1")))

        if self.cookies:
            cookie_hdr = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            req_headers.append((b"cookie", cookie_hdr.encode("utf-8")))

        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            req_headers.append((b"content-type", b"application/json"))
        elif files is not None:
            boundary = "----bayogtestboundary"
            buf = b""
            for k, v in (data or {}).items():
                buf += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8")
            for k, (fname, fbytes, ftype) in files.items():
                buf += (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                    f"Content-Type: {ftype}\r\n\r\n"
                ).encode("utf-8") + fbytes + b"\r\n"
            body = buf + f"--{boundary}--\r\n".encode("utf-8")
            req_headers.append((b"content-type", f"multipart/form-data; boundary={boundary}".encode("ascii")))
        elif data is not None:
            body = urlencode(data, doseq=True).encode("utf-8")
            req_headers.append((b"content-type", b"application/x-www-form-urlencoded"))

        req_headers.append((b"content-length", str(len(body)).encode("ascii")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": qs,
            "headers": req_headers,
            "client": (self.client_ip, 50000),
            "server": ("testserver", 80),
        }

        async def _call():
            sent = False
            status_code = 500
            raw_hdrs = []
            chunks = []

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def send(msg):
                nonlocal status_code, raw_hdrs
                if msg["type"] == "http.response.start":
                    status_code = msg["status"]
                    raw_hdrs = msg.get("headers", [])
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await self.app(scope, receive, send)
            return status_code, raw_hdrs, b"".join(chunks)

        status_code, raw_headers, resp_body = asyncio.run(_call())
        headers_dict = {}
        for k, v in raw_headers:
            ks = k.decode("latin-1").lower()
            vs = v.decode("latin-1")
            if ks == "set-cookie":
                sc = SimpleCookie()
                sc.load(vs)
                for ck, morsel in sc.items():
                    if morsel["max-age"] == "0" or morsel.value == "":
                        self.cookies.pop(ck, None)
                    else:
                        self.cookies[ck] = morsel.value
            headers_dict[ks] = vs

        resp = _ASGIResponse(status_code, headers_dict, resp_body)
        if follow_redirects and status_code in (301, 302, 303, 307, 308) and "location" in headers_dict:
            next_method = "GET" if status_code in (301, 302, 303) else method
            return self.request(next_method, headers_dict["location"], auth=auth, follow_redirects=True)
        return resp

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        if "json" in kw:
            kw["json_body"] = kw.pop("json")
        return self.request("POST", url, **kw)

    def put(self, url, **kw):
        if "json" in kw:
            kw["json_body"] = kw.pop("json")
        return self.request("PUT", url, **kw)


def make_client(client_ip: str = "127.0.0.1"):
    if _FastAPITestClient is not None:
        return _FastAPITestClient(main.app)
    return _FallbackASGITestClient(main.app, client_ip=client_ip)


def extract_csrf(resp_text: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp_text) or re.search(
        r'name="csrf-token"\s+content="([^"]+)"', resp_text
    )
    if not m:
        raise AssertionError("Could not find csrf_token in HTML response.")
    return m.group(1)


def decode_session_cookie(client) -> str:
    raw = client.cookies.get("session", "")
    if not raw:
        return ""
    payload_b64 = raw.split(".")[0]
    pad = "=" * (-len(payload_b64) % 4)
    return base64.b64decode(payload_b64 + pad).decode("utf-8", errors="replace")


def login_html_client(username: str, password: str, ip: str = "10.0.1.1"):
    cli = make_client(client_ip=ip)
    r_get = cli.get("/login")
    csrf = extract_csrf(r_get.text)
    r_post = cli.post(
        "/login",
        data={"csrf_token": csrf, "username": username, "password": password},
        follow_redirects=False,
    )
    assert r_post.status_code == 303, f"Login failed for {username}: {r_post.status_code}"
    r_dash = cli.get("/dashboard")
    return cli, extract_csrf(r_dash.text)


class BayogHealthCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        database.init_db()
        cls.admin_auth = ("admin", "admin1234")
        cls.today_iso = date.today().isoformat()

        # Seed a Doctor and BHW account for role-enforcement tests
        database.run(
            "INSERT OR IGNORE INTO users (username, password, full_name, email, phone, status, role) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', 'Doctor')",
            ("dr_test", main.make_password("DoctorPass123!"), "Dr. Test Provider", "dr.test@gmail.com", "09171112221"),
        )
        database.run(
            "INSERT OR IGNORE INTO users (username, password, full_name, email, phone, status, role) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', 'BHW')",
            ("bhw_test", main.make_password("BhwPass123!"), "BHW Test Worker", "bhw.test@gmail.com", "09171112222"),
        )
        cls.doctor_auth = ("dr_test", "DoctorPass123!")
        cls.bhw_auth = ("bhw_test", "BhwPass123!")

        # Seed 8 additional verified patients for concurrent capacity stress test
        cls.race_patient_ids = []
        for idx in range(1, 9):
            pid = database.insert(
                "INSERT INTO patients (full_name, birthdate, sex, contact, address, verification_status, priority_group) "
                "VALUES (%s, %s, 'Male', %s, %s, 'Verified', 'General')",
                (
                    f"Race Patient {chr(64 + idx)}",
                    f"199{idx % 9}-01-1{idx % 9}",
                    f"0917222000{idx}",
                    f"Purok {(idx % 10) + 1}, Brgy. Bayog",
                ),
            )
            cls.race_patient_ids.append(pid)

    @classmethod
    def tearDownClass(cls):
        _TMP_DIR.cleanup()

    def setUp(self):
        main._rate_limiter.clear()

    def _create_today_schedule(self, service: str, max_slots=None) -> int:
        cli = make_client()
        payload = {
            "service": service,
            "doctor": "Dr. Test Provider",
            "sched_date": self.today_iso,
            "sched_time": "09:00",
            "place": "Barangay Bayog Health Center",
        }
        if max_slots is not None:
            payload["max_slots"] = max_slots
        r = cli.post("/api/schedules", auth=self.doctor_auth, json=payload)
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["id"]

    # 1. Atomic concurrent queue capacity enforcement (max_slots=1)
    def test_01_concurrent_queue_capacity_max_slots_1(self):
        sid = self._create_today_schedule("Atomic Capacity Race Clinic", max_slots=1)

        def _attempt_enqueue(pid: int) -> int:
            c = make_client()
            resp = c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": pid})
            return resp.status_code

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(_attempt_enqueue, self.race_patient_ids))

        self.assertEqual(statuses.count(201), 1, f"Expected strictly 1 success, got statuses={statuses}")
        self.assertEqual(statuses.count(409), 7, f"Expected 7 capacity rejections, got statuses={statuses}")

        db_cnt = database.query(
            "SELECT COUNT(*) AS n FROM schedule_attendance WHERE schedule_id = %s",
            (sid,),
            one=True,
        )["n"]
        self.assertEqual(db_cnt, 1, "Queue capacity max_slots=1 was exceeded under concurrency!")

    # 2. Duplicate attendance prevention
    def test_02_duplicate_attendance_prevention(self):
        sid = self._create_today_schedule("Duplicate Guard Clinic", max_slots=10)
        c = make_client()
        r1 = c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": 1})
        r2 = c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": 1})
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r2.status_code, 409)

        # Also verify HTML walk-in add blocks duplicate cleanly
        bhw_cli, csrf = login_html_client("bhw_test", "BhwPass123!", ip="10.0.1.2")
        r_html_dup = bhw_cli.post(
            f"/schedules/{sid}/queue/add-patient",
            data={"csrf_token": csrf, "patient_id": "1"},
            follow_redirects=True,
        )
        self.assertIn("already in the queue", r_html_dup.text)
        cnt = database.query(
            "SELECT COUNT(*) AS n FROM schedule_attendance WHERE schedule_id = %s AND patient_id = 1",
            (sid,),
            one=True,
        )["n"]
        self.assertEqual(cnt, 1)

    # 3. No-Show & Done state guards (blocks both triage and completion until checked in)
    def test_03_noshow_and_done_triage_and_completion_guards(self):
        sid = self._create_today_schedule("No-Show Guard Clinic")
        c = make_client()
        r_add = c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": 1})
        self.assertEqual(r_add.status_code, 201)
        att_id = r_add.json()["attendance_id"]

        # Mark as No-Show via HTML
        bhw_cli, csrf = login_html_client("bhw_test", "BhwPass123!", ip="10.0.1.3")
        r_ns = bhw_cli.post(
            f"/schedules/{sid}/queue/{att_id}/noshow",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        self.assertEqual(r_ns.status_code, 303)

        # API & Web triage on No-Show MUST be rejected
        r_tri_api = c.post(
            f"/api/schedules/{sid}/queue/1/triage",
            auth=self.bhw_auth,
            json={"bp": "120/80"},
        )
        self.assertEqual(r_tri_api.status_code, 400, r_tri_api.text)
        self.assertIn("No-Show", r_tri_api.text)

        r_tri_html = bhw_cli.post(
            f"/schedules/{sid}/queue/{att_id}/triage",
            data={"csrf_token": csrf, "bp": "120/80"},
            follow_redirects=True,
        )
        self.assertIn("No-Show", r_tri_html.text)
        att_check = database.query(
            "SELECT status, triage_bp FROM schedule_attendance WHERE id = %s", (att_id,), one=True
        )
        self.assertEqual(att_check["status"], "No-Show")
        self.assertIsNone(att_check["triage_bp"])

        # API completion on No-Show MUST be rejected (400)
        r_comp_ns = c.post(
            f"/api/schedules/{sid}/queue/1/complete",
            auth=self.doctor_auth,
            json={"diagnosis": "Blocked on No-Show", "disposition": "Treated & Discharged"},
        )
        self.assertEqual(r_comp_ns.status_code, 400)

        # Check patient back in to Waiting -> now triage & completion succeed
        r_ci = bhw_cli.post(
            f"/schedules/{sid}/queue/{att_id}/checkin",
            data={"csrf_token": csrf},
            follow_redirects=False,
        )
        self.assertEqual(r_ci.status_code, 303)
        r_tri_ok = c.post(
            f"/api/schedules/{sid}/queue/1/triage",
            auth=self.bhw_auth,
            json={"bp": "120/80"},
        )
        self.assertEqual(r_tri_ok.status_code, 200)

        r_done = c.post(
            f"/api/schedules/{sid}/queue/1/complete",
            auth=self.doctor_auth,
            json={
                "diagnosis": "Routine check complete",
                "disposition": "Treated & Discharged",
                "send_summary_email": False,
            },
        )
        self.assertEqual(r_done.status_code, 200)

        # Triage on Done record MUST be rejected (400)
        r_tri_done = c.post(
            f"/api/schedules/{sid}/queue/1/triage",
            auth=self.bhw_auth,
            json={"weight_kg": "65"},
        )
        self.assertEqual(r_tri_done.status_code, 400)

    # 4. Urgent triage preservation (COALESCE) + urgent-first queue sorting
    def test_04_urgent_triage_coalesce_and_urgent_first_sorting(self):
        sid = self._create_today_schedule("Urgent Sorting & Coalesce Clinic")
        c = make_client()

        # Enqueue 4 patients:
        #   1 (General, arrived 08:00, no vitals)
        #   3 (Senior Citizen, arrived 08:05, no vitals)
        #   2 (General, arrived 08:10, Attention BP 150/95)
        #   4 (General, arrived 08:15, Urgent BP 190/130 then partial weight_kg update)
        for pid, ts in (
            (1, "2027-01-02 08:00:00"),
            (3, "2027-01-02 08:05:00"),
            (2, "2027-01-02 08:10:00"),
            (4, "2027-01-02 08:15:00"),
        ):
            r_add = c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": pid})
            self.assertEqual(r_add.status_code, 201)
            database.run(
                "UPDATE schedule_attendance SET status = 'Waiting', checked_in_at = %s WHERE schedule_id = %s AND patient_id = %s",
                (ts, sid, pid),
            )

        # Record Attention BP on patient 2
        self.assertEqual(
            c.post(f"/api/schedules/{sid}/queue/2/triage", auth=self.bhw_auth, json={"bp": "150/95"}).status_code,
            200,
        )
        # Record Urgent BP 190/130 on patient 4, then partial-update ONLY weight_kg
        r_u1 = c.post(
            f"/api/schedules/{sid}/queue/4/triage",
            auth=self.bhw_auth,
            json={"bp": "190/130", "temperature": "39.5"},
        )
        self.assertEqual(r_u1.status_code, 200)
        r_u2 = c.post(
            f"/api/schedules/{sid}/queue/4/triage",
            auth=self.bhw_auth,
            json={"weight_kg": "60.5"},
        )
        self.assertEqual(r_u2.status_code, 200)
        self.assertEqual(r_u2.json()["triage_bp"], "190/130")
        self.assertEqual(r_u2.json()["triage_temperature"], "39.5")
        self.assertEqual(r_u2.json()["triage_weight_kg"], "60.5")

        # Verify Urgent (#4) -> Attention (#2) -> Priority Group (#3 Senior) -> General no-vitals (#1)
        q = c.get(f"/api/schedules/{sid}/queue", auth=self.doctor_auth).json()["queue"]
        self.assertEqual([row["patient_id"] for row in q], [4, 2, 3, 1])

    # 5. Admin-only resident verification (403 for BHW/Doctor, succeeds for Admin)
    def test_05_admin_only_resident_verification(self):
        c = make_client()
        r_reg = c.post(
            "/api/public/register",
            json={
                "full_name": "Verify Guard Resident",
                "birthdate": "1992-06-15",
                "sex": "Female",
                "purok": "Purok 2, Brgy. Bayog",
                "priority_group": "General",
                "contact": "09173334441",
                "consent": True,
            },
        )
        self.assertEqual(r_reg.status_code, 201)
        pid = r_reg.json()["id"]

        bhw_cli, bhw_csrf = login_html_client("bhw_test", "BhwPass123!", ip="10.0.1.5")
        doc_cli, doc_csrf = login_html_client("dr_test", "DoctorPass123!", ip="10.0.1.6")
        adm_cli, adm_csrf = login_html_client("admin", "admin1234", ip="10.0.1.7")

        # Non-admins get 403 on both HTML and API verify endpoints
        self.assertEqual(
            bhw_cli.post(f"/patients/{pid}/verify", data={"csrf_token": bhw_csrf}, follow_redirects=False).status_code,
            403,
        )
        self.assertEqual(
            doc_cli.post(f"/patients/{pid}/verify", data={"csrf_token": doc_csrf}, follow_redirects=False).status_code,
            403,
        )
        self.assertEqual(
            c.put(f"/api/patients/{pid}/verify", auth=self.bhw_auth, json={"status": "Verified"}).status_code,
            403,
        )
        self.assertEqual(
            c.put(f"/api/patients/{pid}/verify", auth=self.doctor_auth, json={"status": "Verified"}).status_code,
            403,
        )

        def _status(p):
            return database.query("SELECT verification_status FROM patients WHERE id = %s", (p,), one=True)[
                "verification_status"
            ]

        # Non-admins cannot reject either; status must stay Pending
        for cli_, csrf_ in ((bhw_cli, bhw_csrf), (doc_cli, doc_csrf)):
            with patch.object(main, "_queue_rejection_email", return_value=(False, "mock")) as rej_mock:
                r_rej = cli_.post(
                    f"/patients/{pid}/reject",
                    data={"csrf_token": csrf_, "rejection_reason": "nope"},
                    follow_redirects=False,
                )
                self.assertEqual(r_rej.status_code, 403)
                rej_mock.assert_not_called()
            self.assertEqual(_status(pid), "Pending")

        # Admin can reject a Pending patient
        with patch.object(main, "_queue_rejection_email", return_value=(False, "mock")) as rej_mock:
            r_rej = adm_cli.post(
                f"/patients/{pid}/reject",
                data={"csrf_token": adm_csrf, "rejection_reason": "Not a resident"},
                follow_redirects=False,
            )
            self.assertEqual(r_rej.status_code, 303)
            rej_mock.assert_called_once()
        self.assertEqual(_status(pid), "Rejected")

        # Admin can approve a Rejected patient
        with patch.object(main, "_queue_approval_email", return_value=(False, "mock")) as appr_mock:
            r_adm = adm_cli.post(f"/patients/{pid}/verify", data={"csrf_token": adm_csrf}, follow_redirects=False)
            self.assertEqual(r_adm.status_code, 303)
            appr_mock.assert_called_once()
        self.assertEqual(_status(pid), "Verified")

        # Re-approving a Verified patient does not re-email; rejecting a Verified patient is blocked
        with patch.object(main, "_queue_approval_email", return_value=(False, "mock")) as appr_mock, patch.object(
            main, "_queue_rejection_email", return_value=(False, "mock")
        ) as rej_mock:
            r_again = adm_cli.post(f"/patients/{pid}/verify", data={"csrf_token": adm_csrf}, follow_redirects=False)
            self.assertEqual(r_again.status_code, 303)
            appr_mock.assert_not_called()
            r_rej2 = adm_cli.post(
                f"/patients/{pid}/reject",
                data={"csrf_token": adm_csrf, "rejection_reason": "late"},
                follow_redirects=False,
            )
            self.assertEqual(r_rej2.status_code, 303)
            rej_mock.assert_not_called()
        self.assertEqual(_status(pid), "Verified")

    # 5b. CSV import must not save junk allergies
    def test_05b_csv_import_rejects_junk_allergies(self):
        adm_cli, adm_csrf = login_html_client("admin", "admin1234", ip="10.0.1.9")
        csv_body = (
            "full_name,birthdate,sex,address,allergies\n"
            "Junk Allergy Person,1991-03-03,Male,Purok 1,aaa\n"
            "Valid Allergy Person,1992-04-04,Female,Purok 2,Penicillin\n"
        ).encode("utf-8")
        r = adm_cli.post(
            "/import",
            data={"csrf_token": adm_csrf, "type": "patients"},
            files={"file": ("p.csv", csv_body, "text/csv")},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 200, r.text[:300])
        junk = database.query("SELECT allergies FROM patients WHERE full_name = %s", ("Junk Allergy Person",), one=True)
        good = database.query("SELECT allergies FROM patients WHERE full_name = %s", ("Valid Allergy Person",), one=True)
        self.assertIsNotNone(junk)
        self.assertIsNone(junk["allergies"])
        self.assertEqual(good["allergies"], "Penicillin")
        self.assertIn("invalid allergies", r.text)

    # 6. CSRF rejection + GET /logout (405) + POST /logout with CSRF
    def test_06_csrf_protection_and_post_logout(self):
        adm_cli, csrf = login_html_client("admin", "admin1234", ip="10.0.1.8")

        # Missing & forged CSRF token rejected with 403
        r_no_csrf = adm_cli.post("/patients", data={"full_name": "Csrf Test"}, follow_redirects=False)
        self.assertEqual(r_no_csrf.status_code, 403)
        r_bad_csrf = adm_cli.post(
            "/patients", data={"csrf_token": "invalid-forged-token", "full_name": "Csrf Test"}, follow_redirects=False
        )
        self.assertEqual(r_bad_csrf.status_code, 403)

        # GET /logout rejected (405), POST /logout without CSRF rejected (403)
        self.assertEqual(adm_cli.get("/logout", follow_redirects=False).status_code, 405)
        self.assertEqual(adm_cli.post("/logout", data={}, follow_redirects=False).status_code, 403)
        # Session still active after blocked logout
        self.assertEqual(adm_cli.get("/dashboard", follow_redirects=False).status_code, 200)

        # POST /logout with valid CSRF clears session & sets Cache-Control: no-store
        r_out = adm_cli.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        self.assertEqual(r_out.status_code, 303)
        self.assertEqual(r_out.headers.get("location"), "/login")
        self.assertIn("no-store", r_out.headers.get("cache-control", "").lower())
        self.assertEqual(adm_cli.get("/dashboard", follow_redirects=False).status_code, 303)

    # 7. DB-backed OTP creation, hashing, cookie isolation, and 5-attempt lockout
    def test_07_db_backed_otp_hashing_and_lockout(self):
        captured = []
        cli = make_client(client_ip="10.0.1.9")
        r_get = cli.get("/forgot-password")
        csrf = extract_csrf(r_get.text)

        with patch.object(main, "send_otp_email", side_effect=lambda to, code: captured.append(code)):
            r_req = cli.post(
                "/forgot-password",
                data={"csrf_token": csrf, "step": "request", "contact": "dr.test@gmail.com"},
            )
        self.assertEqual(r_req.status_code, 200)
        self.assertEqual(len(captured), 1)
        real_otp = captured[0]

        # Plaintext OTP must NOT appear in session cookie or password_reset_otps DB row
        self.assertNotIn(real_otp, decode_session_cookie(cli))
        row = database.query(
            "SELECT otp_hash, attempts FROM password_reset_otps WHERE contact = 'dr.test@gmail.com'",
            one=True,
        )
        self.assertIsNotNone(row)
        self.assertNotEqual(row["otp_hash"], real_otp)
        self.assertEqual(row["attempts"], 0)

        # 5 wrong attempts trigger server-side 429 lockout and delete DB row
        wrong = "000000" if real_otp != "000000" else "111111"
        for attempt in range(1, 6):
            r_try = cli.post(
                "/forgot-password",
                data={
                    "csrf_token": csrf,
                    "step": "verify",
                    "otp": wrong,
                    "new_password": "NewDoctorPassword1!",
                    "confirm_password": "NewDoctorPassword1!",
                },
            )
            self.assertEqual(r_try.status_code, 400 if attempt < 5 else 429)

        remaining = database.query("SELECT id FROM password_reset_otps WHERE contact = 'dr.test@gmail.com'")
        self.assertEqual(len(remaining), 0)

    # 8. Walk-in + Queue urgent-discharge guard & visit amendment before/after diff logging
    def test_08_urgent_discharge_guard_and_visit_amendment_diff(self):
        doc_cli, csrf = login_html_client("dr_test", "DoctorPass123!", ip="10.0.1.10")
        c = make_client()

        # Walk-in HTML rejects unconfirmed urgent discharge (400) and preserves typed notes
        r_wi_bad = doc_cli.post(
            "/patients/1",
            data={
                "csrf_token": csrf,
                "visit_date": self.today_iso,
                "attending_provider": "Dr. Test Provider",
                "reason": "Severe Headache",
                "bp": "200/130",
                "temperature": "39.5",
                "diagnosis": "Preserved clinical note marker 99",
                "disposition": "Treated & Discharged",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_wi_bad.status_code, 400)
        self.assertIn("Preserved clinical note marker 99", r_wi_bad.text)

        # Confirmed walk-in urgent discharge succeeds (303)
        r_wi_ok = doc_cli.post(
            "/patients/1",
            data={
                "csrf_token": csrf,
                "visit_date": self.today_iso,
                "attending_provider": "Dr. Test Provider",
                "reason": "Severe Headache",
                "bp": "200/130",
                "temperature": "39.5",
                "diagnosis": "Initial severe hypertensive episode note with long baseline text exceeding one hundred characters for audit diff check part one.",
                "disposition": "Treated & Discharged",
                "confirm_urgent_discharge": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_wi_ok.status_code, 303)
        vid = database.query("SELECT id FROM visits WHERE patient_id = 1 ORDER BY id DESC LIMIT 1", one=True)["id"]

        # Queue API rejects unconfirmed urgent discharge (409) and succeeds with confirm_urgent_discharge=True (200)
        sid = self._create_today_schedule("Urgent Discharge Guard Clinic")
        self.assertEqual(
            c.post(f"/api/schedules/{sid}/queue", auth=self.bhw_auth, json={"patient_id": 2}).status_code, 201
        )
        r_q_bad = c.post(
            f"/api/schedules/{sid}/queue/2/complete",
            auth=self.doctor_auth,
            json={
                "bp": "200/130",
                "temperature": "39.5",
                "diagnosis": "Urgent checkup",
                "disposition": "Treated & Discharged",
                "send_summary_email": False,
            },
        )
        self.assertEqual(r_q_bad.status_code, 409)
        r_q_ok = c.post(
            f"/api/schedules/{sid}/queue/2/complete",
            auth=self.doctor_auth,
            json={
                "bp": "200/130",
                "temperature": "39.5",
                "diagnosis": "Urgent checkup stabilized",
                "disposition": "Treated & Discharged",
                "confirm_urgent_discharge": True,
                "send_summary_email": False,
            },
        )
        self.assertEqual(r_q_ok.status_code, 200)

        # Visit amendment requires amendment_reason and logs before/after diff (including >100-char tail)
        r_am_noreason = doc_cli.post(
            f"/patients/1/visits/{vid}/edit",
            data={
                "csrf_token": csrf,
                "visit_date": self.today_iso,
                "attending_provider": "Dr. Test Provider",
                "reason": "Severe Headache",
                "bp": "120/80",
                "temperature": "36.8",
                "diagnosis": "Updated diagnosis",
                "disposition": "Treated & Discharged",
                "amendment_reason": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_am_noreason.status_code, 400)

        r_am_ok = doc_cli.post(
            f"/patients/1/visits/{vid}/edit",
            data={
                "csrf_token": csrf,
                "visit_date": self.today_iso,
                "attending_provider": "Dr. Test Provider",
                "reason": "Severe Headache",
                "bp": "120/80",
                "temperature": "36.8",
                "diagnosis": "Initial severe hypertensive episode note with long baseline text exceeding one hundred characters for audit diff check AMENDED_TAIL_OK.",
                "disposition": "Treated & Discharged",
                "amendment_reason": "Corrected BP after repeat cuff check",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_am_ok.status_code, 303)
        aud = database.query(
            "SELECT details FROM audit_logs WHERE action = 'visit_amended' AND target_id = %s ORDER BY id DESC LIMIT 1",
            (vid,),
            one=True,
        )
        self.assertIsNotNone(aud)
        details = aud["details"] or ""
        self.assertIn("200/130", details)
        self.assertIn("120/80", details)
        self.assertIn("Corrected BP after repeat cuff check", details)
        self.assertIn("AMENDED_TAIL_OK.", details)

    # 9. Clean /docs load, idempotent repeat migrations, and strict migration error surfacing
    def test_09_docs_load_and_idempotent_strict_migrations(self):
        c = make_client()
        r_docs = c.get("/docs")
        r_openapi = c.get("/openapi.json")
        self.assertEqual(r_docs.status_code, 200)
        self.assertIn("SwaggerUI", r_docs.text)
        self.assertEqual(r_openapi.status_code, 200)
        self.assertIn("/api/schedules/{schedule_id}/queue", r_openapi.json()["paths"])

        before_cnt = database.query("SELECT COUNT(*) AS n FROM patients", one=True)["n"]
        database.init_db()
        database.init_db()
        after_cnt = database.query("SELECT COUNT(*) AS n FROM patients", one=True)["n"]
        self.assertEqual(before_cnt, after_cnt)

        # Verify strict migration helper fails loudly instead of silently swallowing SQL errors
        with database.get_connection() as conn:
            with self.assertRaises(RuntimeError):
                database._add_column_if_missing(conn, "nonexistent_table_xyz", "col_x", "INT", "INTEGER")
            with self.assertRaises(sqlite3.OperationalError):
                database._add_column_if_missing(conn, "patients", "bad_col", "INT", "INVALID SYNTAX !!!")

    # 10. Resident Help & Inquiry Desk
    def test_10_resident_inquiry_submission_rate_limit_and_staff_resolution(self):
        pub = make_client(client_ip="10.0.2.1")
        r_get = pub.get("/contact")
        self.assertEqual(r_get.status_code, 200)
        self.assertIn("MEDICAL EMERGENCY NOTICE", r_get.text)
        csrf = extract_csrf(r_get.text)

        good = {
            "csrf_token": csrf,
            "full_name": "Inquiry Tester",
            "purok": "Purok 3, Brgy. Bayog",
            "contact": "09175550101",
            "category": "Registration Correction",
            "message": "My birthdate was typed incorrectly in my registration.",
        }

        # Missing / invalid CSRF -> 403
        no_csrf = {k: v for k, v in good.items() if k != "csrf_token"}
        self.assertEqual(pub.post("/contact", data=no_csrf).status_code, 403)
        self.assertEqual(pub.post("/contact", data=dict(good, csrf_token="bogus")).status_code, 403)

        # Invalid inputs -> 400 and nothing saved
        before = database.query("SELECT COUNT(*) AS n FROM resident_inquiries", one=True)["n"]
        r_bad_contact = pub.post("/contact", data=dict(good, contact="not-a-contact"))
        self.assertEqual(r_bad_contact.status_code, 400)
        r_short = pub.post("/contact", data=dict(good, message="too short"))
        self.assertEqual(r_short.status_code, 400)
        self.assertEqual(
            database.query("SELECT COUNT(*) AS n FROM resident_inquiries", one=True)["n"], before
        )

        # Valid submission is saved as Open (2 invalid + 3 valid = 5 allowed)
        r_ok = pub.post("/contact", data=good)
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("Inquiry received", r_ok.text)
        row = database.query(
            "SELECT id, status FROM resident_inquiries WHERE full_name = %s ORDER BY id DESC LIMIT 1",
            ("Inquiry Tester",),
            one=True,
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "Open")
        inq_id = row["id"]
        self.assertEqual(pub.post("/contact", data=dict(good, contact="tester@example.com")).status_code, 200)
        self.assertEqual(pub.post("/contact", data=good).status_code, 200)
        # 6th rapid submission is rate limited
        self.assertEqual(pub.post("/contact", data=good).status_code, 429)

        # Unauthenticated staff inbox redirects to login
        anon = make_client(client_ip="10.0.2.2")
        r_anon = anon.get("/inquiries", follow_redirects=False)
        self.assertEqual(r_anon.status_code, 303)
        self.assertTrue(r_anon.headers.get("location", "").endswith("/login"))
        self.assertEqual(
            anon.post("/inquiries/%d/resolve" % inq_id, data={"csrf_token": "x"}, follow_redirects=False).status_code,
            403,
        )

        # Staff view and resolve
        adm_cli, adm_csrf = login_html_client("admin", "admin1234", ip="10.0.2.3")
        r_list = adm_cli.get("/inquiries")
        self.assertEqual(r_list.status_code, 200)
        self.assertIn("Inquiry Tester", r_list.text)

        r_res = adm_cli.post(
            f"/inquiries/{inq_id}/resolve",
            data={"csrf_token": adm_csrf, "staff_notes": "Corrected after verification."},
            follow_redirects=False,
        )
        self.assertEqual(r_res.status_code, 303)
        done = database.query(
            "SELECT status, staff_notes, resolved_by, resolved_at FROM resident_inquiries WHERE id = %s",
            (inq_id,),
            one=True,
        )
        self.assertEqual(done["status"], "Resolved")
        self.assertEqual(done["staff_notes"], "Corrected after verification.")
        self.assertEqual(done["resolved_by"], "admin")
        self.assertIsNotNone(done["resolved_at"])
        audit = database.query(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE action = 'resolve_inquiry' "
            "AND target_type = 'resident_inquiry' AND target_id = %s",
            (inq_id,),
            one=True,
        )["n"]
        self.assertEqual(audit, 1)

        # Resolving again is ignored cleanly (no second audit entry)
        r_again = adm_cli.post(
            f"/inquiries/{inq_id}/resolve", data={"csrf_token": adm_csrf}, follow_redirects=False
        )
        self.assertEqual(r_again.status_code, 303)
        self.assertEqual(
            database.query(
                "SELECT COUNT(*) AS n FROM audit_logs WHERE action = 'resolve_inquiry' AND target_id = %s",
                (inq_id,),
                one=True,
            )["n"],
            1,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
