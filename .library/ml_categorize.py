"""
Optional ML second opinion for project categorization (suggest only).

Learns from the library itself: every project already filed in an
"N - Name" category folder is one labeled example. A project is described by
one text document (its folder name, the names and types of the files inside
it, and 3MF titles/tags), turned into TF-IDF features and fed to a logistic
regression. Study and numbers: see the proposal in the pull request.

Nothing here moves files. ``suggest`` returns a category, a confidence and the
two best guesses; ``decide`` combines that with the keyword rule result and
says whether the item needs a person to look at it.

scikit-learn is optional. Without it ``available()`` is False and the app
behaves as it did before this module existed.
"""

from __future__ import annotations

import logging
import os
import pickle
import re
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from categories import match_category_folder

logger = logging.getLogger(__name__)

try:  # optional dependency
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline, make_union

    _HAVE_SKLEARN = True
except ImportError:  # pragma: no cover - exercised only without scikit-learn
    _HAVE_SKLEARN = False

MODEL_PATH: Path = Path(__file__).resolve().parent / "ml_model.pkl"
UNCATEGORIZED: str = "Uncategorized"
CONFIDENCE_THRESHOLD: float = 0.6
MIN_PROJECTS_PER_CATEGORY: int = 4
MIN_WORDS: int = 2          # fewer real words than this -> needs review
MAX_ENTRIES: int = 200      # file/folder names read per project
MAX_DEPTH: int = 3
MAX_3MF_READS: int = 5

PRINT_EXTENSIONS: set[str] = {
    ".stl", ".3mf", ".obj", ".step", ".stp", ".f3d", ".f3z",
    ".amf", ".gcode", ".bgcode", ".gco",
}
_TOP_CATEGORY = re.compile(r"^\d+ - .+")
_SUBGROUP = re.compile(r"^\d+(\.\d+)? - ")
# Words that carry no category signal and must not count as "real words"
_GENERIC = {"files", "file", "images", "image", "stl", "stls", "model", "models",
            "print", "prints", "part", "parts", "the", "and", "v1", "v2",
            "copy", "new", "final", "plate", "mf"}
_META_RX = re.compile(r'<metadata name="([^"]+)"[^>]*>(.*?)</metadata>', re.S)
_META_KEYS = ("Title", "Tags", "Category")

_lock = threading.Lock()
_cache: dict[str, Any] = {"mtime": None, "model": None}


# ─────────────────────────────────────────────────────────────────────────────
# Text features
# ─────────────────────────────────────────────────────────────────────────────


def _norm(text: str) -> str:
    """Split camelCase, drop punctuation, lowercase."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return re.sub(r"[_+\-.()\[\],]+", " ", text).lower()


def _read_3mf_meta(path: Path) -> list[str]:
    """Title, tags and category from a 3MF's model header (best effort)."""
    out: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.lower().endswith("3dmodel.model") and name.count("/") == 1:
                    with zf.open(name) as fh:
                        head = fh.read(65536).decode("utf-8", "ignore")
                    for key, val in _META_RX.findall(head):
                        if key.split(":")[-1] in _META_KEYS and val.strip():
                            out.append(re.sub(r"<[^>]+>|&\w+;", " ", val)[:500])
                    break
    except (zipfile.BadZipFile, OSError, KeyError):
        pass
    return out


def project_tokens(project: Path) -> tuple[str, list[str], bool]:
    """
    Describe one project folder (or a single loose file) as text.

    Returns
    -------
    tuple[str, list[str], bool]
        (document, real words, has_3mf_title). The document repeats the
        project name three times, then lists inner names, file types, size
        buckets and 3MF metadata. Real words exclude type/size markers.
    """
    words: list[str] = []
    toks: list[str] = []
    has_title = False

    if project.is_file():
        name = project.stem
        entries: list[Path] = [project]
    else:
        name = project.name
        entries = []
        base_depth = len(project.parts)
        for root, dirs, files in os.walk(project):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            if len(Path(root).parts) - base_depth >= MAX_DEPTH:
                dirs[:] = []
            if Path(root) != project:
                toks.append(Path(root).name)
            for f in sorted(files):
                entries.append(Path(root) / f)
            if len(entries) >= MAX_ENTRIES:
                break

    reads = 0
    for entry in entries[:MAX_ENTRIES]:
        ext = entry.suffix.lower()
        if ext not in PRINT_EXTENSIONS:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            size = 1
        toks += [entry.stem, "ext" + ext[1:], "sz%d" % len(str(max(size, 1)))]
        if ext == ".3mf" and reads < MAX_3MF_READS:
            reads += 1
            meta = _read_3mf_meta(entry)
            if meta:
                has_title = True
            toks += meta

    body = " ".join(_norm(t) for t in toks if t)
    doc = (_norm(name) + " ") * 3 + body
    for w in re.findall(r"[a-z]{3,}", _norm(name) + " " + " ".join(_norm(t) for t in toks)):
        if w not in _GENERIC and not w.startswith(("ext", "sz")):
            words.append(w)
    return doc, words, has_title


