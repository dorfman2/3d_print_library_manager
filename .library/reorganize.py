"""
One-time library cleanup: undo category folders nested inside categories.

Older libraries were synced in whole, so each old category folder was filed as
one "project" inside the new one (``11 - MultiBoard/11 MultiBoard/...``) or
dumped into ``Uncategorized`` (``Uncategorized/1 Machines/...``). This script
plans and, with ``--apply``, performs these moves:

1. unwrap   - a folder named like a configured category is unpacked: each child
              moves into that category (``11 - MultiBoard/11 MultiBoard/X`` ->
              ``11 - MultiBoard/X``).
2. promote  - an old category folder with no configured match
              (``3 - Office/9 Tabletop``) becomes a new top-level category
              (``9 - Tabletop``) when its number is free.
3. refile   - a project sitting in ``Uncategorized`` whose name matches a
              category's keywords moves into that category.
4. collapse - a folder whose only entry is a folder of the same name
              (``Klicky Probe/Klicky Probe``) has that inner layer removed.

Nothing is deleted except folders left empty by a move (and the Windows junk
files ``desktop.ini`` / ``Thumbs.db`` / ``.DS_Store`` inside them). A name
collision is resolved by merging folders and suffixing clashing files ``_2``.
Folders starting with ``_`` (such as ``_Recovered 2026-10-05``) are left alone.

Default is a dry run that prints the plan. Usage::

    python reorganize.py                      # dry run, library from config
    python reorganize.py --library D:/Lib     # dry run on another library
    python reorganize.py --plan-out plan.json # also write the plan as JSON
    python reorganize.py --apply              # perform the moves
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import stat
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from categories import (  # noqa: E402
    _normalize_label,
    categorize,
    clean_name,
    load_categories,
    match_category_folder,
    save_categories,
    split_category_folder_name,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("reorganize")

UNCATEGORIZED: str = "Uncategorized"
SKIP_TOP_LEVEL: set[str] = {".library", ".git", ".github", ".kiro", "docs", "__pycache__"}
JUNK_FILES: set[str] = {"desktop.ini", "thumbs.db", ".ds_store"}
TOP_CATEGORY_PATTERN: re.Pattern[str] = re.compile(r"^\d+ - .+")


@dataclass
class Move:
    """One planned move."""

    kind: str          # unwrap | promote | refile | collapse
    source: str
    dest: str
    note: str = ""


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────


def _visible_entries(directory: Path) -> list[Path]:
    """List a folder's entries, ignoring hidden names and Windows junk files."""
    try:
        return sorted(
            e for e in directory.iterdir()
            if not e.name.startswith(".") and e.name.lower() not in JUNK_FILES
        )
    except OSError as exc:
        logger.warning("Cannot list %s: %s", directory, exc)
        return []


def _top_categories(library: Path) -> list[Path]:
    """Return the top-level category folders, Uncategorized included."""
    return [
        e for e in sorted(library.iterdir())
        if e.is_dir() and e.name not in SKIP_TOP_LEVEL
        and (TOP_CATEGORY_PATTERN.match(e.name) or e.name == UNCATEGORIZED)
    ]


def _looks_like_old_category(folder: Path) -> bool:
    """
    True for an unmatched folder that reads as an old category.

    It needs a 0-99 number prefix, no files of its own and at least two
    sub-folders, so a numbered project such as "3 Way Valve" is not promoted.
    """
    if split_category_folder_name(folder.name) is None:
        return False
    # Old top-level categories were named "9 Tabletop"; the dashed form
    # ("99 - OLD Deprecated", "2 - Scenery") is a sub-section inside a
    # category and must stay where it is.
    if re.match(r"^\s*\d{1,2}\s+-\s+", folder.name):
        return False
    entries = _visible_entries(folder)
    if any(e.is_file() for e in entries):
        return False
    return sum(1 for e in entries if e.is_dir()) >= 2


def move_into(source: Path, dest: Path) -> None:
    """
    Move ``source`` to ``dest``, merging folders when ``dest`` exists.

    A clashing file is kept under a ``_2`` / ``_3`` suffix, never overwritten.
    """
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(dest))
        return
    if source.is_dir() and dest.is_dir():
        for child in sorted(source.iterdir()):
            move_into(child, dest / child.name)
        remove_if_empty(source)
        return
    counter = 2
    while True:
        candidate = dest.with_name(f"{dest.stem}_{counter}{dest.suffix}")
        if not candidate.exists():
            shutil.move(str(source), str(candidate))
            logger.info("Collision: kept %s as %s", source, candidate.name)
            return
        counter += 1


