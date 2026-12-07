"""Arweave backend for the shot store (phase 2).

Lookups go through the gateway's GraphQL index: transactions tagged
``App-Name: ShotFarm``, ``App-Version: 1`` and ``Shot-Key: <key>`` are fetched
newest first, then the data is downloaded with a plain ``GET <gateway>/<txid>``.
Only the Python standard library (``urllib``) is used for reads.

Writes shell out to ``arweave/upload.mjs`` (Node + the official ``arweave``
package) because signing and chunked upload are done with the SDK. The wallet
JWK is read by that helper from the environment variable named by
``wallet_env``; it is never written to disk, put in argv, or logged here.

A small local cache under ``cache_dir`` (default ``~/.cache/shotfarm/arweave``)
makes repeated ``get`` calls local, including after the gateway is gone.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

APP_NAME = "ShotFarm"
APP_VERSION = "1"

_GQL_TIMEOUT = 60  # seconds
_HTTP_TIMEOUT = 300  # seconds, per socket read during a download
_UPLOAD_TIMEOUT = 900  # seconds, a tens-of-MB chunked upload can be slow
_MAX_CACHE_BYTES = 256 * 1024 * 1024  # don't duplicate huge uploads into the cache

# file suffix -> Content-Type tag on upload
_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".json": "application/json",
    ".txt": "text/plain",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".bin": "application/octet-stream",
}

# Content-Type tag -> file suffix on download (first mapping wins for duplicates)
_SUFFIXES: dict[str, str] = {}
for _suffix, _type in _CONTENT_TYPES.items():
    _SUFFIXES.setdefault(_type, _suffix)

_SEARCH_QUERY = """
query FindShot($app: String!, $ver: String!, $key: String!) {
  transactions(first: 5, sort: HEIGHT_DESC, tags: [
    {name: "App-Name", values: [$app]},
    {name: "App-Version", values: [$ver]},
    {name: "Shot-Key", values: [$key]}
  ]) {
    edges { node { id tags { name value } } }
  }
}
"""

_SAFE_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SAFE_META_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MAX_TAG_VALUE_BYTES = 1024


def _default_cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(root) / "shotfarm" / "arweave"


def _default_helper() -> Path:
    return Path(__file__).resolve().parent.parent / "arweave" / "upload.mjs"


def _safe_name(key: str) -> str:
    return key if _SAFE_NAME.fullmatch(key) else hashlib.sha256(key.encode()).hexdigest()


def content_type_for(path: str | Path) -> str:
    return _CONTENT_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


class ArweaveStore:
    """Store protocol backend on Arweave (see docs/core-spec.md section 2)."""

    def __init__(
        self,
        gateway: str,
        wallet_env: str = "SHOTFARM_ARWEAVE_JWK",
        cache_dir: Path | None = None,
        helper: Path | None = None,
    ) -> None:
        self.gateway = gateway.rstrip("/")
        self.wallet_env = wallet_env
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
        self.helper = Path(helper) if helper is not None else _default_helper()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.Lock] = {}

    # -- Store protocol -----------------------------------------------------

    def get(self, key: str, dest_dir: Path) -> Path | None:
        """Copy the stored file for ``key`` into ``dest_dir``; None if unknown."""
        dest_dir = Path(dest_dir)
        lock = self._lock_for(key)
        with lock:
            cached = self._cached_file(key)
            if cached is not None:
                return self._copy_out(cached, dest_dir)

            candidates = self._search(key)
            if not candidates:
                return None

            errors: list[str] = []
            for txid, tags in candidates:
                suffix = _SUFFIXES.get(tags.get("Content-Type", ""), "")
                try:
                    path = self._download(key, txid, suffix, tags)
                except (urllib.error.URLError, OSError, RuntimeError) as exc:
                    errors.append(f"{txid}: {exc}")
                    continue
                return self._copy_out(path, dest_dir)
            raise RuntimeError(f"Arweave: every candidate for key {key} failed to download: {errors}")

    def put(self, key: str, path: Path, meta: dict) -> str:
        """Upload ``path`` tagged for ``key``; returns the Arweave transaction id.

        ``put`` does not wait for confirmation: on a local gateway, mine a block
        (``node arweave/upload.mjs --mine``) before reading it back; on mainnet
        the transaction confirms in its own time.
        """
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(path)
        raw_key = os.environ.get(self.wallet_env)
        if not raw_key:
            raise RuntimeError(
                f"{self.wallet_env} is not set. Export an Arweave JWK in that variable "
                "(never commit it) or pass wallet_env to ArweaveStore."
            )
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("node is not on PATH; it is needed to sign Arweave uploads")
        if not self.helper.is_file():
            raise RuntimeError(f"Arweave upload helper not found: {self.helper}")

        tags = self._tags_for(key, path, meta)
        # Minimal environment: the helper only needs node on PATH and the JWK.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            self.wallet_env: raw_key,
        }
        cmd = [
            node,
            str(self.helper),
            str(path),
            "--gateway",
            self.gateway,
            "--wallet-env",
            self.wallet_env,
        ]
        proc = subprocess.run(
            cmd,
            input=json.dumps({"tags": tags}),
            capture_output=True,
            text=True,
            timeout=_UPLOAD_TIMEOUT,
            env=env,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()[-4:]
            raise RuntimeError("Arweave upload failed: " + " | ".join(tail))
        try:
            txid = json.loads(proc.stdout.strip().splitlines()[-1])["id"]
        except (ValueError, KeyError, IndexError) as exc:
            raise RuntimeError(f"Arweave helper returned unexpected output: {proc.stdout[:300]!r}") from exc
        if not isinstance(txid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", txid):
            raise RuntimeError(f"Arweave helper returned an invalid transaction id: {txid!r}")

        suffix = path.suffix.lower() if path.suffix else ""
        self._remember(key, txid, suffix, tags)
        if path.stat().st_size <= _MAX_CACHE_BYTES:
            try:
                self._store_in_cache(key, path, suffix, txid, tags)
            except OSError:
                pass  # the upload succeeded; the cache is only an optimisation
        return txid

    def ref(self, key: str) -> str | None:
        """Arweave transaction id for ``key``, newest first; None if unknown."""
        with self._lock_for(key):
            cached = self._read_index().get(key)
            if cached and cached.get("ref"):
                return cached["ref"]
            candidates = self._search(key)
            if not candidates:
                return None
            txid, tags = candidates[0]
            self._remember(key, txid, _SUFFIXES.get(tags.get("Content-Type", ""), ""), tags)
            return txid

    # -- GraphQL / HTTP -----------------------------------------------------

    def _search(self, key: str) -> list[tuple[str, dict[str, str]]]:
        payload = {
            "query": _SEARCH_QUERY,
            "variables": {"app": APP_NAME, "ver": APP_VERSION, "key": key},
        }
        request = urllib.request.Request(
            f"{self.gateway}/graphql",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=_GQL_TIMEOUT) as response:
                body = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise RuntimeError(f"Arweave GraphQL {exc.code}: {detail}") from exc
        if body.get("errors"):
            raise RuntimeError(f"Arweave GraphQL error: {body['errors']}")
        edges = (((body.get("data") or {}).get("transactions") or {}).get("edges")) or []
        results: list[tuple[str, dict[str, str]]] = []
        for edge in edges:
            node = edge.get("node") or {}
            txid = node.get("id")
            if not txid:
                continue
            tags = {t.get("name"): t.get("value") for t in node.get("tags") or [] if t.get("name")}
            results.append((txid, tags))
        return results

    def _download(self, key: str, txid: str, suffix: str, tags: dict[str, str]) -> Path:
        """GET <gateway>/<txid> into the cache, atomically, and return its path."""
        url = f"{self.gateway}/{txid}"
        fd, tmp_name = tempfile.mkstemp(prefix=".download-", dir=self.cache_dir)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=_HTTP_TIMEOUT) as response:
                while True:
                    chunk = response.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
            dest = self._cache_path(key, suffix)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self._remember(key, txid, suffix, tags, size=dest.stat().st_size)
        return dest

    # -- local cache --------------------------------------------------------

    def _lock_for(self, key: str) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = threading.Lock()
            return lock

    def _index_path(self) -> Path:
        return self.cache_dir / "index.json"

    def _read_index(self) -> dict:
        try:
            return json.loads(self._index_path().read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _write_index(self, index: dict) -> None:
        tmp = self._index_path().with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, sort_keys=True, indent=1))
        os.replace(tmp, self._index_path())

    def _remember(self, key: str, txid: str, suffix: str, tags: dict[str, str], size: int | None = None) -> None:
        with self._lock:
            index = self._read_index()
            entry = {"ref": txid, "suffix": suffix, "tags": tags}
            if size is not None:
                entry["size"] = size
            index[key] = entry
            self._write_index(index)

    def _cache_path(self, key: str, suffix: str) -> Path:
        name = _safe_name(key)
        return self.cache_dir / "objects" / name[:2] / f"{name}{suffix}"

    def _cached_file(self, key: str) -> Path | None:
        entry = self._read_index().get(key)
        if not entry:
            return None
        path = self._cache_path(key, entry.get("suffix", ""))
        return path if path.is_file() else None

    def _store_in_cache(self, key: str, source: Path, suffix: str, txid: str, tags: list[dict]) -> None:
        dest = self._cache_path(key, suffix)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.tmp")
        shutil.copyfile(source, tmp)
        os.replace(tmp, dest)
        self._remember(key, txid, suffix, {t["name"]: t["value"] for t in tags}, size=dest.stat().st_size)

    def _copy_out(self, source: Path, dest_dir: Path) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / source.name
        if dest.is_file() and dest.stat().st_size == source.stat().st_size:
            return dest
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        shutil.copyfile(source, tmp)
        os.replace(tmp, dest)
        return dest

    # -- tags ---------------------------------------------------------------

    def _tags_for(self, key: str, path: Path, meta: dict) -> list[dict[str, str]]:
        tags = [
            {"name": "App-Name", "value": APP_NAME},
            {"name": "App-Version", "value": APP_VERSION},
            {"name": "Shot-Key", "value": key},
            {"name": "Content-Type", "value": content_type_for(path)},
        ]
        kind = meta.get("kind")
        if isinstance(kind, str) and kind:
            tags.append({"name": "Kind", "value": kind})
        reserved = {"app-name", "app-version", "shot-key", "kind", "content-type"}
        for name, value in meta.items():
            if not isinstance(value, str) or name.lower() in reserved:
                continue
            tag_name = f"Meta-{name[:59]}"
            if not _SAFE_META_NAME.fullmatch(tag_name):
                continue
            if len(value.encode()) > _MAX_TAG_VALUE_BYTES:
                continue  # Arweave caps tag values at 1024 bytes
            tags.append({"name": tag_name, "value": value})
        return tags

    def __repr__(self) -> str:  # never prints wallet material
        return f"ArweaveStore(gateway={self.gateway!r}, cache_dir={str(self.cache_dir)!r})"
