"""ML suggestions: decide() rules, training on a tiny library, sorter hold-back."""

from pathlib import Path

import pytest

import ml_categorize as ml
import sorter

CATS = [
    {"name": "1 - Machines", "keywords": ["prusa"]},
    {"name": "9 - Tabletop", "keywords": ["goblin"]},
    {"name": "12 - MMU", "keywords": ["mmu"]},
    {"name": "Uncategorized", "keywords": []},
]
needs_sklearn = pytest.mark.skipif(not ml.available(), reason="scikit-learn missing")


def _stl(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"solid t\nendsolid\n")


def _library(root: Path) -> Path:
    machines = ["extruder gear", "hotend fan duct", "belt tensioner", "gantry bracket",
                "extruder idler", "hotend mount", "bed leveling knob"]
    tabletop = ["goblin warrior miniature", "dragon miniature", "orc archer miniature",
                "wizard miniature", "dungeon wall tile", "dungeon floor tile",
                "elf ranger miniature"]
    for cat, names in (("1 - Machines", machines), ("9 - Tabletop", tabletop)):
        for n in names:
            _stl(root / cat / n / f"{n} body.stl")
    return root


@pytest.fixture()
def model(tmp_path: Path):
    lib = _library(tmp_path / "Lib")
    path = tmp_path / "m.pkl"
    out = ml.train(lib, CATS, model_path=path)
    assert out["trained"]
    return path


# ── decide(): pure logic, no scikit-learn needed ─────────────────────────────


def _s(cat, conf, second=("1 - Machines", 0.2), thin=False):
    return {"category": cat, "confidence": conf, "top2": [(cat, conf), second], "thin": thin}


def test_decide_without_model_is_rules_only():
    out = ml.decide("1 - Machines", None)
    assert out["category"] == "1 - Machines" and not out["needs_review"]


def test_decide_agreement_keeps_category():
    out = ml.decide("9 - Tabletop", _s("9 - Tabletop", 0.4))
    assert out["category"] == "9 - Tabletop" and not out["needs_review"]


def test_decide_confident_model_beats_no_rule():
    out = ml.decide("Uncategorized", _s("9 - Tabletop", 0.9))
    assert out["category"] == "9 - Tabletop" and not out["needs_review"]
    assert out["runner_up"] == "1 - Machines"


def test_decide_low_confidence_goes_to_review():
    out = ml.decide("Uncategorized", _s("9 - Tabletop", 0.45))
    assert out["needs_review"] and out["category"] == "9 - Tabletop"


def test_decide_disagreement_low_confidence_keeps_rule_and_reviews():
    out = ml.decide("1 - Machines", _s("9 - Tabletop", 0.5))
    assert out["needs_review"] and out["category"] == "1 - Machines"
    assert out["runner_up"] == "9 - Tabletop" and out["runner_up_confidence"] == 0.5


def test_decide_rule_category_unknown_to_model_wins():
    out = ml.decide("12 - MMU", _s("9 - Tabletop", 0.5),
                    model_classes=["1 - Machines", "9 - Tabletop"])
    assert out["category"] == "12 - MMU" and not out["needs_review"]


def test_decide_thin_text_forces_review_even_when_confident():
    out = ml.decide("Uncategorized", _s("9 - Tabletop", 0.99, thin=True))
    assert out["needs_review"] and "too little" in out["reason"]


def test_thin_text_guard():
    assert ml.too_little_text(["vf"], False)            # one word, no title
    assert ml.too_little_text([], False)
    assert not ml.too_little_text([], True)          # a 3MF title is enough
    assert not ml.too_little_text(["goblin", "warrior"], False)


# ── training and suggesting ──────────────────────────────────────────────────


@needs_sklearn
def test_train_and_suggest(tmp_path, model):
    p = tmp_path / "Downloads" / "goblin king miniature"
    _stl(p / "goblin king miniature.stl")
    out = ml.suggest(p, model_path=model)
    assert out["category"] == "9 - Tabletop"
    assert len(out["top2"]) == 2 and out["confidence"] > 0.5


@needs_sklearn
def test_junk_name_is_thin(tmp_path, model):
    p = tmp_path / "Downloads" / "Vf0"
    _stl(p / "a.stl")
    assert ml.suggest(p, model_path=model)["thin"]


@needs_sklearn
def test_train_needs_two_categories(tmp_path):
    lib = tmp_path / "L"
    for n in ("alpha gear", "beta gear", "gamma gear", "delta gear"):
        _stl(lib / "1 - Machines" / n / "x.stl")
    out = ml.train(lib, CATS, model_path=tmp_path / "m.pkl")
    assert not out["trained"] and not (tmp_path / "m.pkl").exists()


def test_suggest_without_model_returns_none(tmp_path):
    assert ml.suggest(tmp_path, model_path=tmp_path / "missing.pkl") is None


# ── sorter integration ───────────────────────────────────────────────────────


@needs_sklearn
def test_sorter_holds_review_items_and_never_moves_them(tmp_path, monkeypatch, model):
    monkeypatch.setattr(ml, "MODEL_PATH", model)
    src, lib = tmp_path / "Downloads", _library(tmp_path / "Lib")
    _stl(src / "goblin king miniature" / "goblin king miniature.stl")
    _stl(src / "Vf0" / "a.stl")
    result = sorter.run_sync(src, lib, CATS, dry_run=False, use_ml=True)
    assert [i.raw_name for i in result.moved] == ["goblin king miniature"]
    assert (lib / "9 - Tabletop" / "goblin king miniature").is_dir()
    held = [i for i in result.skipped if i.needs_review]
    assert [i.raw_name for i in held] == ["Vf0"]
    assert (src / "Vf0").is_dir()                      # untouched
    assert sorter.result_to_dict(result)["needs_review"][0]["raw_name"] == "Vf0"


def test_ml_off_behaves_as_today(tmp_path):
    src, lib = tmp_path / "Downloads", tmp_path / "Lib"
    _stl(src / "Vf0" / "a.stl")
    result = sorter.run_sync(src, lib, CATS, dry_run=True, use_ml=False)
    assert [i.raw_name for i in result.moved] == ["Vf0"]
    assert result.moved[0].confidence is None and not result.moved[0].needs_review


def test_assign_item_moves_only_a_direct_child(tmp_path):
    src, lib = tmp_path / "Downloads", tmp_path / "Lib"
    _stl(src / "Vf0" / "a.stl")
    item = sorter.assign_item(src, "Vf0", "9 - Tabletop", lib, CATS)
    assert item.dest_path == lib / "9 - Tabletop" / "Vf0" and item.dest_path.is_dir()
    for bad in ("../x", ".hidden", "sub/Vf0"):
        with pytest.raises(ValueError):
            sorter.assign_item(src, bad, "9 - Tabletop", lib, CATS)
    _stl(src / "B" / "a.stl")
    with pytest.raises(ValueError):
        sorter.assign_item(src, "B", "Nope", lib, CATS)
