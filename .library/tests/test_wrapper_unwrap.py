"""Sorter unwrap of old-category wrapper folders that no configured category names."""

from pathlib import Path

import pytest

import sorter

CATS = [
    {"name": "1 - Machines", "keywords": ["prusa"]},
    {"name": "11 - MultiBoard", "keywords": ["multiboard"]},
    {"name": "Uncategorized", "keywords": []},
]


def _stl(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"solid t\nendsolid\n")


def _wrapper(source: Path, name: str, projects: list[str]) -> Path:
    for p in projects:
        _stl(source / name / p / "part.stl")
    return source / name


def _plan(source: Path, library: Path) -> dict[str, str]:
    items = sorter.collect_candidates(source, set(), CATS, library)
    return {i.raw_name: i.category for i in items}


def test_unconfigured_old_category_unwraps_into_new_category(tmp_source, tmp_library):
    """'9 Tabletop' (no category 9) -> children filed in '9 - Tabletop'."""
    _wrapper(tmp_source, "9 Tabletop", ["Goblin", "Dragon"])
    assert _plan(tmp_source, tmp_library) == {
        "Goblin": "9 - Tabletop", "Dragon": "9 - Tabletop",
    }


def test_configured_wrapper_still_unwraps(tmp_source, tmp_library):
    """Already covered by 8d4ee74: '1 Machines' -> '1 - Machines'."""
    _wrapper(tmp_source, "1 Machines", ["Gantry", "Bed"])
    assert set(_plan(tmp_source, tmp_library).values()) == {"1 - Machines"}


def test_number_taken_by_other_category_is_a_project(tmp_source, tmp_library):
    """'1 Gadgets' clashes with '1 - Machines': not a wrapper, filed as one project."""
    _wrapper(tmp_source, "1 Gadgets", ["A", "B"])
    plan = _plan(tmp_source, tmp_library)
    assert list(plan) == ["1 Gadgets"]


@pytest.mark.parametrize("name, subdirs", [
    ("3 Way Valve", ["A", "B"]),     # no: has loose files below
    ("2 - Scenery", ["A", "B"]),     # dashed sub-section
    ("9 Tabletop", ["Only"]),        # one child: not enough to be a category
])
def test_not_a_wrapper(tmp_source, tmp_library, name, subdirs):
    root = _wrapper(tmp_source, name, subdirs)
    if name.startswith("3 Way"):
        _stl(root / "loose.stl")
    assert list(_plan(tmp_source, tmp_library)) == [name]

