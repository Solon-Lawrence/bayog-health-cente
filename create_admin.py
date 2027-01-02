"""
CLI helper to create or reset an Admin account for Barangay Bayog Health Center.

Usage examples:
  # Reset (or create) the default demo Admin account: admin / admin1234
  .\\.venv\\Scripts\\python.exe create_admin.py --reset-default

  # Create or reset a custom Admin account
  .\\.venv\\Scripts\\python.exe create_admin.py --username admin --password YourStrongPassword123!
"""

import argparse
import getpass
import sys
from typing import Optional

import bcrypt

from database import get_backend, init_db, insert, query, run


def hash_admin_password(plain: str) -> str:
    encoded = plain.encode("utf-8")
    if len(encoded) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if len(encoded) > 72:
        raise ValueError("Password must be 72 bytes or fewer (bcrypt limit).")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8").replace("$2b$", "$2y$")


def ensure_admin_account(
    username: str,
    password: str,
    full_name: str = "Health Center Admin",
    email: Optional[str] = "admin@example.com",
    phone: Optional[str] = "09123456789",
) -> str:
    backend = init_db()
    backend_label = "MySQL" if backend == "mysql" else "SQLite Fallback"
    uname = username.strip()
    if len(uname) < 3 or len(uname) > 50:
        raise ValueError("Username must be between 3 and 50 characters.")

    pw_hash = hash_admin_password(password)
    existing = query("SELECT id FROM users WHERE username = %s", (uname,), one=True)
    if existing:
        run(
            "UPDATE users SET password = %s, full_name = %s, status = 'Active', role = 'Admin', archived_at = NULL "
            "WHERE id = %s",
            (pw_hash, full_name.strip()[:100] or "Health Center Admin", existing["id"]),
        )
        action = "Updated/reset existing"
    else:
        insert(
            "INSERT INTO users (username, password, full_name, email, phone, status, role) "
            "VALUES (%s, %s, %s, %s, %s, 'Active', 'Admin')",
            (
                uname,
                pw_hash,
                full_name.strip()[:100] or "Health Center Admin",
                (email or "").strip()[:100] or None,
                (phone or "").strip()[:20] or None,
            ),
        )
        action = "Created new"

    return f"[{backend_label}] {action} Admin account '{uname}' (status=Active, role=Admin)."


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create or reset an Admin account for Barangay Bayog Health Center."
    )
    parser.add_argument(
        "--reset-default",
        action="store_true",
        help="Create or reset the default demo Admin account (admin / admin1234).",
    )
    parser.add_argument("--username", default="admin", help="Admin username (default: admin)")
    parser.add_argument("--password", default="", help="Admin password (8-72 characters)")
    parser.add_argument("--full-name", default="Health Center Admin", help="Display name")
    parser.add_argument("--email", default="admin@example.com", help="Email address")
    parser.add_argument("--phone", default="09123456789", help="11-digit PH mobile number")
    args = parser.parse_args(argv)

    if args.reset_default:
        username = "admin"
        password = "admin1234"
        full_name = "Health Center Admin"
        email = "admin@example.com"
        phone = "09123456789"
    else:
        username = args.username.strip() or "admin"
        password = args.password
        if not password:
            if not sys.stdin.isatty():
                print(
                    "Error: Provide --reset-default or --password when running non-interactively.",
                    file=sys.stderr,
                )
                return 1
            password = getpass.getpass(f"Enter new password for Admin '{username}' (min 8 chars): ")
            confirm = getpass.getpass("Confirm password: ")
            if password != confirm:
                print("Error: Passwords do not match.", file=sys.stderr)
                return 1
        full_name = args.full_name
        email = args.email
        phone = args.phone

    try:
        msg = ensure_admin_account(
            username=username,
            password=password,
            full_name=full_name,
            email=email,
            phone=phone,
        )
        print(msg)
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