def remove_if_empty(folder: Path) -> bool:
    """Delete a folder that holds nothing but junk files. Returns True if removed."""
    if not folder.is_dir():
        return False
    entries = list(folder.iterdir())
    if any(e.name.lower() not in JUNK_FILES for e in entries):
        return False
    # Windows marks folders that hold a desktop.ini read-only; rmdir on such
    # a folder fails with WinError 5 until the attribute is cleared.
    _clear_readonly(folder)
    for junk in entries:
        _clear_readonly(junk)
        junk.unlink()
    folder.rmdir()
    return True


def _clear_readonly(path: Path) -> None:
    """Make a file or folder writable so it can be deleted on Windows."""
    try:
        path.chmod(path.stat().st_mode | stat.S_IWRITE)
    except OSError as exc:
        logger.warning("Cannot clear read-only on %s: %s", path, exc)


# ─────────────────────────────────────────────────────────────────────────────
# Planning
# ─────────────────────────────────────────────────────────────────────────────


def plan_category_moves(
    library: Path, categories: list[dict[str, Any]]
) -> tuple[list[Move], list[str], list[str]]:
    """
    Plan the unwrap, promote and refile moves (the top-level passes).

    Returns
    -------
    tuple[list[Move], list[str], list[str]]
        (moves, new category names to create, notes on items left alone)
    """
    moves: list[Move] = []
    new_categories: list[str] = []
    left_alone: list[str] = []
    claimed: set[str] = set()

    taken_numbers: dict[int, str] = {}
    for top in _top_categories(library):
        split = split_category_folder_name(top.name)
        if split:
            taken_numbers[split[0]] = top.name

    def add_move(kind: str, source: Path, category: str) -> None:
        """Record a move; flag it when the destination is already taken."""
        dest = library / category / source.name
        key = str(dest).casefold()
        merge = dest.exists() or key in claimed
        claimed.add(key)
        moves.append(Move(kind, str(source), str(dest), "merge" if merge else ""))

    for top in _top_categories(library):
        for child in _visible_entries(top):
            if not child.is_dir():
                continue
            if child.name.startswith("_"):
                left_alone.append(f"{child} (starts with _, left alone)")
                continue

            # The wrapper can be named after its own parent or after Uncategorized
            if child.name == UNCATEGORIZED:
                target: Optional[str] = UNCATEGORIZED
            else:
                target = match_category_folder(child.name, categories)

            if target is None and _looks_like_old_category(child):
                number, label = split_category_folder_name(child.name)  # type: ignore[misc]
                existing = taken_numbers.get(number)
                if existing and _normalize_label(existing) != _normalize_label(
                    f"{number} - {label}"
                ):
                    left_alone.append(
                        f"{child} (looks like a category, but number {number} "
                        f"is already {existing!r})"
                    )
                    continue
                target = f"{number} - {label}"
                if target not in new_categories and not (library / target).exists():
                    new_categories.append(target)
                taken_numbers[number] = target
                if child.parent == library / target:
                    continue
                for grandchild in _visible_entries(child):
                    add_move("promote", grandchild, target)
                continue

            if target is not None:
                contents = _visible_entries(child)
                if not contents:
                    # A wrapper emptied by an earlier run that could not delete it
                    moves.append(Move("drop-empty", str(child), "", "empty wrapper"))
                for grandchild in contents:
                    add_move("unwrap", grandchild, target)
                continue

            if top.name == UNCATEGORIZED:
                guess = categorize(clean_name(child.name), categories)
                if guess != UNCATEGORIZED:
                    add_move("refile", child, guess)

    return moves, new_categories, left_alone


def plan_collapses(library: Path) -> list[Move]:
    """
    Plan removal of redundant same-name layers inside projects.

    A folder whose only visible entry is a sub-folder with the same normalized
    name gets that sub-folder's contents hoisted up one level.
    """
    moves: list[Move] = []
    for top in _top_categories(library):
        stack = [e for e in _visible_entries(top) if e.is_dir()]
        while stack:
            folder = stack.pop()
            if folder.name.startswith("_"):
                continue  # e.g. _Recovered: left exactly as it is
            entries = _visible_entries(folder)
            if (
                len(entries) == 1
                and entries[0].is_dir()
                and _normalize_label(entries[0].name) == _normalize_label(folder.name)
            ):
                inner = entries[0]
                moves.append(Move("collapse", str(inner), str(folder)))
                stack.extend(e for e in _visible_entries(inner) if e.is_dir())
            else:
                stack.extend(e for e in entries if e.is_dir())
    return moves


# ─────────────────────────────────────────────────────────────────────────────
# Execution
# ─────────────────────────────────────────────────────────────────────────────


