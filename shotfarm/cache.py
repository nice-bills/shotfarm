"""Cached node production: look the recipe up in the store, render only on a miss."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

from .graph import node_key
from .store import NullStore, Store


class Cache:
    def __init__(self, store: Store | None, workdir: Path):
        self.store, self.dir = store or NullStore(), Path(workdir) / "cache"
        self.events: list[tuple[str, str, bool]] = []   # (key, kind, hit)
        self.nodes: dict[str, dict] = {}                # key -> {kind, parents}, for the manifest
        self._lock = threading.Lock()

    def node(self, kind: str, recipe: dict, parents: list[str], produce: Callable[[], Path]) -> tuple[str, Path]:
        key = node_key(kind, recipe, parents)
        path = self.store.get(key, self.dir)
        hit = path is not None
        if not hit:
            path = Path(produce())
            self.store.put(key, path, {"kind": kind, "recipe": recipe, "parents": list(parents)})
        with self._lock:
            self.events.append((key, kind, hit))
            self.nodes[key] = {"kind": kind, "parents": list(parents)}
        return key, path

    @property
    def hits(self) -> int:
        return sum(h for _, _, h in self.events)

    @property
    def misses(self) -> int:
        return len(self.events) - self.hits

    def summary(self) -> dict:
        by: dict[str, dict[str, int]] = {}
        for _, kind, hit in self.events:
            by.setdefault(kind, {"hits": 0, "misses": 0})["hits" if hit else "misses"] += 1
        return {"hits": self.hits, "misses": self.misses, "by_kind": by}
