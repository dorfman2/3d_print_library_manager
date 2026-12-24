"""
Offline checks on the three.js <script> tags in the static pages.

three.js removed examples/js/ (the non-module loaders) in r148, so a page that
loads loaders from a newer version gets 404s and no STL thumbnails render.
"""

import re
from pathlib import Path

import pytest

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
PAGES = ["index.html", "generate.html"]
THREE_URL = re.compile(r'src="(https://cdn\.jsdelivr\.net/npm/three@([^/"]+)/([^"]+))"')

# The global-script loaders live in examples/js only up to this release.
PINNED_VERSION = "0.147.0"
LOADERS = [
    "examples/js/loaders/STLLoader.js",
    "examples/js/loaders/OBJLoader.js",
    "examples/js/loaders/3MFLoader.js",
]
FFLATE = "examples/js/libs/fflate.min.js"


def three_scripts(page: str) -> list[tuple[str, str]]:
    """Return (version, path) for every three@ script tag in order."""
    html = (STATIC_DIR / page).read_text(encoding="utf-8")
    return [(m.group(2), m.group(3)) for m in THREE_URL.finditer(html)]


@pytest.mark.parametrize("page", PAGES)
def test_all_three_urls_use_one_pinned_version(page: str) -> None:
    scripts = three_scripts(page)
    assert scripts, f"{page} has no three@ scripts"
    assert {v for v, _ in scripts} == {PINNED_VERSION}


@pytest.mark.parametrize("page", PAGES)
def test_core_and_all_loaders_present(page: str) -> None:
    paths = [p for _, p in three_scripts(page)]
    assert paths[0] == "build/three.min.js"
    for loader in LOADERS:
        assert loader in paths, f"{page} is missing {loader}"


@pytest.mark.parametrize("page", PAGES)
def test_fflate_loads_before_3mf_loader(page: str) -> None:
    # 3MFLoader in examples/js calls the global fflate.unzipSync.
    paths = [p for _, p in three_scripts(page)]
    assert FFLATE in paths
    assert paths.index(FFLATE) < paths.index("examples/js/loaders/3MFLoader.js")
