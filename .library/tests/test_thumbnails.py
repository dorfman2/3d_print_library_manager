"""
One-time reset of '__failed__' thumbnails (scanner.migrate_db).

Before the three.js pin every browser render failed and was stored as
'__failed__', which nothing ever retried.
"""

from pathlib import Path

import pytest

import scanner
import server


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "library.db"
    monkeypatch.setattr(scanner, "DB_PATH", path)
    # An old database: schema present, user_version still 0.
    conn = scanner.get_db()
    conn.executescript(scanner.SCHEMA_SQL)
    conn.execute(
        """INSERT INTO folders (path, name, raw_name, category, created_at, updated_at)
           VALUES ('/lib/F', 'F', 'F', 'Cat', 'now', 'now')"""
    )
    for name, thumb in [("a.stl", "__failed__"), ("b.3mf", "b.png"), ("c.obj", None)]:
        conn.execute(
            """INSERT INTO files (folder_id, path, filename, format, size_bytes,
                   modified_at, content_hash, thumbnail)
               VALUES (1, ?, ?, ?, 10, 'now', ?, ?)""",
            (f"/lib/F/{name}", name, name.split(".")[1], name, thumb),
        )
    conn.commit()
    conn.close()
    return path


def thumbs(path: Path) -> dict:
    conn = scanner.get_db(path)
    try:
        return {r["filename"]: r["thumbnail"] for r in conn.execute("SELECT filename, thumbnail FROM files")}
    finally:
        conn.close()


def test_init_db_resets_failed_and_they_become_pending(db_path):
    scanner.init_db()
    assert thumbs(db_path) == {"a.stl": None, "b.3mf": "b.png", "c.obj": None}

    server.app.config["TESTING"] = True
    pending = server.app.test_client().get("/api/files/pending-thumbnails").get_json()
    assert {f["filename"] for f in pending["files"]} == {"a.stl", "c.obj"}


def test_reset_runs_only_once(db_path):
    scanner.init_db()
    conn = scanner.get_db(db_path)
    conn.execute("UPDATE files SET thumbnail = '__failed__' WHERE filename = 'a.stl'")
    conn.commit()
    conn.close()

    scanner.init_db()  # second start: a real parse failure stays failed
    assert thumbs(db_path)["a.stl"] == "__failed__"


def test_fresh_db_is_marked_current(tmp_path, monkeypatch):
    monkeypatch.setattr(scanner, "DB_PATH", tmp_path / "new.db")
    scanner.init_db()
    conn = scanner.get_db()
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == scanner.DB_VERSION
    finally:
        conn.close()
