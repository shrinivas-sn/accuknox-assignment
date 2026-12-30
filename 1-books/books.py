"""Fetch books from the Open Library API, store them in SQLite, then show them."""

import argparse
import json
import sqlite3
import sys
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

API = "https://openlibrary.org/search.json"
DB = Path(__file__).with_name("books.db")


def fetch_books(query, limit):
    params = urllib.parse.urlencode(
        {"q": query, "limit": limit, "fields": "key,title,author_name,first_publish_year"}
    )
    request = urllib.request.Request(f"{API}?{params}", headers={"User-Agent": "books-demo"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["docs"]


def save_books(conn, books):
    """Insert or update by the API's own key, so running twice makes no duplicates."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS books "
        "(key TEXT PRIMARY KEY, title TEXT NOT NULL, author TEXT, year INTEGER)"
    )
    rows = [
        (b["key"], b["title"], ", ".join(b.get("author_name", [])), b.get("first_publish_year"))
        for b in books
        if b.get("key") and b.get("title")
    ]
    with conn:  # one transaction: all rows or none
        conn.executemany(
            "INSERT INTO books VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
            "title = excluded.title, author = excluded.author, year = excluded.year",
            rows,
        )
    return len(rows)


def show_books(conn):
    print(f"{'Year':<6}{'Title':<60}Author")
    for title, author, year in conn.execute("SELECT title, author, year FROM books ORDER BY year, title"):
        print(f"{year or '-':<6}{title[:58]:<60}{author or 'Unknown'}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # book titles are not all ASCII
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", default="python programming")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()

    try:
        books = fetch_books(args.query, args.limit)
    except (OSError, ValueError, KeyError) as error:  # network, HTTP or bad JSON
        sys.exit(f"Could not fetch books: {error}")

    with closing(sqlite3.connect(DB)) as conn:
        print(f"Saved {save_books(conn, books)} books to {DB.name}\n")
        show_books(conn)


if __name__ == "__main__":
    main()
