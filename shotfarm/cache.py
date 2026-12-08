"""Cached node production: look the recipe up in the store, render only on a miss."""
from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path
from typing import Callable

from .graph import node_key
from .store import NullStore, Store

LOG = logging.getLogger("shotfarm.cache")


class Cache:
    """Store lookups on the calling thread, store writes on one background worker.

    A remote ``put`` can take minutes, and the GPU that just finished is still
    billing, so uploading inline kept a paid node idle. Worse, an exception from
    ``put`` looked like a failed render: the scheduler re-rendered the shot on
    another node and maybe dropped a healthy one, paying twice for one shot. So
    the produced file *is* the result, and an upload can only fail to leave a
    ref behind; ``flush`` waits for the queue and ``upload_errors`` names what is
    missing from the manifest.
    """

    def __init__(self, store: Store | None, workdir: Path, uploads: bool | None = None):
        self.store = store or NullStore()
        self.dir = Path(workdir) / "cache"
        self.events: list[tuple[str, str, bool]] = []   # (key, kind, hit)
        self.nodes: dict[str, dict] = {}                # key -> {kind, parents}, for the manifest
        self.uploaded: dict[str, str] = {}              # key -> store ref
        self.upload_errors: dict[str, str] = {}         # key -> why the upload failed
        self._produced: dict[str, Path] = {}            # key -> the file made this run, upload may be in flight
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._pending = 0
        self._uploads = (not isinstance(self.store, NullStore)) if uploads is None else uploads

    def node(self, kind: str, recipe: dict, parents: list[str], produce: Callable[[], Path]) -> tuple[str, Path]:
        key = node_key(kind, recipe, parents)
        with self._lock:
            path = self._produced.get(key)   # a repeat within one run is a hit, even mid-upload
        hit = path is not None
        if not hit:
            path = self.store.get(key, self.dir)
            hit = path is not None
        if not hit:
            path = Path(produce())
            with self._lock:
                self._produced[key] = path
            self._put(key, path, {"kind": kind, "recipe": recipe, "parents": list(parents)})
        with self._lock:
            self.events.append((key, kind, hit))
            self.nodes[key] = {"kind": kind, "parents": list(parents)}
        return key, path

    # -- uploads ------------------------------------------------------------
    def _put(self, key: str, path: Path, meta: dict) -> None:
        """Hand the file to the uploader; never raises, never blocks the caller."""
        if not self._uploads:
            return
        with self._cv:
            self._pending += 1
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._upload_loop, name="shotfarm-upload", daemon=True)
                self._worker.start()
        self._queue.put((key, path, meta))

    def _upload_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            key, path, meta = item
            try:
                ref = self.store.put(key, Path(path), meta)
            except Exception as exc:  # noqa: BLE001 - an upload must never fail a render
                with self._cv:
                    self.upload_errors[key] = repr(exc)
                LOG.warning("store.put failed for %s: %r", key[:12], exc)
            else:
                with self._cv:
                    self.uploaded[key] = ref
            finally:
                with self._cv:
                    self._pending -= 1
                    self._cv.notify_all()
                self._queue.task_done()

    def flush(self, timeout: float | None = None) -> dict[str, str]:
        """Wait for every queued upload; returns the keys that failed to upload."""
        with self._cv:
            done = self._cv.wait_for(lambda: self._pending == 0, timeout=timeout)
            pending = self._pending
            if not done:
                LOG.warning("%d store upload(s) still running; their refs will be missing", pending)
            return dict(self.upload_errors)

    # -- report -------------------------------------------------------------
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
        return {"hits": self.hits, "misses": self.misses, "by_kind": by,
                "uploads": len(self.uploaded), "upload_failures": dict(self.upload_errors)}
