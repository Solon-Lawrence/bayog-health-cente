import os
import re
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from dotenv import load_dotenv

try:
    import pymysql
    import pymysql.cursors
except ImportError:  # pragma: no cover
    pymysql = None

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

def _resolve_db_mode() -> str:
    raw = os.getenv("BAYOG_DB_MODE")
    if raw is None or not raw.strip():
        raw = os.getenv("DB_MODE", "auto")
    mode = raw.strip().lower()
    if mode not in ("auto", "mysql", "sqlite"):
        raise RuntimeError(
            f"Invalid BAYOG_DB_MODE='{mode}'. Allowed values: 'auto' (MySQL with SQLite fallback), "
            "'mysql' (strict clinic mode), or 'sqlite'."
        )
    return mode


DB_MODE = _resolve_db_mode()  # auto | mysql | sqlite
DB_HOST = os.getenv("DB_HOST", "localhost").strip()
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "root").strip()
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
_RAW_DB_NAME = os.getenv("DB_NAME", "bayog_health").strip()
DB_NAME = _RAW_DB_NAME if re.fullmatch(r"[A-Za-z0-9_]{1,64}", _RAW_DB_NAME) else "bayog_health"
SQLITE_PATH = os.getenv("SQLITE_PATH", str(BASE_DIR / "bayog_health.db"))

# Active backend resolved during init_db()
DB_BACKEND: str = "sqlite"
_INITIALIZED: bool = False
_SQLITE_QUEUE_LOCK = threading.Lock()


def _connect_mysql(with_db: bool = True):
    if pymysql is None:
        raise RuntimeError("PyMySQL is not installed.")
    kwargs: Dict[str, Any] = dict(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
        connect_timeout=1,
        read_timeout=15,
        write_timeout=15,
    )
    if with_db:
        kwargs["database"] = DB_NAME
    return pymysql.connect(**kwargs)


