"""CLI utility for creating and restoring verified SQLite database backups."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.database import create_backup, restore_backup


def main() -> None:
    parser = argparse.ArgumentParser(description="Biogas SQLite backup & restore utility")
    sub = parser.add_subparsers(dest="cmd", required=True)

    b_parser = sub.add_parser("backup", help="Create a verified SQLite backup")
    b_parser.add_argument("--tag", choices=["manual", "daily", "pre_demo"], default="manual")

    r_parser = sub.add_parser("restore", help="Verify and restore a SQLite backup")
    r_parser.add_argument("backup_file", help="Path to .db backup file")

    args = parser.parse_args()
    settings = get_settings()

    if args.cmd == "backup":
        dest = create_backup(settings.db_path, settings.backup_dir, tag=args.tag)
        print(f"Backup created and verified: {dest}")
    elif args.cmd == "restore":
        restore_backup(Path(args.backup_file), settings.db_path)
        print(f"Database restored and verified from: {args.backup_file}")


if __name__ == "__main__":
    main()
