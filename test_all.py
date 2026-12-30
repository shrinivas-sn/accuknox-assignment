"""Offline tests for the three programs: python -B test_all.py"""

import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent


def load(folder, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


books = load("1-books", "books")
scores = load("2-scores", "scores")
users = load("3-csv", "import_users")


class AssignmentTests(unittest.TestCase):
    def test_books_saved_once_and_updated(self):
        conn = sqlite3.connect(":memory:")
        books.save_books(conn, [{"key": "k1", "title": "Old"}])
        books.save_books(conn, [{"key": "k1", "title": "New", "author_name": ["A", "B"]}, {"title": "no key"}])
        self.assertEqual(conn.execute("SELECT title, author, year FROM books").fetchall(), [("New", "A, B", None)])

    def test_scores_from_sample_api(self):
        server, url = scores.start_sample_api()
        try:
            data = scores.fetch_scores(url)
        finally:
            server.shutdown()
        self.assertEqual(len(data), 6)
        self.assertEqual(scores.average(data), 79.5)

    def test_csv_skips_duplicates_and_bad_rows(self):
        conn = sqlite3.connect(":memory:")
        self.assertEqual(users.import_csv(conn, ROOT / "3-csv" / "users.csv"), (3, 1, [6, 7]))
        self.assertEqual(users.import_csv(conn, ROOT / "3-csv" / "users.csv"), (0, 4, [6, 7]))

    def test_csv_without_columns_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.csv"
            path.write_text("a,b\n1,2\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                users.import_csv(sqlite3.connect(":memory:"), path)


if __name__ == "__main__":
    unittest.main()