def _connect_sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(SQLITE_PATH, timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def detect_backend() -> str:
    global DB_BACKEND, DB_MODE
    DB_MODE = _resolve_db_mode()
    if DB_MODE == "sqlite":
        DB_BACKEND = "sqlite"
        return DB_BACKEND

    if pymysql is None:
        if DB_MODE == "mysql":
            raise RuntimeError(
                "BAYOG_DB_MODE=mysql (strict clinic mode): PyMySQL is not installed. "
                "Install PyMySQL or switch BAYOG_DB_MODE=auto."
            )
        DB_BACKEND = "sqlite"
        return DB_BACKEND

    try:
        conn = _connect_mysql(with_db=True)
        conn.close()
        DB_BACKEND = "mysql"
        return DB_BACKEND
    except Exception as exc:
        # Only attempt CREATE DATABASE if MySQL server responded with error 1049 (Unknown database)
        err_code = exc.args[0] if getattr(exc, "args", None) else None
        if err_code == 1049:
            try:
                conn = _connect_mysql(with_db=False)
                with conn.cursor() as cur:
                    cur.execute(
                        f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci"
                    )
                conn.close()
                DB_BACKEND = "mysql"
                return DB_BACKEND
            except Exception as create_exc:
                if DB_MODE == "mysql":
                    raise RuntimeError(
                        f"BAYOG_DB_MODE=mysql (strict clinic mode): could not create or connect to MySQL "
                        f"database '{DB_NAME}' at {DB_HOST}:{DB_PORT} ({create_exc}). "
                        "Refusing to fall back to SQLite."
                    ) from create_exc
        elif DB_MODE == "mysql":
            raise RuntimeError(
                f"BAYOG_DB_MODE=mysql (strict clinic mode): could not connect to MySQL at "
                f"{DB_HOST}:{DB_PORT}/{DB_NAME} ({exc}). Refusing to fall back to SQLite."
            ) from exc

    DB_BACKEND = "sqlite"
    return DB_BACKEND


def get_backend() -> str:
    return DB_BACKEND


@contextmanager
def get_connection():
    if DB_BACKEND == "mysql":
        conn = _connect_mysql(with_db=True)
        try:
            yield conn
        finally:
            conn.close()
    else:
        conn = _connect_sqlite()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _adapt_sql(sql: str) -> str:
    if DB_BACKEND == "sqlite":
        return sql.replace("%s", "?")
    return sql


def query(sql: str, args: Iterable[Any] = (), one: bool = False) -> Any:
    params = tuple(args) if args else ()
    adapted = _adapt_sql(sql)
    with get_connection() as conn:
        if DB_BACKEND == "mysql":
            with conn.cursor() as cur:
                cur.execute(adapted, params or None)
                return cur.fetchone() if one else cur.fetchall()
        else:
            cur = conn.execute(adapted, params)
            if one:
                row = cur.fetchone()
                return dict(row) if row is not None else None
            return [dict(r) for r in cur.fetchall()]


def run(sql: str, args: Iterable[Any] = ()) -> int:
    params = tuple(args) if args else ()
    adapted = _adapt_sql(sql)
    with get_connection() as conn:
        if DB_BACKEND == "mysql":
            with conn.cursor() as cur:
                cur.execute(adapted, params or None)
                return cur.rowcount
        else:
            cur = conn.execute(adapted, params)
            return cur.rowcount


def insert(sql: str, args: Iterable[Any] = ()) -> int:
    params = tuple(args) if args else ()
    adapted = _adapt_sql(sql)
    with get_connection() as conn:
        if DB_BACKEND == "mysql":
            with conn.cursor() as cur:
                cur.execute(adapted, params or None)
                return int(cur.lastrowid or 0)
        else:
            cur = conn.execute(adapted, params)
            return int(cur.lastrowid or 0)


def insert_ignore_sql(table_and_cols: str, values_clause: str) -> str:
    prefix = "INSERT IGNORE INTO" if DB_BACKEND == "mysql" else "INSERT OR IGNORE INTO"
    return f"{prefix} {table_and_cols} {values_clause}"


def atomic_enqueue_patients(schedule_id: int, patient_ids: List[int]) -> Dict[str, Any]:
    """
    Atomically enforce schedule status, max_slots capacity, and UNIQUE (schedule_id, patient_id)
    when adding one or more verified patients to a schedule's check-up queue.

    - SQLite: process-level threading.Lock + explicit `BEGIN IMMEDIATE` transaction.
    - MySQL: explicit transaction (`autocommit=False`) + `SELECT ... FOR UPDATE` row lock on `schedules`.

    Returns dict with keys:
      found (bool), active (bool), max_slots (Optional[int]),
      added (List[Tuple[int, int]] of (patient_id, queue_no)),
      already_queued (List[int]), skipped_capacity (List[int]).
    """
    unique_pids = list(dict.fromkeys(int(pid) for pid in patient_ids if int(pid) > 0))
    result: Dict[str, Any] = {
        "found": False,
        "active": False,
        "max_slots": None,
        "added": [],
        "already_queued": [],
        "skipped_capacity": [],
    }

    if DB_BACKEND == "mysql":
        conn = _connect_mysql(with_db=True)
        try:
            conn.autocommit(False)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, status, max_slots FROM schedules WHERE id = %s FOR UPDATE",
                    (schedule_id,),
                )
                sched = cur.fetchone()
                if not sched:
                    conn.rollback()
                    return result
                result["found"] = True
                result["max_slots"] = int(sched["max_slots"]) if sched.get("max_slots") is not None else None
                if sched.get("status") != "Active":
                    conn.rollback()
                    return result
                result["active"] = True

                cur.execute(
                    "SELECT patient_id FROM schedule_attendance WHERE schedule_id = %s",
                    (schedule_id,),
                )
                existing_ids = {int(r["patient_id"]) for r in cur.fetchall()}
                cur_cnt = len(existing_ids)

                cur.execute(
                    "SELECT COALESCE(MAX(queue_no), 0) AS mx FROM schedule_attendance WHERE schedule_id = %s",
                    (schedule_id,),
                )
                mx_row = cur.fetchone()
                next_no = int((mx_row or {}).get("mx") or 0) + 1
                max_slots = result["max_slots"]

                for pid in unique_pids:
                    if pid in existing_ids:
                        result["already_queued"].append(pid)
                        continue
                    if max_slots is not None and cur_cnt >= max_slots:
                        result["skipped_capacity"].append(pid)
                        continue
                    cur.execute(
                        "INSERT IGNORE INTO schedule_attendance (schedule_id, patient_id, queue_no, status) "
                        "VALUES (%s, %s, %s, 'Scheduled')",
                        (schedule_id, pid, next_no),
                    )
                    if cur.rowcount > 0:
                        result["added"].append((pid, next_no))
                        existing_ids.add(pid)
                        cur_cnt += 1
                        next_no += 1
                    else:
                        result["already_queued"].append(pid)
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    with _SQLITE_QUEUE_LOCK:
        conn = sqlite3.connect(SQLITE_PATH, timeout=15.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("BEGIN IMMEDIATE")

            sched = conn.execute(
                "SELECT id, status, max_slots FROM schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            if not sched:
                conn.execute("ROLLBACK")
                return result
            result["found"] = True
            result["max_slots"] = int(sched["max_slots"]) if sched["max_slots"] is not None else None
            if sched["status"] != "Active":
                conn.execute("ROLLBACK")
                return result
            result["active"] = True

            existing_ids = {
                int(r["patient_id"])
                for r in conn.execute(
                    "SELECT patient_id FROM schedule_attendance WHERE schedule_id = ?",
                    (schedule_id,),
                ).fetchall()
            }
            cur_cnt = len(existing_ids)

            mx_row = conn.execute(
                "SELECT COALESCE(MAX(queue_no), 0) AS mx FROM schedule_attendance WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            next_no = int((mx_row["mx"] if mx_row else 0) or 0) + 1
            max_slots = result["max_slots"]

            for pid in unique_pids:
                if pid in existing_ids:
                    result["already_queued"].append(pid)
                    continue
                if max_slots is not None and cur_cnt >= max_slots:
                    result["skipped_capacity"].append(pid)
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO schedule_attendance (schedule_id, patient_id, queue_no, status) "
                    "VALUES (?, ?, ?, 'Scheduled')",
                    (schedule_id, pid, next_no),
                )
                if cur.rowcount > 0:
                    result["added"].append((pid, next_no))
                    existing_ids.add(pid)
                    cur_cnt += 1
                    next_no += 1
                else:
                    result["already_queued"].append(pid)

            conn.execute("COMMIT")
            return result
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def _table_exists(conn, table: str) -> bool:
    if DB_BACKEND == "mysql":
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (DB_NAME, table),
            )
            row = cur.fetchone()
            return bool(row and int(row.get("n") or 0) > 0)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return bool(row and int(row["n"] or 0) > 0)


def _index_exists(conn, table: str, index_name: str) -> bool:
    if DB_BACKEND == "mysql":
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s",
                (DB_NAME, table, index_name),
            )
            row = cur.fetchone()
            return bool(row and int(row.get("n") or 0) > 0)
    rows = conn.execute(f"PRAGMA index_list({table})").fetchall()
    return any(str(r["name"]).lower() == index_name.lower() for r in rows)