def apply_category_moves(moves: list[Move]) -> list[str]:
    """Run unwrap/promote/refile moves, then drop the emptied wrappers."""
    errors: list[str] = []
    emptied: set[Path] = set()
    for move in moves:
        source = Path(move.source)
        if move.kind == "drop-empty":
            emptied.add(source)
            continue
        if not source.exists():
            errors.append(f"missing at apply time: {source}")
            continue
        try:
            move_into(source, Path(move.dest))
            if move.kind in ("unwrap", "promote"):
                emptied.add(source.parent)
        except OSError as exc:
            errors.append(f"{source} -> {move.dest}: {exc}")
    for wrapper in sorted(emptied, key=lambda p: len(p.parts), reverse=True):
        try:
            if not remove_if_empty(wrapper):
                errors.append(f"wrapper not empty after unpack, kept: {wrapper}")
        except OSError as exc:
            errors.append(f"could not remove {wrapper}: {exc}")
    return errors


def apply_collapse(move: Move) -> None:
    """Hoist the contents of a same-name inner folder up one level."""
    inner, outer = Path(move.source), Path(move.dest)
    # Rename first so an inner child sharing the inner folder's name can't clash
    staging = outer / f".collapse-{inner.name}"
    inner.rename(staging)
    for child in sorted(staging.iterdir()):
        move_into(child, outer / child.name)
    remove_if_empty(staging)


def run(library: Path, apply: bool, plan_out: Optional[Path]) -> int:
    """Plan (and optionally apply) the cleanup. Returns a process exit code."""
    categories = load_categories()
    if not library.is_dir():
        logger.error("Library folder not found: %s", library)
        return 2

    moves, new_categories, left_alone = plan_category_moves(library, categories)
    collapses = plan_collapses(library)

    if plan_out:
        plan_out.write_text(json.dumps({
            "library": str(library),
            "new_categories": new_categories,
            "moves": [asdict(m) for m in moves],
            "collapses": [asdict(m) for m in collapses],
            "left_alone": left_alone,
        }, indent=2), encoding="utf-8")

    print_summary(library, moves, collapses, new_categories, left_alone)

    if not apply:
        print("\nDRY RUN: nothing was changed. Re-run with --apply to perform it.")
        return 0

    for name in new_categories:
        (library / name).mkdir(exist_ok=True)
    known = {c.get("name") for c in categories}
    added = [n for n in new_categories if n not in known]
    if added:
        categories.extend({"name": n, "keywords": []} for n in added)
        save_categories(categories)
        logger.info("Added categories: %s", ", ".join(added))

    errors = apply_category_moves(moves)
    # Collapse after the top-level moves, on the tree as it now stands
    for move in plan_collapses(library):
        try:
            apply_collapse(move)
        except OSError as exc:
            errors.append(f"collapse {move.source}: {exc}")

    for err in errors:
        logger.error(err)
    print(f"\nAPPLIED. {len(errors)} problem(s). Run Rescan in the app next.")
    return 1 if errors else 0


def print_summary(
    library: Path,
    moves: list[Move],
    collapses: list[Move],
    new_categories: list[str],
    left_alone: list[str],
) -> None:
    """Print a readable dry-run report grouped by wrapper folder."""
    def rel(p: str) -> str:
        try:
            return str(Path(p).relative_to(library))
        except ValueError:
            return p

    by_kind: dict[str, int] = {}
    for m in moves + collapses:
        by_kind[m.kind] = by_kind.get(m.kind, 0) + 1
    merges = sum(1 for m in moves if m.note == "merge")

    print(f"Library: {library}")
    print("Totals: " + ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items()))
          + f", merges-into-existing={merges}")
    if new_categories:
        print("New categories: " + ", ".join(new_categories))

    print("\n== Wrappers unpacked (unwrap/promote) ==")
    groups: dict[tuple[str, str], int] = {}
    for m in moves:
        if m.kind in ("unwrap", "promote"):
            key = (rel(str(Path(m.source).parent)), rel(str(Path(m.dest).parent)))
            groups[key] = groups.get(key, 0) + 1
    for (src, dst), count in sorted(groups.items()):
        print(f"  {src}  ->  {dst}   ({count} items)")

    print("\n== Refiled out of Uncategorized ==")
    for m in moves:
        if m.kind == "refile":
            print(f"  {rel(m.source)}  ->  {rel(str(Path(m.dest).parent))}")

    print(f"\n== Same-name layers collapsed ({len(collapses)}) ==")
    for m in collapses:
        print(f"  {rel(m.source)}")

    if left_alone:
        print("\n== Left alone ==")
        for note in left_alone:
            print(f"  {rel(note)}")


def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--library", type=Path, help="Library root (default: from config.json)")
    parser.add_argument("--apply", action="store_true", help="Perform the moves")
    parser.add_argument("--plan-out", type=Path, help="Write the plan as JSON here")
    args = parser.parse_args()

    library = args.library
    if library is None:
        from config import resolve_library_folder
        library = resolve_library_folder()
    return run(library.resolve(), args.apply, args.plan_out)


if __name__ == "__main__":
    sys.exit(main())