def too_little_text(words: list[str], has_title: bool) -> bool:
    """True when a project has too few real words to classify safely."""
    return not has_title and len(set(words)) < MIN_WORDS


# ─────────────────────────────────────────────────────────────────────────────
# Training
# ─────────────────────────────────────────────────────────────────────────────


def available() -> bool:
    """True when scikit-learn is installed."""
    return _HAVE_SKLEARN


def labeled_projects(
    library: Path, categories: Optional[list[dict[str, Any]]] = None
) -> list[tuple[Path, str]]:
    """
    List (project folder, category) pairs from an organized library.

    Projects are the child folders of each "N - Name" category. Dashed
    sub-sections ("1.5 - Minis") and old-category wrappers are looked through
    one level. Folders starting with "_" are skipped.
    """
    found: list[tuple[Path, str]] = []
    try:
        tops = sorted(
            e for e in library.iterdir()
            if e.is_dir() and _TOP_CATEGORY.match(e.name)
        )
    except OSError:
        return found
    for top in tops:
        try:
            children = sorted(c for c in top.iterdir() if c.is_dir())
        except OSError:
            continue
        for child in children:
            if child.name.startswith((".", "_")):
                continue
            is_group = bool(_SUBGROUP.match(child.name)) or (
                categories is not None
                and match_category_folder(child.name, categories) is not None
            )
            if is_group:
                try:
                    inner = sorted(c for c in child.iterdir() if c.is_dir())
                except OSError:
                    continue
                found += [(c, top.name) for c in inner if not c.name.startswith((".", "_"))]
            else:
                found.append((child, top.name))
    return found


def _build_pipeline():
    return make_pipeline(
        make_union(
            TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True),
            TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), min_df=2,
                            sublinear_tf=True, max_features=200000),
        ),
        LogisticRegression(C=10, max_iter=3000, class_weight="balanced"),
    )