def _existing_columns(conn, table: str) -> set:
    if DB_BACKEND == "mysql":
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (DB_NAME, table),
            )
            return {row["COLUMN_NAME"].lower() for row in cur.fetchall()}
    else:
        cur = conn.execute(f"PRAGMA table_info({table})")
        return {row["name"].lower() for row in cur.fetchall()}


def _column_is_nullable_mysql(conn, table: str, column: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
            (DB_NAME, table, column),
        )
        row = cur.fetchone()
        return bool(row and row.get("IS_NULLABLE") == "YES")


def _add_column_if_missing(conn, table: str, col_name: str, mysql_def: str, sqlite_def: str) -> None:
    if not _table_exists(conn, table):
        raise RuntimeError(f"Migration failed: expected table '{table}' does not exist.")
    cols = _existing_columns(conn, table)
    if col_name.lower() in cols:
        return
    try:
        if DB_BACKEND == "mysql":
            with conn.cursor() as cur:
                cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col_name}` {mysql_def}")
        else:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {sqlite_def}")
    except Exception as exc:
        print(f"[DB Migration Error] Failed adding column '{table}.{col_name}': {exc}", file=sys.stderr)
        raise


def _create_base_tables_mysql(conn) -> None:
    stmts = [
        """
        CREATE TABLE IF NOT EXISTS `households` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `household_no` varchar(30) NOT NULL,
          `head_name` varchar(100) NOT NULL,
          `address` varchar(150) NOT NULL,
          PRIMARY KEY (`id`),
          UNIQUE KEY `household_no` (`household_no`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `users` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `username` varchar(50) NOT NULL,
          `password` varchar(255) NOT NULL,
          `full_name` varchar(100) NOT NULL,
          `email` varchar(100) DEFAULT NULL,
          `phone` varchar(20) DEFAULT NULL,
          `status` varchar(20) NOT NULL DEFAULT 'Active',
          `role` varchar(20) NOT NULL DEFAULT 'Staff',
          `archived_at` datetime DEFAULT NULL,
          PRIMARY KEY (`id`),
          UNIQUE KEY `username` (`username`),
          UNIQUE KEY `unique_email` (`email`),
          UNIQUE KEY `unique_phone` (`phone`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `staff_codes` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `code` varchar(30) NOT NULL,
          `role` varchar(20) NOT NULL DEFAULT 'BHW',
          `is_used` tinyint(1) NOT NULL DEFAULT 0,
          `used_by` varchar(50) DEFAULT NULL,
          `created_at` datetime DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          UNIQUE KEY `code` (`code`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `patients` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `household_id` int(11) DEFAULT NULL,
          `full_name` varchar(100) NOT NULL,
          `birthdate` date NOT NULL,
          `sex` varchar(10) NOT NULL,
          `contact` varchar(30) DEFAULT NULL,
          `address` varchar(150) DEFAULT NULL,
          `email` varchar(100) DEFAULT NULL,
          `verification_status` varchar(20) NOT NULL DEFAULT 'Verified',
          `priority_group` varchar(50) NOT NULL DEFAULT 'General',
          `allergies` varchar(255) DEFAULT NULL,
          `rejection_reason` varchar(255) DEFAULT NULL,
          `preferred_schedule_id` int(11) DEFAULT NULL,
          PRIMARY KEY (`id`),
          UNIQUE KEY `full_name` (`full_name`,`birthdate`),
          KEY `household_id` (`household_id`),
          CONSTRAINT `patients_ibfk_1` FOREIGN KEY (`household_id`) REFERENCES `households` (`id`) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `schedules` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `service` varchar(100) NOT NULL,
          `doctor` varchar(100) NOT NULL,
          `sched_date` date NOT NULL,
          `sched_time` time NOT NULL,
          `place` varchar(150) NOT NULL,
          `status` varchar(15) NOT NULL DEFAULT 'Active',
          `max_slots` int(11) DEFAULT NULL,
          PRIMARY KEY (`id`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `visits` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `patient_id` int(11) NOT NULL,
          `visit_date` date NOT NULL,
          `reason` varchar(255) NOT NULL,
          `schedule_id` int(11) DEFAULT NULL,
          `attending_provider` varchar(100) DEFAULT NULL,
          `bp` varchar(20) DEFAULT NULL,
          `temperature` varchar(20) DEFAULT NULL,
          `weight_kg` varchar(20) DEFAULT NULL,
          `diagnosis` text DEFAULT NULL,
          `treatment` text DEFAULT NULL,
          `disposition` varchar(50) DEFAULT 'Treated & Discharged',
          `follow_up_date` date DEFAULT NULL,
          `followup_reminded_at` datetime DEFAULT NULL,
          `referral_details` varchar(255) DEFAULT NULL,
          `created_at` datetime DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          KEY `patient_id` (`patient_id`),
          KEY `schedule_id` (`schedule_id`),
          CONSTRAINT `visits_ibfk_1` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE,
          CONSTRAINT `visits_ibfk_2` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `notices` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `schedule_id` int(11) NOT NULL,
          `household_id` int(11) DEFAULT NULL,
          `patient_id` int(11) DEFAULT NULL,
          `received` tinyint(1) NOT NULL DEFAULT 0,
          `email_sent` tinyint(1) NOT NULL DEFAULT 0,
          `emailed_at` datetime DEFAULT NULL,
          `email_status` varchar(20) NOT NULL DEFAULT 'Not Sent',
          `email_error` varchar(255) DEFAULT NULL,
          PRIMARY KEY (`id`),
          UNIQUE KEY `schedule_id` (`schedule_id`,`household_id`),
          UNIQUE KEY `uniq_notice_schedule_patient` (`schedule_id`,`patient_id`),
          KEY `household_id` (`household_id`),
          KEY `patient_id` (`patient_id`),
          CONSTRAINT `notices_ibfk_1` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE CASCADE,
          CONSTRAINT `notices_ibfk_2` FOREIGN KEY (`household_id`) REFERENCES `households` (`id`) ON DELETE CASCADE,
          CONSTRAINT `notices_ibfk_3` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `schedule_attendance` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `schedule_id` int(11) NOT NULL,
          `patient_id` int(11) NOT NULL,
          `queue_no` int(11) DEFAULT NULL,
          `status` varchar(20) NOT NULL DEFAULT 'Scheduled',
          `checked_in_at` datetime DEFAULT NULL,
          `completed_at` datetime DEFAULT NULL,
          `completed_by` varchar(100) DEFAULT NULL,
          `visit_id` int(11) DEFAULT NULL,
          `triage_bp` varchar(20) DEFAULT NULL,
          `triage_temperature` varchar(20) DEFAULT NULL,
          `triage_weight_kg` varchar(20) DEFAULT NULL,
          `triage_recorded_by` varchar(100) DEFAULT NULL,
          `triage_recorded_at` datetime DEFAULT NULL,
          PRIMARY KEY (`id`),
          UNIQUE KEY `uniq_schedule_patient` (`schedule_id`,`patient_id`),
          KEY `idx_sa_schedule` (`schedule_id`),
          KEY `idx_sa_patient` (`patient_id`),
          KEY `idx_sa_visit` (`visit_id`),
          CONSTRAINT `sa_ibfk_schedule` FOREIGN KEY (`schedule_id`) REFERENCES `schedules` (`id`) ON DELETE CASCADE,
          CONSTRAINT `sa_ibfk_patient` FOREIGN KEY (`patient_id`) REFERENCES `patients` (`id`) ON DELETE CASCADE,
          CONSTRAINT `sa_ibfk_visit` FOREIGN KEY (`visit_id`) REFERENCES `visits` (`id`) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `audit_logs` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `user_id` int(11) DEFAULT NULL,
          `username` varchar(50) DEFAULT NULL,
          `action` varchar(60) NOT NULL,
          `target_type` varchar(40) NOT NULL,
          `target_id` int(11) DEFAULT NULL,
          `details` text DEFAULT NULL,
          `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          KEY `idx_audit_created` (`created_at`),
          KEY `idx_audit_user` (`user_id`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `password_reset_otps` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `token_hash` varchar(64) NOT NULL,
          `user_id` int(11) NOT NULL,
          `otp_hash` varchar(64) NOT NULL,
          `contact` varchar(100) NOT NULL,
          `expires_at` double NOT NULL,
          `attempts` int(11) NOT NULL DEFAULT 0,
          `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          UNIQUE KEY `uniq_otp_token_hash` (`token_hash`),
          KEY `idx_otp_user` (`user_id`),
          KEY `idx_otp_expires` (`expires_at`),
          CONSTRAINT `otp_ibfk_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
        """
        CREATE TABLE IF NOT EXISTS `resident_inquiries` (
          `id` int(11) NOT NULL AUTO_INCREMENT,
          `full_name` varchar(100) NOT NULL,
          `purok` varchar(50) NOT NULL,
          `contact` varchar(100) NOT NULL,
          `category` varchar(60) NOT NULL,
          `message` text NOT NULL,
          `status` varchar(20) NOT NULL DEFAULT 'Open',
          `staff_notes` text DEFAULT NULL,
          `resolved_by` varchar(100) DEFAULT NULL,
          `resolved_at` datetime DEFAULT NULL,
          `created_at` datetime DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (`id`),
          KEY `idx_inquiry_status` (`status`),
          KEY `idx_inquiry_created` (`created_at`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci
        """,
    ]
    with conn.cursor() as cur:
        for s in stmts:
            cur.execute(s)


