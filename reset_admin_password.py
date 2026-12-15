#!/usr/bin/env python3
"""Reset the password of an administrator user in the vik2doist SQLite database.

Usage (inside Docker container):
    python reset_admin_password.py
    python reset_admin_password.py --username admin
    python reset_admin_password.py --username admin --password "NewSecurePassword"
    python reset_admin_password.py --username myadmin --create
"""

import argparse
import getpass
import os
import sys

import config_db


def _read_password(args):
    if args.password is not None:
        pw = args.password
    elif args.password_stdin:
        pw = sys.stdin.readline().rstrip("\r\n")
    else:
        pw = getpass.getpass("New admin password (min. 4 characters): ")
        confirm = getpass.getpass("Confirm new password: ")
        if pw != confirm:
            print("Error: Passwords do not match.", file=sys.stderr)
            sys.exit(1)

    if len(pw) < 4:
        print("Error: Password must be at least 4 characters long.", file=sys.stderr)
        sys.exit(1)
    return pw


def _find_target_user(conn, username):
    if username:
        row = conn.execute(
            "SELECT id, username, role, is_active FROM users WHERE LOWER(username) = LOWER(?)",
            (username.strip(),),
        ).fetchone()
    else:
        # Default to the primary administrator account (lowest ID with admin role)
        row = conn.execute(
            "SELECT id, username, role, is_active FROM users WHERE role = 'admin' ORDER BY id ASC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "username": row[1],
        "role": row[2],
        "is_active": bool(row[3]),
    }


def main():
    parser = argparse.ArgumentParser(
        description="Reset the password of an administrator account in vik2doist."
    )
    parser.add_argument(
        "--username",
        "-u",
        default="",
        help="Admin username to reset (defaults to the first admin user in the database).",
    )
    parser.add_argument(
        "--password",
        "-p",
        default=None,
        help="New password (if omitted, prompts interactively without echoing).",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from the first line of stdin.",
    )
    parser.add_argument(
        "--create",
        action="store_true",
        help="Create the admin user if --username does not exist yet.",
    )
    parser.add_argument(
        "--db-path",
        default="",
        help="Override SQLite database path (defaults to DB_PATH env var or /data/sync.db).",
    )
    args = parser.parse_args()

    db_path = args.db_path or os.environ.get("DB_PATH") or config_db.DEFAULT_DB_PATH
    conn = config_db.open_db(db_path)
    try:
        target = _find_target_user(conn, args.username)

        if target is None:
            if args.create and args.username.strip():
                new_password = _read_password(args)
                created = config_db.create_user(
                    conn,
                    username=args.username.strip(),
                    password=new_password,
                    display_name=args.username.strip(),
                    role="admin",
                )
                print(f"Created new admin user '{created['username']}' (id={created['id']}).")
                return

            if args.username:
                print(
                    f"Error: User '{args.username}' not found. Pass --create to create a new admin user.",
                    file=sys.stderr,
                )
            else:
                print("Error: No admin user found in database.", file=sys.stderr)
            sys.exit(1)

        if target["role"] != "admin":
            print(
                f"Error: User '{target['username']}' is not an admin (role='{target['role']}').",
                file=sys.stderr,
            )
            sys.exit(1)

        new_password = _read_password(args)
        now = config_db.utc_now_iso()
        conn.execute(
            "UPDATE users SET password_hash = ?, is_active = 1, updated_at = ? WHERE id = ?",
            (config_db.hash_password(new_password), now, target["id"]),
        )
        conn.commit()
        reactivated = " and account reactivated" if not target["is_active"] else ""
        print(f"Password updated{reactivated} for admin user '{target['username']}' (id={target['id']}).")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
