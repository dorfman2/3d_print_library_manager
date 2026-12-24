"""
Folder card covers from /api/folders and PATCH /api/folders/<id>/cover.

Real SQLite DB on tmp_path; monkeypatch only redirects scanner.DB_PATH.
"""

from pathlib import Path

import pytest

import scanner
import server


def add_folder(conn, path, parent_id=None, is_leaf=1, status="ok"):
    cur = conn.execute(
        """INSERT INTO folders (path, name, raw_name, category, parent_id,
               is_leaf, status, created_at, updated_at)
           VALUES (?, ?, ?, 'Cat', ?, ?, ?, 'now', 'now')""",
        (path, Path(path).name, Path(path).name, parent_id, is_leaf, status),
    )
    return cur.lastrowid


def add_file(conn, folder_id, name, fmt="stl", thumbnail=None, status="ok"):
    cur = conn.execute(
        """INSERT INTO files (folder_id, path, filename, format, size_bytes,
               modified_at, content_hash, thumbnail, status)
           VALUES (?, ?, ?, ?, 10, 'now', ?, ?, ?)""",
        (folder_id, f"/lib/{folder_id}/{name}", name, fmt, name, thumbnail, status),
    )
    return cur.lastrowid


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(scanner, "DB_PATH", tmp_path / "library.db")
    scanner.init_db()
    conn = scanner.get_db()
    yield conn
    conn.close()


@pytest.fixture()
def client(db):
    server.app.config["TESTING"] = True
    return server.app.test_client()


def covers(client) -> dict:
    return {f["name"]: f["cover_thumbnail"] for f in client.get("/api/folders").get_json()}


def test_cover_without_png_falls_back_to_default(db, client):
    leaf = add_folder(db, "/lib/Leaf")
    stl = add_file(db, leaf, "a.stl", thumbnail=None)
    add_file(db, leaf, "b.3mf", fmt="3mf", thumbnail="b.png")
    db.execute("UPDATE folders SET cover_file_id = ? WHERE id = ?", (stl, leaf))
    db.commit()
    assert covers(client)["Leaf"] == "b.png"


@pytest.mark.parametrize("thumb,status", [("__failed__", "ok"), ("a.png", "missing")])
def test_failed_or_missing_cover_falls_back(db, client, thumb, status):
    leaf = add_folder(db, "/lib/Leaf")
    bad = add_file(db, leaf, "a.stl", thumbnail=thumb, status=status)
    add_file(db, leaf, "b.3mf", fmt="3mf", thumbnail="b.png")
    db.execute("UPDATE folders SET cover_file_id = ? WHERE id = ?", (bad, leaf))
    db.commit()
    assert covers(client)["Leaf"] == "b.png"


def test_cover_with_png_wins(db, client):
    leaf = add_folder(db, "/lib/Leaf")
    add_file(db, leaf, "a.3mf", fmt="3mf", thumbnail="a.png")
    b = add_file(db, leaf, "b.stl", thumbnail="b.png")
    db.commit()
    resp = client.patch(f"/api/folders/{leaf}/cover", json={"file_id": b})
    assert resp.status_code == 200
    assert resp.get_json()["cover_thumbnail"] == "b.png"
    assert covers(client)["Leaf"] == "b.png"


@pytest.mark.parametrize("thumb", [None, "__failed__"])
def test_patch_rejects_file_without_png(db, client, thumb):
    leaf = add_folder(db, "/lib/Leaf")
    f = add_file(db, leaf, "a.stl", thumbnail=thumb)
    db.commit()
    resp = client.patch(f"/api/folders/{leaf}/cover", json={"file_id": f})
    assert resp.status_code == 400
    row = db.execute("SELECT cover_file_id FROM folders WHERE id = ?", (leaf,)).fetchone()
    assert row["cover_file_id"] is None


def test_patch_rejects_file_from_other_folder(db, client):
    a = add_folder(db, "/lib/A")
    b = add_folder(db, "/lib/B")
    f = add_file(db, b, "x.3mf", fmt="3mf", thumbnail="x.png")
    db.commit()
    assert client.patch(f"/api/folders/{a}/cover", json={"file_id": f}).status_code == 400
    assert client.patch(f"/api/folders/{a}/cover", json={"file_id": "1"}).status_code == 400


def test_container_gets_cover_from_descendant(db, client):
    top = add_folder(db, "/lib/Top", is_leaf=0)
    mid = add_folder(db, "/lib/Top/Mid", parent_id=top, is_leaf=0)
    leaf = add_folder(db, "/lib/Top/Mid/Leaf", parent_id=mid)
    add_file(db, leaf, "a.stl", thumbnail=None)
    add_file(db, leaf, "b.3mf", fmt="3mf", thumbnail="b.png")
    empty = add_folder(db, "/lib/Empty", is_leaf=0)
    add_folder(db, "/lib/Empty/Gone", parent_id=empty, status="missing")
    db.commit()
    got = covers(client)
    assert got["Top"] == "b.png"
    assert got["Mid"] == "b.png"
    assert got["Empty"] is None


def test_container_prefers_childs_chosen_cover(db, client):
    top = add_folder(db, "/lib/Top", is_leaf=0)
    leaf = add_folder(db, "/lib/Top/Leaf", parent_id=top)
    add_file(db, leaf, "a.3mf", fmt="3mf", thumbnail="a.png")
    b = add_file(db, leaf, "b.3mf", fmt="3mf", thumbnail="b.png")
    db.execute("UPDATE folders SET cover_file_id = ? WHERE id = ?", (b, leaf))
    db.commit()
    assert covers(client)["Top"] == "b.png"


def test_self_parent_folder_does_not_hang_or_break(db, client):
    top = add_folder(db, "/lib/Loop", is_leaf=0)
    db.execute("UPDATE folders SET parent_id = id WHERE id = ?", (top,))
    leaf = add_folder(db, "/lib/Loop/Leaf", parent_id=top)
    add_file(db, leaf, "a.stl", thumbnail="a.png")
    db.commit()
    assert covers(client)["Loop"] == "a.png"
    assert server.folder_cover_thumbnail(db, {"id": top, "cover_file_id": None}) == "a.png"


def test_migrate_db_clears_self_parent(db):
    top = add_folder(db, "/lib/Loop", is_leaf=0)
    db.execute("UPDATE folders SET parent_id = id WHERE id = ?", (top,))
    scanner.migrate_db(db)
    row = db.execute("SELECT parent_id FROM folders WHERE id = ?", (top,)).fetchone()
    assert row["parent_id"] is None


def test_folders_endpoint_is_fast_with_5000_folders(db, client):
    import time
    for c in range(50):
        cat = add_folder(db, f"/lib/c{c}", is_leaf=0)
        for i in range(99):
            leaf = add_folder(db, f"/lib/c{c}/m{i}", parent_id=cat)
            add_file(db, leaf, f"f{c}_{i}.stl", thumbnail=f"t{c}_{i}.png" if i % 2 else None)
    db.commit()
    start = time.perf_counter()
    resp = client.get("/api/folders")
    elapsed = time.perf_counter() - start
    assert resp.status_code == 200 and len(resp.get_json()) == 5000
    assert elapsed < 2, elapsed