def _create_base_tables_sqlite(conn) -> None:
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
    except sqlite3.OperationalError:
        pass
    stmts = [
        """
        CREATE TABLE IF NOT EXISTS households (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          household_no VARCHAR(30) NOT NULL UNIQUE,
          head_name VARCHAR(100) NOT NULL,
          address VARCHAR(150) NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          username VARCHAR(50) NOT NULL UNIQUE,
          password VARCHAR(255) NOT NULL,
          full_name VARCHAR(100) NOT NULL,
          email VARCHAR(100) UNIQUE,
          phone VARCHAR(20) UNIQUE,
          status VARCHAR(20) NOT NULL DEFAULT 'Active',
          role VARCHAR(20) NOT NULL DEFAULT 'Staff',
          archived_at DATETIME DEFAULT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS staff_codes (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          code VARCHAR(30) NOT NULL UNIQUE,
          role VARCHAR(20) NOT NULL DEFAULT 'BHW',
          is_used INTEGER NOT NULL DEFAULT 0,
          used_by VARCHAR(50) DEFAULT NULL,
          created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS patients (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          household_id INTEGER DEFAULT NULL,
          full_name VARCHAR(100) NOT NULL,
          birthdate DATE NOT NULL,
          sex VARCHAR(10) NOT NULL,
          contact VARCHAR(30) DEFAULT NULL,
          address VARCHAR(150) DEFAULT NULL,
          email VARCHAR(100) DEFAULT NULL,
          verification_status VARCHAR(20) NOT NULL DEFAULT 'Verified',
          priority_group VARCHAR(50) NOT NULL DEFAULT 'General',
          allergies VARCHAR(255) DEFAULT NULL,
          rejection_reason VARCHAR(255) DEFAULT NULL,
          preferred_schedule_id INTEGER DEFAULT NULL,
          UNIQUE (full_name, birthdate),
          FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE SET NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schedules (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          service VARCHAR(100) NOT NULL,
          doctor VARCHAR(100) NOT NULL,
          sched_date DATE NOT NULL,
          sched_time TIME NOT NULL,
          place VARCHAR(150) NOT NULL,
          status VARCHAR(15) NOT NULL DEFAULT 'Active',
          max_slots INTEGER DEFAULT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS visits (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          patient_id INTEGER NOT NULL,
          visit_date DATE NOT NULL,
          reason VARCHAR(255) NOT NULL,
          schedule_id INTEGER DEFAULT NULL,
          attending_provider VARCHAR(100) DEFAULT NULL,
          bp VARCHAR(20) DEFAULT NULL,
          temperature VARCHAR(20) DEFAULT NULL,
          weight_kg VARCHAR(20) DEFAULT NULL,
          diagnosis TEXT DEFAULT NULL,
          treatment TEXT DEFAULT NULL,
          disposition VARCHAR(50) DEFAULT 'Treated & Discharged',
          follow_up_date DATE DEFAULT NULL,
          followup_reminded_at DATETIME DEFAULT NULL,
          referral_details VARCHAR(255) DEFAULT NULL,
          created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
          FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE SET NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS notices (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          schedule_id INTEGER NOT NULL,
          household_id INTEGER DEFAULT NULL,
          patient_id INTEGER DEFAULT NULL,
          received INTEGER NOT NULL DEFAULT 0,
          email_sent INTEGER NOT NULL DEFAULT 0,
          emailed_at DATETIME DEFAULT NULL,
          email_status VARCHAR(20) NOT NULL DEFAULT 'Not Sent',
          email_error VARCHAR(255) DEFAULT NULL,
          UNIQUE (schedule_id, household_id),
          UNIQUE (schedule_id, patient_id),
          FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE CASCADE,
          FOREIGN KEY (household_id) REFERENCES households(id) ON DELETE CASCADE,
          FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS schedule_attendance (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          schedule_id INTEGER NOT NULL,
          patient_id INTEGER NOT NULL,
          queue_no INTEGER DEFAULT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'Scheduled',
          checked_in_at DATETIME DEFAULT NULL,
          completed_at DATETIME DEFAULT NULL,
          completed_by VARCHAR(100) DEFAULT NULL,
          visit_id INTEGER DEFAULT NULL,
          triage_bp VARCHAR(20) DEFAULT NULL,
          triage_temperature VARCHAR(20) DEFAULT NULL,
          triage_weight_kg VARCHAR(20) DEFAULT NULL,
          triage_recorded_by VARCHAR(100) DEFAULT NULL,
          triage_recorded_at DATETIME DEFAULT NULL,
          UNIQUE (schedule_id, patient_id),
          FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE CASCADE,
          FOREIGN KEY (patient_id) REFERENCES patients(id) ON DELETE CASCADE,
          FOREIGN KEY (visit_id) REFERENCES visits(id) ON DELETE SET NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER DEFAULT NULL,
          username VARCHAR(50) DEFAULT NULL,
          action VARCHAR(60) NOT NULL,
          target_type VARCHAR(40) NOT NULL,
          target_id INTEGER DEFAULT NULL,
          details TEXT DEFAULT NULL,
          created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS password_reset_otps (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          token_hash VARCHAR(64) NOT NULL UNIQUE,
          user_id INTEGER NOT NULL,
          otp_hash VARCHAR(64) NOT NULL,
          contact VARCHAR(100) NOT NULL,
          expires_at REAL NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0,
          created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS resident_inquiries (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          full_name VARCHAR(100) NOT NULL,
          purok VARCHAR(50) NOT NULL,
          contact VARCHAR(100) NOT NULL,
          category VARCHAR(60) NOT NULL,
          message TEXT NOT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'Open',
          staff_notes TEXT DEFAULT NULL,
          resolved_by VARCHAR(100) DEFAULT NULL,
          resolved_at DATETIME DEFAULT NULL,
          created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """,
    ]
    for s in stmts:
        conn.execute(s)


