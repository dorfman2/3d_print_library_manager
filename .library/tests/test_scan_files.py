"""
Tests for scanner.scan_files: every supported format is indexed, not only 3MF.

Regression: an indentation error placed the INSERT/UPDATE inside the
``if ext == "3mf"`` branch, so STL, OBJ, STEP, F3D and PDF files were
hashed but never written to the database. Uses a real library tree and a real
SQLite DB on tmp_path (monkeypatch redirects path constants only).
"""

from pathlib import Path

import pytest

import scanner


@pytest.fixture()
def scan_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Build a tiny library and redirect scanner paths to it."""
    lib = tmp_path / "Library"
    project = lib / "6 - Electronics" / "Widget"
    project.mkdir(parents=True)
    for name in ("part.stl", "part.obj", "part.step", "part.f3d", "doc.pdf"):
        (project / name).write_bytes(f"content of {name}".encode())

    thumbs = tmp_path / "thumbnails"
    thumbs.mkdir()
    monkeypatch.setattr(scanner, "BASE_DIR", lib)
    monkeypatch.setattr(scanner, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(scanner, "THUMBNAILS_DIR", thumbs)
    scanner.init_db()
    return lib


def test_non_3mf_files_are_indexed(scan_env: Path) -> None:
    """STL, OBJ, STEP, F3D and PDF files all land in the files table."""
    conn = scanner.get_db()
    try:
        folder_ids = scanner.scan_folders(conn)
        indexed = scanner.scan_files(conn, folder_ids)
        formats = {
            row["format"]
            for row in conn.execute("SELECT format FROM files").fetchall()
        }
    finally:
        conn.close()

    assert indexed == 5
    assert formats == {"stl", "obj", "step", "f3d", "pdf"}


def test_rescan_unchanged_files_is_idempotent(scan_env: Path) -> None:
    """A second scan inserts nothing new and keeps one row per file."""
    conn = scanner.get_db()
    try:
        folder_ids = scanner.scan_folders(conn)
        scanner.scan_files(conn, folder_ids)
        second = scanner.scan_files(conn, folder_ids)
        count = conn.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"]
    finally:
        conn.close()

    assert second == 0
    assert count == 5


def test_folder_with_files_and_subfolders_indexes_both(
    scan_env: Path,
) -> None:
    """A project with its own files and sub-folders exposes every file."""
    project = scan_env / "6 - Electronics" / "Minis"
    (project / "Set A").mkdir(parents=True)
    (project / "cover.stl").write_bytes(b"cover")
    (project / "Set A" / "orc.stl").write_bytes(b"orc")

    conn = scanner.get_db()
    try:
        folder_ids = scanner.scan_folders(conn)
        scanner.scan_files(conn, folder_ids)
        paths = {r["path"] for r in conn.execute("SELECT path FROM files")}
        minis = conn.execute(
            "SELECT is_leaf FROM folders WHERE path = ?", (str(project),)
        ).fetchone()
        loose = conn.execute(
            "SELECT parent_id FROM folders WHERE path = ?",
            (str(project / "(Loose Files)"),),
        ).fetchone()
    finally:
        conn.close()

    assert str(project / "cover.stl") in paths
    assert str(project / "Set A" / "orc.stl") in paths
    assert minis["is_leaf"] == 0
    assert loose is not None


def test_moved_folder_is_marked_missing(scan_env: Path) -> None:
    """After a folder moves, its old row is hidden as missing."""
    conn = scanner.get_db()
    try:
        scanner.scan_folders(conn)
        old = scan_env / "6 - Electronics" / "Widget"
        new = scan_env / "6 - Electronics" / "Gadget"
        old.rename(new)
        scanner.scan_folders(conn)
        rows = {
            r["path"]: r["status"]
            for r in conn.execute("SELECT path, status FROM folders")
        }
    finally:
        conn.close()

    assert rows[str(old)] == "missing"
    assert rows[str(new)] == "ok"
