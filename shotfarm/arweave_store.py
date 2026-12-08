"""Arweave backend for the shot store (phase 2).

Lookups go through the gateway's GraphQL index: transactions tagged
``App-Name: ShotFarm``, ``App-Version: 1`` and ``Shot-Key: <key>`` that are
**signed by our own wallet** are fetched newest first, then the data is
downloaded with a plain ``GET <gateway>/<txid>``. Only the Python standard
library (``urllib``) is used for reads.

Writes shell out to ``arweave/upload.mjs`` (Node + the official ``arweave``
package) because signing and chunked upload are done with the SDK. The wallet
JWK is read by that helper from the environment variable named by
``wallet_env``; it is never written to disk, put in argv, or logged here.

A small local cache under ``cache_dir`` (default ``~/.cache/shotfarm/arweave``)
makes repeated ``get`` calls local, including after the gateway is gone.

Shot keys are public (they are listed in ``film.json``), so anyone can upload a
transaction carrying somebody else's ``Shot-Key``. Reads therefore filter the
GraphQL query by ``owner``: the store's own Arweave address, either passed to
the constructor or derived from the wallet in ``wallet_env`` by the helper.
Gateway failures are logged and reported as a cache miss (``None``), never as
an exception: a store that cannot be reached should cost a re-render, not a
crashed run.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

APP_NAME = "ShotFarm"
APP_VERSION = "1"

# Refuse to sign for anything but a local gateway unless this is explicitly set.
MAINNET_ENV = "SHOTFARM_ARWEAVE_ALLOW_MAINNET"

_GQL_TIMEOUT = 60  # seconds
_HTTP_TIMEOUT = 300  # seconds, per socket read during a download
_UPLOAD_TIMEOUT = 900  # seconds, a tens-of-MB chunked upload can be slow
_HELPER_TIMEOUT = 120  # seconds, for --address (key generation is slow)
_MAX_CACHE_BYTES = 256 * 1024 * 1024  # don't duplicate huge uploads into the cache
DEFAULT_MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # per-store cap on what one put may send

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

_LOG = logging.getLogger(__name__)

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
query FindShot($app: String!, $ver: String!, $key: String!, $owners: [String!]!) {
  transactions(first: 5, sort: HEIGHT_DESC, owners: $owners, tags: [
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
_ADDRESS = re.compile(r"[A-Za-z0-9_-]{43}")
_TXID = re.compile(r"[A-Za-z0-9_-]{43}")
_MAX_TAG_VALUE_BYTES = 1024


class ArweaveUnavailable(RuntimeError):
    """The gateway could not be reached or answered with an error (treated as a cache miss)."""


def _default_cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(root) / "shotfarm" / "arweave"


def _default_helper() -> Path:
    return Path(__file__).resolve().parent.parent / "arweave" / "upload.mjs"


def _safe_name(key: str) -> str:
    return key if _SAFE_NAME.fullmatch(key) else hashlib.sha256(key.encode()).hexdigest()


def _is_local_gateway(gateway: str) -> bool:
    host = (urllib.parse.urlsplit(gateway).hostname or "").lower()
    return host in _LOCAL_HOSTS


def _mainnet_allowed() -> bool:
    return os.environ.get(MAINNET_ENV, "").strip().lower() in {"1", "true", "yes"}


def content_type_for(path: str | Path) -> str:
    return _CONTENT_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


class ArweaveStore:
    """Store protocol backend on Arweave (see docs/core-spec.md section 2).

    ``owner`` is our Arweave address. Pass it to read a store without a wallet
    (any process can verify shots it uploaded earlier); leave it as ``None`` and
    the address is derived once from the wallet in ``wallet_env`` through the
    Node helper. Only transactions signed by that address are ever read, so a
    stranger who learns a public shot key cannot poison our cache.
    """

    def __init__(
        self,
        gateway: str,
        wallet_env: str = "SHOTFARM_ARWEAVE_JWK",
        cache_dir: Path | None = None,
        helper: Path | None = None,
        owner: str | None = None,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        self.gateway = gateway.rstrip("/")
        if not _is_local_gateway(self.gateway) and not _mainnet_allowed():
            raise RuntimeError(
                f"refusing the non-local Arweave gateway {self.gateway!r}: uploads cost AR and are "
                f"permanent. Set {MAINNET_ENV}=1 to allow a mainnet gateway."
            )
        if owner is not None:
            owner = owner.strip()
            if not _ADDRESS.fullmatch(owner):
                raise ValueError(f"owner must be a 43-character Arweave address, got {owner!r}")
        if int(max_upload_bytes) <= 0:
            raise ValueError("max_upload_bytes must be positive")
        self.wallet_env = wallet_env
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
        self.helper = Path(helper) if helper is not None else _default_helper()
        self.max_upload_bytes = int(max_upload_bytes)
        self.last_error: str | None = None  # why the most recent read missed, if it did
        self._owner = owner
        self._owner_checked = False  # has an explicit owner been compared with the wallet?
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.Lock] = {}

    # -- Store protocol -----------------------------------------------------

    def get(self, key: str, dest_dir: Path) -> Path | None:
        """Copy the stored file for ``key`` into ``dest_dir``; None if unknown."""
        dest_dir = Path(dest_dir)
        with self._lock_for(key):
            cached = self._cached_file(key)
            if cached is not None:
                self.last_error = None
                return self._copy_out(cached, dest_dir)

            try:
                candidates = self._search(key)
            except ArweaveUnavailable as exc:
                return self._miss(key, exc)
            if not candidates:
                self.last_error = None
                return None

            errors: list[str] = []
            for txid, tags in candidates:
                suffix = _SUFFIXES.get(tags.get("Content-Type", ""), "")
                try:
                    path = self._download(key, txid, suffix, tags)
                except (urllib.error.URLError, OSError, RuntimeError) as exc:
                    errors.append(f"{txid}: {exc}")
                    continue
                self.last_error = None
                return self._copy_out(path, dest_dir)
            # A read that fails on every candidate is a miss, not a crash.
            return self._miss(key, ArweaveUnavailable(f"every candidate failed to download: {errors}"))

    def put(self, key: str, path: Path, meta: dict) -> str:
        """Upload ``path`` tagged for ``key``; returns the Arweave transaction id.

        ``put`` does not wait for confirmation: on a local gateway, mine a block
        (``node arweave/upload.mjs --mine``) before reading it back; on mainnet
        the transaction confirms in its own time.
        """
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(path)
        size = path.stat().st_size
        if size > self.max_upload_bytes:
            raise RuntimeError(
                f"refusing to upload {path.name}: {size} bytes is over max_upload_bytes="
                f"{self.max_upload_bytes} for this store"
            )
        raw_key = os.environ.get(self.wallet_env)
        if not raw_key:
            raise RuntimeError(
                f"{self.wallet_env} is not set. Export an Arweave JWK in that variable "
                "(never commit it) or pass wallet_env to ArweaveStore."
            )
        self._check_owner_matches_wallet(raw_key)

        tags = self._tags_for(key, path, meta)
        # Minimal environment: the helper only needs node on PATH and the JWK.
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            self.wallet_env: raw_key,
        }
        if _mainnet_allowed():
            env[MAINNET_ENV] = os.environ[MAINNET_ENV]
        with self._lock_for(key):  # concurrent puts of one key share index.json and the cache file
            proc = subprocess.run(
                [
                    self._node(),
                    str(self.helper),
                    str(path),
                    "--gateway",
                    self.gateway,
                    "--wallet-env",
                    self.wallet_env,
                ],
                input=json.dumps({"tags": tags}),
                capture_output=True,
                text=True,
                timeout=_UPLOAD_TIMEOUT,
                env=env,
            )
            if proc.returncode != 0:
                tail = (proc.stderr or "").strip().splitlines()[-4:]
                raise RuntimeError("Arweave upload failed: " + " | ".join(tail))
            txid = self._json_field(proc.stdout, "id")
            if not isinstance(txid, str) or not _TXID.fullmatch(txid):
                raise RuntimeError(f"Arweave helper returned an invalid transaction id: {txid!r}")

            suffix = path.suffix.lower() if path.suffix else ""
            self._remember(key, txid, suffix, tags)
            if size <= _MAX_CACHE_BYTES:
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
            try:
                candidates = self._search(key)
            except ArweaveUnavailable as exc:
                return self._miss(key, exc)
            if not candidates:
                self.last_error = None
                return None
            txid, tags = candidates[0]
            self._remember(key, txid, _SUFFIXES.get(tags.get("Content-Type", ""), ""), tags)
            self.last_error = None
            return txid

    # -- owner / wallet -----------------------------------------------------

    @property
    def owner(self) -> str:
        """Our Arweave address; derived from the wallet on first use when not given."""
        with self._lock:
            if self._owner is None:
                self._owner = self._wallet_address()
            return self._owner

    def _wallet_address(self, raw_key: str | None = None) -> str:
        raw = raw_key if raw_key is not None else os.environ.get(self.wallet_env)
        if not raw:
            raise RuntimeError(
                "ArweaveStore needs an owner address to read: export a JWK in "
                f"{self.wallet_env} (never commit it) or pass owner='<43-character address>'."
            )
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""), self.wallet_env: raw}
        proc = subprocess.run(
            [self._node(), str(self.helper), "--address", "--wallet-env", self.wallet_env],
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT,
            env=env,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()[-4:]
            raise RuntimeError("Arweave helper could not read the wallet: " + " | ".join(tail))
        address = self._json_field(proc.stdout, "address")
        if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
            raise RuntimeError(f"Arweave helper returned an invalid wallet address: {address!r}")
        return address

    def _check_owner_matches_wallet(self, raw_key: str) -> None:
        """An explicit owner that is not the signing wallet would upload shots reads never find."""
        if self._owner is None or self._owner_checked:
            return
        address = self._wallet_address(raw_key)  # raises if the helper cannot read the wallet
        if address != self._owner:
            raise RuntimeError(
                f"the wallet in {self.wallet_env} is {address}, but this store reads owner "
                f"{self._owner}: the upload would be invisible to it. Pass the matching owner."
            )
        self._owner_checked = True

    def _node(self) -> str:
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("node is not on PATH; it is needed to sign and inspect Arweave uploads")
        if not self.helper.is_file():
            raise RuntimeError(f"Arweave upload helper not found: {self.helper}")
        return node

    @staticmethod
    def _json_field(stdout: str, field: str):
        """The last line of helper output is one JSON object; pull one field out of it."""
        try:
            return json.loads((stdout or "").strip().splitlines()[-1])[field]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"Arweave helper returned unexpected output: {(stdout or '')[:300]!r}") from exc

    # -- GraphQL / HTTP -----------------------------------------------------

    def _search(self, key: str) -> list[tuple[str, dict[str, str]]]:
        """Own transactions for ``key``, newest first; raises ArweaveUnavailable."""
        payload = {
            "query": _SEARCH_QUERY,
            "variables": {"app": APP_NAME, "ver": APP_VERSION, "key": key, "owners": [self.owner]},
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
            raise ArweaveUnavailable(f"Arweave GraphQL {exc.code}: {detail}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ArweaveUnavailable(f"Arweave GraphQL at {self.gateway} failed: {exc}") from exc
        if not isinstance(body, dict):
            raise ArweaveUnavailable(f"Arweave GraphQL returned unexpected data: {body!r:.200}")
        if body.get("errors"):
            raise ArweaveUnavailable(f"Arweave GraphQL error: {body['errors']}")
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

    def _miss(self, key: str, exc: Exception) -> None:
        """Log a failed read and report it as a cache miss."""
        self.last_error = f"{type(exc).__name__}: {exc}"
        _LOG.warning("Arweave: treating key %s as a cache miss: %s", key, self.last_error)
        return None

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
            data = json.loads(self._index_path().read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_index(self, index: dict) -> None:
        # Unique temp name: two processes sharing a cache dir must not race on os.replace.
        tmp = self._index_path().with_name(f".index.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(index, sort_keys=True, indent=1))
            os.replace(tmp, self._index_path())
        finally:
            tmp.unlink(missing_ok=True)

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
        tmp = dest.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            shutil.copyfile(source, tmp)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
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
        # The recipe and parents are what a cache hit is, so they belong on chain too.
        if "recipe" in meta:
            tags.extend(self._json_tags("Recipe", meta["recipe"]))
        if "parents" in meta:
            tags.extend(self._json_tags("Parents", meta["parents"]))
        reserved = {"app-name", "app-version", "shot-key", "kind", "content-type",
                    "recipe", "recipe-hash", "parents", "parents-hash"}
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

    @staticmethod
    def _json_tags(name: str, value) -> list[dict[str, str]]:
        """A compact JSON tag, or ``<name>-Hash`` when the value is too big to tag.

        Arweave caps a tag value at 1024 bytes. A recipe with a long prompt still
        hashes to a small, stable fingerprint, and the full value is recoverable
        from ``film.json`` (which is itself in the store).
        """
        try:
            encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            encoded = repr(value)
        raw = encoded.encode()
        if len(raw) <= _MAX_TAG_VALUE_BYTES:
            return [{"name": name, "value": encoded}]
        digest = hashlib.sha256(raw).hexdigest()
        _LOG.info("Arweave: %s is %d bytes, over the tag limit; writing %s-Hash=%s instead",
                  name, len(raw), name, digest)
        return [{"name": f"{name}-Hash", "value": digest}]

    def __repr__(self) -> str:  # never prints wallet material
        return f"ArweaveStore(gateway={self.gateway!r}, owner={self._owner!r}, cache_dir={str(self.cache_dir)!r})"
