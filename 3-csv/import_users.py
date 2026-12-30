"""Import names and emails from a CSV file into SQLite."""

import argparse
import csv
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).parent
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")  # a simple shape check, not full RFC 5322


def import_csv(conn, csv_path):
    """Add valid rows; emails are unique. Returns (added, duplicates, invalid line numbers)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users "
        "(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE)"
    )
    added, duplicates, invalid = 0, 0, []
    # utf-8-sig also reads files saved by Excel, which start with a byte-order mark
    with open(csv_path, newline="", encoding="utf-8-sig") as file, conn:
        reader = csv.DictReader(file)
        if not {"name", "email"} <= set(reader.fieldnames or []):
            raise ValueError("the CSV needs 'name' and 'email' columns")
        for row in reader:
            name = (row["name"] or "").strip()
            email = (row["email"] or "").strip().lower()
            if not name or not EMAIL.match(email):
                invalid.append(reader.line_num)
                continue
            cursor = conn.execute(
                "INSERT INTO users (name, email) VALUES (?, ?) ON CONFLICT(email) DO NOTHING",
                (name, email),
            )
            added += cursor.rowcount
            duplicates += 1 - cursor.rowcount
    return added, duplicates, invalid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", nargs="?", default=HERE / "users.csv")
    parser.add_argument("--db", default=HERE / "users.db")
    args = parser.parse_args()

    with closing(sqlite3.connect(args.db)) as conn:
        try:
            added, duplicates, invalid = import_csv(conn, args.csv_file)
        except (OSError, ValueError, csv.Error) as error:
            sys.exit(f"Import failed, nothing saved: {error}")
        print(f"Added: {added}  Duplicates skipped: {duplicates}  Invalid lines: {invalid}")
        for user_id, name, email in conn.execute("SELECT id, name, email FROM users ORDER BY id"):
            print(f"{user_id:<4}{name:<20}{email}")


if __name__ == "__main__":
    main()
