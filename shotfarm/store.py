"""Where finished nodes live. LocalStore is a directory; phase 2 adds an Arweave backend."""
from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Protocol


class Store(Protocol):
    def get(self, key: str, dest_dir: Path) -> Path | None: ...   # local copy if present, else None
    def put(self, key: str, path: Path, meta: dict) -> str: ...   # returns a ref (local: relative path; arweave: tx id)
    def ref(self, key: str) -> str | None: ...


class NullStore:
    """No caching: every node is produced, nothing is kept. The default."""

    def get(self, key: str, dest_dir: Path) -> Path | None:
        return None

    def put(self, key: str, path: Path, meta: dict) -> str:
        return ""

    def ref(self, key: str) -> str | None:
        return None


class LocalStore:
    """objects/<key[:2]>/<key><suffix> plus index.json. Thread-safe; writes are tmp file + rename."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        (self.root / "objects").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._idx = self._read()

    def _read(self) -> dict:
        try:
            return json.loads((self.root / "index.json").read_text())
        except FileNotFoundError:
            return {}

    def _write(self) -> None:
        tmp = self.root / f"index.{uuid.uuid4().hex}.tmp"
        tmp.write_text(json.dumps(self._idx, indent=1))
        os.replace(tmp, self.root / "index.json")

    def ref(self, key: str) -> str | None:
        with self._lock:
            if key not in self._idx:
                self._idx = self._read()  # another instance may have written it
            e = self._idx.get(key)
            return e["ref"] if e else None

    def get(self, key: str, dest_dir: Path) -> Path | None:
        ref = self.ref(key)
        src = self.root / ref if ref else None
        if not src or not src.exists():
            return None
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{key[:16]}{src.suffix}"
        tmp = dest_dir / f".{uuid.uuid4().hex}{src.suffix}"
        shutil.copy2(src, tmp)  # a copy, so callers may edit it in place (trim_head does)
        os.replace(tmp, dest)
        return dest

    def put(self, key: str, path: Path, meta: dict) -> str:
        path = Path(path)
        ref = f"objects/{key[:2]}/{key}{path.suffix}"
        dest = self.root / ref
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / f".{uuid.uuid4().hex}.tmp"
        try:
            shutil.copy2(path, tmp)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        with self._lock:
            self._idx = {**self._read(), **self._idx, key: {"ref": ref, "suffix": path.suffix, "meta": meta}}
            self._write()
        return ref