def _run_migrations(conn) -> None:
    # 1. patients columns
    patient_migrations: List[Tuple[str, str, str]] = [
        ("email", "VARCHAR(100) DEFAULT NULL", "VARCHAR(100) DEFAULT NULL"),
        (
            "verification_status",
            "VARCHAR(20) NOT NULL DEFAULT 'Verified'",
            "VARCHAR(20) NOT NULL DEFAULT 'Verified'",
        ),
        (
            "priority_group",
            "VARCHAR(50) NOT NULL DEFAULT 'General'",
            "VARCHAR(50) NOT NULL DEFAULT 'General'",
        ),
        ("allergies", "VARCHAR(255) DEFAULT NULL", "VARCHAR(255) DEFAULT NULL"),
        ("rejection_reason", "VARCHAR(255) DEFAULT NULL", "VARCHAR(255) DEFAULT NULL"),
        ("preferred_schedule_id", "INT(11) DEFAULT NULL", "INTEGER DEFAULT NULL"),
    ]
    for col, my_def, sq_def in patient_migrations:
        _add_column_if_missing(conn, "patients", col, my_def, sq_def)

    # 2. visits columns
    visit_migrations: List[Tuple[str, str, str]] = [
        ("schedule_id", "INT(11) DEFAULT NULL", "INTEGER DEFAULT NULL"),
        ("attending_provider", "VARCHAR(100) DEFAULT NULL", "VARCHAR(100) DEFAULT NULL"),
        ("bp", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("temperature", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("weight_kg", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("diagnosis", "TEXT DEFAULT NULL", "TEXT DEFAULT NULL"),
        ("treatment", "TEXT DEFAULT NULL", "TEXT DEFAULT NULL"),
        (
            "disposition",
            "VARCHAR(50) DEFAULT 'Treated & Discharged'",
            "VARCHAR(50) DEFAULT 'Treated & Discharged'",
        ),
        ("follow_up_date", "DATE DEFAULT NULL", "DATE DEFAULT NULL"),
        ("followup_reminded_at", "DATETIME DEFAULT NULL", "DATETIME DEFAULT NULL"),
        ("referral_details", "VARCHAR(255) DEFAULT NULL", "VARCHAR(255) DEFAULT NULL"),
        ("created_at", "DATETIME DEFAULT CURRENT_TIMESTAMP", "DATETIME DEFAULT NULL"),
    ]
    for col, my_def, sq_def in visit_migrations:
        _add_column_if_missing(conn, "visits", col, my_def, sq_def)

    # 2b. schedule_attendance triage columns
    triage_migrations: List[Tuple[str, str, str]] = [
        ("triage_bp", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("triage_temperature", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("triage_weight_kg", "VARCHAR(20) DEFAULT NULL", "VARCHAR(20) DEFAULT NULL"),
        ("triage_recorded_by", "VARCHAR(100) DEFAULT NULL", "VARCHAR(100) DEFAULT NULL"),
        ("triage_recorded_at", "DATETIME DEFAULT NULL", "DATETIME DEFAULT NULL"),
    ]
    for col, my_def, sq_def in triage_migrations:
        _add_column_if_missing(conn, "schedule_attendance", col, my_def, sq_def)

    # 3. notices columns (preserve existing household_id FK intact)
    notice_migrations: List[Tuple[str, str, str]] = [
        ("patient_id", "INT(11) DEFAULT NULL", "INTEGER DEFAULT NULL"),
        ("email_sent", "TINYINT(1) NOT NULL DEFAULT 0", "INTEGER NOT NULL DEFAULT 0"),
        ("emailed_at", "DATETIME DEFAULT NULL", "DATETIME DEFAULT NULL"),
        (
            "email_status",
            "VARCHAR(20) NOT NULL DEFAULT 'Not Sent'",
            "VARCHAR(20) NOT NULL DEFAULT 'Not Sent'",
        ),
        ("email_error", "VARCHAR(255) DEFAULT NULL", "VARCHAR(255) DEFAULT NULL"),
    ]
    for col, my_def, sq_def in notice_migrations:
        _add_column_if_missing(conn, "notices", col, my_def, sq_def)

    # 4. staff_codes role column
    _add_column_if_missing(
        conn,
        "staff_codes",
        "role",
        "VARCHAR(20) NOT NULL DEFAULT 'BHW'",
        "VARCHAR(20) NOT NULL DEFAULT 'BHW'",
    )

    # 5. schedules optional slot capacity
    _add_column_if_missing(
        conn,
        "schedules",
        "max_slots",
        "INT(11) DEFAULT NULL",
        "INTEGER DEFAULT NULL",
    )

    # 6. audit_logs details column (safe idempotent add + widen VARCHAR(255) -> TEXT on MySQL for before/after diffs)
    _add_column_if_missing(
        conn,
        "audit_logs",
        "details",
        "TEXT DEFAULT NULL",
        "TEXT DEFAULT NULL",
    )
    if DB_BACKEND == "mysql":
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'audit_logs' AND COLUMN_NAME = 'details'",
                    (DB_NAME,),
                )
                row = cur.fetchone()
                if row and str(row.get("DATA_TYPE") or "").lower() == "varchar":
                    cur.execute("ALTER TABLE `audit_logs` MODIFY COLUMN `details` TEXT DEFAULT NULL")
        except Exception as exc:
            print(f"[DB Migration Error] Failed widening audit_logs.details to TEXT: {exc}", file=sys.stderr)
            raise

    # On existing MySQL DBs where notices.household_id was NOT NULL, allow NULL
    # so verified patients without a household_id can also receive notices while
    # keeping the existing household_id foreign key and rows intact.
    if DB_BACKEND == "mysql" and _table_exists(conn, "notices") and not _column_is_nullable_mysql(conn, "notices", "household_id"):
        try:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE `notices` MODIFY COLUMN `household_id` INT(11) DEFAULT NULL")
        except Exception as exc:
            print(f"[DB Migration Error] Failed making notices.household_id nullable: {exc}", file=sys.stderr)
            raise

    # Ensure unique (schedule_id, patient_id) index exists on notices to prevent duplicate patient notices
    if _table_exists(conn, "notices") and not _index_exists(conn, "notices", "uniq_notice_schedule_patient"):
        try:
            if DB_BACKEND == "mysql":
                with conn.cursor() as cur:
                    cur.execute(
                        "ALTER TABLE `notices` "
                        "ADD UNIQUE KEY `uniq_notice_schedule_patient` (`schedule_id`, `patient_id`)"
                    )
            else:
                conn.execute(
                    "CREATE UNIQUE INDEX uniq_notice_schedule_patient "
                    "ON notices (schedule_id, patient_id)"
                )
        except Exception as exc:
            print(
                f"[DB Migration Error] Failed creating unique index 'uniq_notice_schedule_patient': {exc}",
                file=sys.stderr,
            )
            raise


DEFAULT_ADMIN_PASSWORD_HASH = "$2y$12$AiQEugISqLVAH/vFuWp3N.gZm5zgkQdq07VTT8TjF87Q/I0/BtXBG"
_LEGACY_BROKEN_ADMIN_HASH = "$2y$10$UfGmDX8BKdlUurCliyRiqembDXdTVOZiWvjqwysnTF39lE7USKAwq"


def _should_seed_demo_defaults() -> bool:
    """
    In default BAYOG_DB_MODE=auto (or sqlite), seed demo data & default admin on an empty DB.
    In strict clinic mode (BAYOG_DB_MODE=mysql), skip automatic demo/default-admin seeding
    unless BAYOG_SEED_DEMO=1 is explicitly set (use create_admin.py for clinic deployments).
    """
    if _resolve_db_mode() == "mysql":
        return os.getenv("BAYOG_SEED_DEMO", "0").strip().lower() in ("1", "true", "yes", "on")
    return True


def _seed_defaults_if_empty() -> None:
    if not _should_seed_demo_defaults():
        return
    from datetime import date as _date

    # Repair legacy broken admin seed hash if untouched, without affecting custom passwords
    run(
        "UPDATE users SET password = %s WHERE username = 'admin' AND password = %s",
        (DEFAULT_ADMIN_PASSWORD_HASH, _LEGACY_BROKEN_ADMIN_HASH),
    )

    # Only seed default Admin + initial fictional sample records on an empty database
    u_count = query("SELECT COUNT(*) AS n FROM users", one=True)["n"]
    if u_count == 0:
        run(
            "INSERT INTO users (username, password, full_name, email, phone, status, role) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', 'Admin')",
            (
                "admin",
                DEFAULT_ADMIN_PASSWORD_HASH,
                "Health Center Admin",
                "admin@example.com",
                "09123456789",
            ),
        )

    h_count = query("SELECT COUNT(*) AS n FROM households", one=True)["n"]
    p_count = query("SELECT COUNT(*) AS n FROM patients", one=True)["n"]
    s_count = query("SELECT COUNT(*) AS n FROM schedules", one=True)["n"]

    if h_count == 0 and p_count == 0 and s_count == 0:
        for hno, head, addr in (
            ("H-001", "Dela Cruz, Juan", "Purok 1, Brgy. Bayog"),
            ("H-002", "Santos, Maria", "Purok 2, Brgy. Bayog"),
            ("H-003", "Reyes, Pedro", "Purok 3, Brgy. Bayog"),
        ):
            run(
                insert_ignore_sql(
                    "households (household_no, head_name, address)", "VALUES (%s, %s, %s)"
                ),
                (hno, head, addr),
            )

        for hh_id, name, bd, sex, contact, addr, email, pgroup in (
            (1, "Dela Cruz, Juan", "1990-04-15", "Male", "09171234501", "Purok 1, Brgy. Bayog", "juan.delacruz@example.com", "General"),
            (2, "Santos, Maria", "1994-08-22", "Female", "09171234502", "Purok 2, Brgy. Bayog", "maria.santos@example.com", "General"),
            (3, "Reyes, Pedro", "1958-11-09", "Male", "09171234503", "Purok 3, Brgy. Bayog", "pedro.reyes@example.com", "Senior Citizen"),
            (None, "Garcia, Elena", "1999-02-18", "Female", "09171234504", "Purok 4, Brgy. Bayog", "elena.garcia@example.com", "General"),
        ):
            run(
                insert_ignore_sql(
                    "patients (household_id, full_name, birthdate, sex, contact, address, email, verification_status, priority_group)",
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'Verified', %s)",
                ),
                (hh_id, name, bd, sex, contact, addr, email, pgroup),
            )

        run(
            "INSERT INTO schedules (service, doctor, sched_date, sched_time, place, status) "
            "VALUES (%s, %s, %s, %s, %s, 'Active')",
            (
                "Free Dental Cleaning",
                "Dr. Ramon Santos",
                _date.today().isoformat(),
                "13:00:00",
                "Barangay Bayog Health Center",
            ),
        )


def init_db() -> str:
    global _INITIALIZED
    detect_backend()
    with get_connection() as conn:
        if DB_BACKEND == "mysql":
            _create_base_tables_mysql(conn)
        else:
            _create_base_tables_sqlite(conn)
        _run_migrations(conn)
    _seed_defaults_if_empty()
    _INITIALIZED = True
    return DB_BACKEND
