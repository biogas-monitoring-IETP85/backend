"""One-time CLI setup script to create the initial Admin user securely."""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.database import get_connection, init_db
from app.services.auth import create_initial_admin


def main() -> None:
    settings = get_settings()
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        existing = conn.execute("SELECT email FROM users WHERE role = 'admin' LIMIT 1").fetchone()
        if existing is not None:
            print(f"Initial admin account already exists ({existing['email']}). Aborting.")
            sys.exit(1)

        full_name = input("Admin full name: ").strip()
        email = input("Admin email: ").strip()
        password = getpass.getpass("Admin password (min 8 chars, letters + numbers): ")
        confirm = getpass.getpass("Confirm admin password: ")
        if password != confirm:
            print("Error: passwords do not match.")
            sys.exit(1)

        admin = create_initial_admin(conn, full_name, email, password)
        print(f"Initial admin created: {admin['email']} (role={admin['role']})")
    except (ValueError, RuntimeError) as exc:
        print(f"Error: {exc}")
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
