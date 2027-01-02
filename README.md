# Barangay Bayog Health Center System

**A Web-Based Patient Visit Record and Health Service Scheduling System for Barangay Bayog Health Center**

Built for **IT 373 – Web Systems and Technology 2** to replace manual paper logbooks with an organized digital platform for patient visit tracking, health service scheduling, check-up queues, and household notices.

---

## Project Team
* **Proponents:** Angel Cogay, Carlo Cataag, Janel Faith Pugado, Fred Ryan Sabenorio, Lawrence Solon
* **Instructor:** Mr. Pol A. Miro

---

## Key Features

### 1. Public Resident Self-Registration & Verification
* **Public Portal (`/resident-register`):** Residents can view upcoming Barangay Bayog health services and self-register without logging in, with RA 10173 data privacy consent.
* **Admin Verification Queue:** New registrations enter as **Pending** and require Admin approval (**Verified** / **Rejected**) before clinical visits can be logged.

### 2. Patient Profiles & Visit Records
* **Clinical Patient View:** Displays auto-calculated age, Priority Group badges (Senior Citizen, Pregnant, PWD, Infant/Pediatric), a red **Allergies Alert Banner**, and complete visit history.
* **Fast Search & Filtering:** Instantly look up any patient's past visits without flipping through paper logbooks.

### 3. Health Service Scheduling & Check-Up Queue
* **Schedule Management:** Create, update, and cancel health services with attending doctor, service type, date, time, and venue.
* **Check-Up Queue (`Scheduled` → `Waiting` → `Done`):** Load verified patients by Purok, check them in with **Priority Lane sorting**, record front-desk **Triage Vitals** (prefilled into the clinical modal), and complete visits through a **Clinical Check-Up Modal** (BP, Temperature, Weight, two-tier Urgent/Attention alerts, Diagnosis, Treatment/Medicine, explicit Disposition, and Follow-Up Date).
* **Auto-Logged Visits & Print Slip:** Marking a patient **Done** automatically records the visit in their medical history, updates dashboard metrics, and generates a printable Barangay Bayog Check-Up Slip.

### 4. Household & Resident Notices
* **Targeted Notifications:** Filter notices by **Purok (1–10)**, use **Select All**, and send email announcements via non-blocking FastAPI `BackgroundTasks`.
* **Printable Fallback:** Generate formatted Barangay Bayog notice slips for households without email access.

### 5. Bulk Import, Reports & API Docs
* **Excel/CSV Import (`/import`):** Import existing patient and household records with validation for names, contacts, and Purok normalization.
* **Automated Summaries & Exports:** Built-in dashboard analytics and CSV exports for patients, visits, households, and monthly summaries.
* **Swagger UI (`/docs`):** Interactive REST API documentation powered by FastAPI.

### 6. Security & Data Validation
* Strict Philippine mobile number validation (`09XXXXXXXXX`, 11 digits) and clinical bounds checking for vital signs (BP, temperature, weight) and age-to-priority-group consistency.
* Parameterized SQL queries, session-based access control (`SameSite=Lax`, `Cache-Control: no-store`), IP rate limiting on public/login routes, and server-side OTP handling for password resets.

---

## Tech Stack
* **Backend:** Python, FastAPI, Uvicorn, Pydantic
* **Frontend:** HTML5, CSS3, JavaScript, Jinja2 Templates
* **Database:** Dual-Mode — **XAMPP MySQL** (primary) with automatic **SQLite** (`bayog_health.db`) fallback
* **API Docs:** OpenAPI / Swagger UI (`/docs`)

---

## Quick Start (Windows)

### 1. Clone the Repository
```powershell
git clone [https://github.com/Solon-Lawrence/bayog-health-center.git](https://github.com/Solon-Lawrence/bayog-health-center.git)
cd bayog-health-center
```

### 2. Create Virtual Environment & Install Dependencies
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. Database Setup (Choose One Mode)
* **Option A — SQLite (Fastest, No XAMPP Needed):** Works automatically out of the box using `bayog_health.db`.
* **Option B — XAMPP MySQL:**
  1. Start **Apache** and **MySQL** in the XAMPP Control Panel.
  2. Open `http://localhost/phpmyadmin`, create a database named `bayog_health`, and import `bayog_health.sql`.
  3. *(Optional)* If you need to reset the default Admin account in MySQL, run:
     ```powershell
     .\.venv\Scripts\python.exe create_admin.py --reset-default
     ```

### 4. Optional: Configure Email Notices (`.env`)
Copy `.env.example` to `.env` (never commit `.env` to GitHub) and fill in your Gmail SMTP credentials:
```env
BAYOG_GMAIL_SENDER=your-email@gmail.com
BAYOG_GMAIL_APP_PASSWORD=your-16-char-app-password
```

### 5. Run the Server
```powershell
.\.venv\Scripts\python.exe -m uvicorn main:app --reload
```
*(Or double-click `run.bat` in the project folder.)*

---

## Local URLs & Demo Credentials

| Endpoint | URL |
| :--- | :--- |
| **Main Web App (Staff Login)** | `http://127.0.0.1:8000` |
| **Public Resident Self-Registration** | `http://127.0.0.1:8000/resident-register` |
| **Interactive API Docs (Swagger UI)** | `http://127.0.0.1:8000/docs` |

* **Default Admin Login:** `admin` / `admin1234` *(for local academic demo)*
