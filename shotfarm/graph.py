"""Node keys: every file in a film is identified by a hash of its recipe.

Key on the recipe (what we asked for), never on output bytes: renders and ffmpeg
cuts are not byte-reproducible, so a byte hash would never hit twice.
"""
from __future__ import annotations

import hashlib
import json

KINDS = {"keyframe", "draft", "draft_pinned", "frame", "anchor_guide", "anchor_last",
         "final", "seq", "fl2v", "film"}


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def node_key(kind: str, recipe: dict, parents: list[str]) -> str:
    """sha256 of the canonical recipe plus the keys of every input file."""
    if kind not in KINDS:
        raise ValueError(f"unknown node kind {kind!r}")
    return hashlib.sha256(canonical({"v": 1, "kind": kind, "recipe": recipe, "parents": list(parents)}).encode()).hexdigest()


def template_hash(template: dict) -> str:
    """Hash template *content*, so renaming or moving the file does not bust the cache."""
    return hashlib.sha256(canonical(template).encode()).hexdigest()


def r4(x: float) -> float:
    """Round times to 4 dp so float noise cannot change a key."""
    return round(float(x), 4)