def train(
    library: Path,
    categories: Optional[list[dict[str, Any]]] = None,
    model_path: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Train on the library and save the model file.

    Returns
    -------
    dict[str, Any]
        {"trained": bool, "projects": int, "categories": {name: count},
        "reason": str}. ``trained`` is False (and nothing is written) when
        scikit-learn is missing or fewer than two categories have enough
        projects.
    """
    if not _HAVE_SKLEARN:
        return {"trained": False, "projects": 0, "categories": {},
                "reason": "scikit-learn is not installed"}

    docs: list[str] = []
    labels: list[str] = []
    for project, label in labeled_projects(library, categories):
        doc, words, has_title = project_tokens(project)
        if too_little_text(words, has_title):
            continue
        docs.append(doc)
        labels.append(label)

    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    keep = {c for c, n in counts.items() if n >= MIN_PROJECTS_PER_CATEGORY}
    pairs = [(d, l) for d, l in zip(docs, labels) if l in keep]
    if len(keep) < 2:
        return {"trained": False, "projects": len(pairs),
                "categories": counts,
                "reason": "need at least 2 categories with "
                          f"{MIN_PROJECTS_PER_CATEGORY}+ projects"}

    pipe = _build_pipeline().fit([d for d, _ in pairs], [l for _, l in pairs])
    payload = {
        "pipeline": pipe,
        "classes": list(pipe.classes_),
        "counts": {c: counts[c] for c in sorted(keep)},
        "trained_at": time.time(),
    }
    path = model_path or MODEL_PATH
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as fh:
        pickle.dump(payload, fh)
    os.replace(tmp, path)
    with _lock:
        _cache["mtime"] = None
    logger.info("ML model trained: %d projects, %d categories", len(pairs), len(keep))
    return {"trained": True, "projects": len(pairs),
            "categories": payload["counts"], "reason": ""}


def _load(model_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Load the saved model (cached by file mtime); None when absent/unreadable."""
    path = model_path or MODEL_PATH
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    with _lock:
        if _cache["mtime"] == (str(path), mtime):
            return _cache["model"]
        try:
            # The file is written by train() on this machine, never downloaded.
            with open(path, "rb") as fh:
                model = pickle.load(fh)
        except Exception as exc:  # corrupt or from another sklearn version
            logger.warning("Cannot load ML model %s: %s", path, exc)
            model = None
        _cache["mtime"], _cache["model"] = (str(path), mtime), model
        return model


def status(model_path: Optional[Path] = None) -> dict[str, Any]:
    """Describe the optional ML feature for the UI."""
    model = _load(model_path) if _HAVE_SKLEARN else None
    return {
        "available": _HAVE_SKLEARN,
        "trained": model is not None,
        "trained_at": model["trained_at"] if model else None,
        "categories": model["counts"] if model else {},
        "threshold": CONFIDENCE_THRESHOLD,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Suggesting
# ─────────────────────────────────────────────────────────────────────────────


def suggest(
    project_path: Path, model_path: Optional[Path] = None
) -> Optional[dict[str, Any]]:
    """
    Suggest a category for one project folder or loose file.

    Returns
    -------
    Optional[dict[str, Any]]
        None when scikit-learn or the model is missing. Otherwise
        {"category", "confidence", "top2": [(cat, conf), (cat, conf)],
        "thin": bool}; ``thin`` means too little text to trust.
    """
    if not _HAVE_SKLEARN:
        return None
    model = _load(model_path)
    if model is None:
        return None
    doc, words, has_title = project_tokens(Path(project_path))
    proba = model["pipeline"].predict_proba([doc])[0]
    order = np.argsort(-proba)[:2]
    top2 = [(str(model["classes"][i]), round(float(proba[i]), 3)) for i in order]
    return {
        "category": top2[0][0],
        "confidence": top2[0][1],
        "top2": top2,
        "thin": too_little_text(words, has_title),
    }


def decide(
    rule_category: str,
    ml: Optional[dict[str, Any]],
    threshold: float = CONFIDENCE_THRESHOLD,
    model_classes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """
    Combine the keyword rule result with the model's suggestion.

    Returns
    -------
    dict[str, Any]
        {"category", "confidence", "runner_up", "runner_up_confidence",
        "needs_review", "reason"}. Without a model this is just the rule
        result with no review flag, so behavior is unchanged.
    """
    out: dict[str, Any] = {
        "category": rule_category, "confidence": None, "runner_up": None,
        "runner_up_confidence": None, "needs_review": False, "reason": "",
    }
    if ml is None:
        return out

    rule_hit = rule_category != UNCATEGORIZED
    classes = model_classes if model_classes is not None else []
    if ml["thin"]:
        out["needs_review"] = True
        out["reason"] = "too little text to classify"
        if not rule_hit:
            out["category"] = ml["category"]
    elif rule_hit and rule_category == ml["category"]:
        pass  # rules and model agree
    elif rule_hit and classes and rule_category not in classes:
        pass  # small category the model cannot judge: the rule stands
    elif ml["confidence"] >= threshold:
        out["category"] = ml["category"]
    else:
        out["needs_review"] = True
        out["reason"] = (
            f"low confidence ({ml['confidence']:.2f}) and "
            + ("rules disagree" if rule_hit else "no keyword match")
        )
        if not rule_hit:
            out["category"] = ml["category"]

    # Report the model's view next to the chosen category: confidence of the
    # chosen one (None when the model did not rank it) and the best other guess.
    scores = dict(ml["top2"])
    chosen = out["category"]
    out["confidence"] = scores.get(chosen)
    others = [(c, p) for c, p in ml["top2"] if c != chosen]
    if others:
        out["runner_up"], out["runner_up_confidence"] = others[0]
    return out


def model_classes(model_path: Optional[Path] = None) -> list[str]:
    """Category names the saved model knows (empty when none)."""
    model = _load(model_path) if _HAVE_SKLEARN else None
    return list(model["classes"]) if model else []
