"""
Tests for nested-category cleanup: category-folder detection, the sorter's
unwrap of category folders from Downloads, scanning of Uncategorized, and the
one-time reorganize script. All on real files in tmp_path.
"""

from pathlib import Path

import pytest

import categories
import reorganize
import scanner
import sorter

STL = b"solid t\nendsolid\n"

CATS = [
    {"name": "1 - Machines", "keywords": ["prusa"]},
    {"name": "11 - MultiBoard", "keywords": ["multiboard"]},
    {"name": "3 - Office", "keywords": ["desk"]},
    {"name": "12 - MMU", "keywords": ["mmu"]},
    {"name": "Uncategorized", "keywords": []},
]


def _stl(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(STL)


# ── category-folder detection ────────────────────────────────────────────────


@pytest.mark.parametrize("name, expected", [
    ("11 MultiBoard", "11 - MultiBoard"),
    ("11 - MultiBoard", "11 - MultiBoard"),
    ("1 Machines", "1 - Machines"),
    ("3_Office", "3 - Office"),
    ("MultiBoard Hooks", None),       # project, no number prefix
    ("2020 Armold Bracket", None),    # 4-digit number is a project
    ("3d Ruler", None),               # "3d" is not "3 d"
    ("9 Tabletop", None),             # looks like a category, none configured
])
def test_match_category_folder(name: str, expected) -> None:
    assert categories.match_category_folder(name, CATS) == expected


# ── sorter: a category folder in Downloads is unpacked, not nested ───────────


def test_sorter_unpacks_category_folder(tmp_source: Path, tmp_library: Path) -> None:
    _stl(tmp_source / "11 MultiBoard" / "Hook" / "hook.stl")
    _stl(tmp_source / "11 MultiBoard" / "Bin" / "bin.stl")

    sorter.run_sync(tmp_source, tmp_library, CATS, dry_run=False)

    assert (tmp_library / "11 - MultiBoard" / "Hook" / "hook.stl").is_file()
    assert (tmp_library / "11 - MultiBoard" / "Bin" / "bin.stl").is_file()
    assert not (tmp_library / "11 - MultiBoard" / "11 MultiBoard").exists()


# ── scanner: Uncategorized is indexed ────────────────────────────────────────


def test_scanner_indexes_uncategorized(
    tmp_library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stl(tmp_library / "Uncategorized" / "Thing" / "thing.stl")
    (tmp_path / "thumbs").mkdir()
    monkeypatch.setattr(scanner, "BASE_DIR", tmp_library)
    monkeypatch.setattr(scanner, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(scanner, "THUMBNAILS_DIR", tmp_path / "thumbs")
    scanner.init_db()

    conn = scanner.get_db()
    try:
        folder_ids = scanner.scan_folders(conn)
        scanner.scan_files(conn, folder_ids)
        row = conn.execute(
            "SELECT f.category FROM files JOIN folders f ON f.id = files.folder_id"
        ).fetchone()
    finally:
        conn.close()
    assert row["category"] == "Uncategorized"


# ── reorganize script ────────────────────────────────────────────────────────


@pytest.fixture()
def messy_library(tmp_library: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A library with every kind of mess the script fixes."""
    lib = tmp_library
    _stl(lib / "11 - MultiBoard" / "11 MultiBoard" / "Hook" / "hook.stl")
    _stl(lib / "11 - MultiBoard" / "Bin" / "bin.stl")
    _stl(lib / "11 - MultiBoard" / "11 MultiBoard" / "Bin" / "lid.stl")   # merge
    _stl(lib / "3 - Office" / "9 Tabletop" / "Tower" / "tower.stl")
    _stl(lib / "3 - Office" / "9 Tabletop" / "Tree" / "tree.stl")
    _stl(lib / "Uncategorized" / "1 Machines" / "Fan Duct" / "duct.stl")
    _stl(lib / "Uncategorized" / "Prusa Spool Holder" / "spool.stl")
    _stl(lib / "Uncategorized" / "Mystery Thing" / "m.stl")
    _stl(lib / "Uncategorized" / "_Recovered" / "x" / "x.stl")
    _stl(lib / "1 - Machines" / "Klicky" / "Klicky" / "probe.stl")
    _stl(lib / "1 - Machines" / "99 - OLD" / "Ender" / "e.stl")
    _stl(lib / "1 - Machines" / "99 - OLD" / "Voron" / "v.stl")
    (lib / "11 - MultiBoard" / "11 MultiBoard" / "desktop.ini").write_text("x")
    (lib / "1 - Machines").mkdir(exist_ok=True)

    cats_file = lib / "categories.json"
    monkeypatch.setattr(categories, "CATEGORIES_PATH", cats_file)
    categories.save_categories([dict(c) for c in CATS])
    return lib


def test_dry_run_changes_nothing(messy_library: Path) -> None:
    before = sorted(str(p) for p in messy_library.rglob("*"))
    assert reorganize.run(messy_library, apply=False, plan_out=None) == 0
    assert sorted(str(p) for p in messy_library.rglob("*")) == before


def test_apply_fixes_every_case(messy_library: Path) -> None:
    lib = messy_library
    assert reorganize.run(lib, apply=True, plan_out=None) == 0

    # unwrap, with a merge into an existing project
    assert (lib / "11 - MultiBoard" / "Hook" / "hook.stl").is_file()
    assert (lib / "11 - MultiBoard" / "Bin" / "bin.stl").is_file()
    assert (lib / "11 - MultiBoard" / "Bin" / "lid.stl").is_file()
    assert not (lib / "11 - MultiBoard" / "11 MultiBoard").exists()
    # promote an unmatched old category to a new top-level category
    assert (lib / "9 - Tabletop" / "Tower" / "tower.stl").is_file()
    assert not (lib / "3 - Office" / "9 Tabletop").exists()
    assert "9 - Tabletop" in {c["name"] for c in categories.load_categories()}
    # unwrap an old category out of Uncategorized
    assert (lib / "1 - Machines" / "Fan Duct" / "duct.stl").is_file()
    # refile by keyword; unmatched and "_" folders stay
    assert (lib / "1 - Machines" / "Prusa Spool Holder" / "spool.stl").is_file()
    assert (lib / "Uncategorized" / "Mystery Thing" / "m.stl").is_file()
    assert (lib / "Uncategorized" / "_Recovered" / "x" / "x.stl").is_file()
    # collapse a same-name layer
    assert (lib / "1 - Machines" / "Klicky" / "probe.stl").is_file()
    assert not (lib / "1 - Machines" / "Klicky" / "Klicky").exists()
    # a dashed sub-section inside a category is not promoted
    assert (lib / "1 - Machines" / "99 - OLD" / "Ender" / "e.stl").is_file()
    assert not (lib / "99 - OLD").exists()


def test_move_into_never_overwrites(tmp_path: Path) -> None:
    src = tmp_path / "a" / "part.stl"
    dst = tmp_path / "b" / "part.stl"
    src.parent.mkdir()
    dst.parent.mkdir()
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    reorganize.move_into(src, dst)
    assert dst.read_bytes() == b"old"
    assert (tmp_path / "b" / "part_2.stl").read_bytes() == b"new"


def test_second_run_drops_leftover_empty_wrapper(messy_library: Path) -> None:
    """A wrapper left empty (Windows read-only rmdir failure) is removed next run."""
    leftover = messy_library / "12 - MMU" / "12 MMU"
    leftover.mkdir(parents=True)
    (leftover / "desktop.ini").write_text("x")
    leftover.chmod(0o555)
    assert reorganize.run(messy_library, apply=True, plan_out=None) == 0
    assert not leftover.exists()
