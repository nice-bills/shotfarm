"""Integration tests for ArweaveStore against ArLocal on localhost.

No mainnet, no real funds: the gateway is a throwaway ``arlocal`` process on a
free port, and the wallet is generated in memory per test run and passed to the
Node helper through the environment only. Nothing here touches ``arweave.net``.

Run with ``python3 -m pytest -q tests/test_arweave_store.py``. Install the Node
side once with ``npm ci --prefix arweave`` (or let ``npx arlocal@1.1.66`` fetch
the gateway on first use). The module skips cleanly when node/npx/arlocal are
missing.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import random
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shotfarm.arweave_store import MAINNET_ENV, ArweaveStore
from shotfarm.storyboard import load
from shotfarm.strategies import Renderer, Templates
from tests.mock_node import MockNode

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "arweave" / "upload.mjs"
SHIM = ROOT / "arweave" / "arlocal-shim.cjs"
WALLET_ENV = "SHOTFARM_ARWEAVE_JWK"
MINT_WINSTON = 10 * 10**12  # 10 AR
T = ROOT / "tests" / "templates"
TEMPLATES = Templates(image=str(T / "image.json"), i2v=str(T / "i2v.json"), fl2v=str(T / "fl2v.json"),
                      draft=str(T / "i2v.json"), final=str(T / "final.json"))

NODE = shutil.which("node")
NPX = shutil.which("npx")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is required for ArLocal and the upload helper")

# 1x1 transparent PNG
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="
)


# ---------------------------------------------------------------------------
# ArLocal + wallet fixtures
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _arlocal_command() -> list[str] | None:
    local = ROOT / "arweave" / "node_modules" / ".bin" / "arlocal"
    if local.exists():
        return [str(NODE), str(local)]  # explicit node so the NODE_OPTIONS shim applies
    if NPX is None:
        return None
    return [str(NPX), "--yes", "arlocal@1.1.66"]


def _wait_until_ready(url: str, proc: subprocess.Popen, timeout: float = 45.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"{url}/info", timeout=1) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.25)
    return False


@pytest.fixture(scope="module")
def gateway(tmp_path_factory) -> str:
    command = _arlocal_command()
    if command is None:
        pytest.skip("arlocal is not installed (npm ci --prefix arweave) and npx is unavailable")
    if not SHIM.is_file():
        pytest.skip(f"missing Node 24+ compatibility shim: {SHIM}")

    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    workdir = tmp_path_factory.mktemp("arlocal")
    env = dict(os.environ)
    env["NODE_OPTIONS"] = f"--require {SHIM}".strip()
    proc = subprocess.Popen(
        command + [str(port), "--hidelogs"],
        cwd=workdir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if not _wait_until_ready(url, proc):
        proc.terminate()
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            output = ""
        pytest.skip(f"arlocal did not start on {url}: {(output or '')[-800:]}")
    try:
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _helper(*args: str, gateway: str | None = None, env: dict | None = None, stdin: str | None = None) -> str:
    command = [str(NODE), str(HELPER), *args]
    if gateway is not None:
        command += ["--gateway", gateway]
    proc = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=300, env=env)
    assert proc.returncode == 0, f"{' '.join(command[:4])} failed: {proc.stderr[-1200:]}"
    return proc.stdout.strip()


def _jwk_to_address(jwk: dict) -> str:
    raw = base64.urlsafe_b64decode(jwk["n"] + "=" * (-len(jwk["n"]) % 4))
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode())


def _tags_for(gateway: str, txid: str) -> dict[str, str]:
    query = "query($id: ID!) { transaction(id: $id) { id tags { name value } } }"
    request = urllib.request.Request(
        f"{gateway}/graphql",
        data=json.dumps({"query": query, "variables": {"id": txid}}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        body = json.loads(response.read().decode())
    assert not body.get("errors"), body["errors"]
    tags = (body["data"]["transaction"] or {}).get("tags") or []
    return {tag["name"]: tag["value"] for tag in tags}


@pytest.fixture(scope="module")
def wallet(gateway: str) -> dict:
    raw_jwk = _helper("--genkey")
    jwk = json.loads(raw_jwk)
    address = _jwk_to_address(jwk)
    _helper("--mint", address, str(MINT_WINSTON), gateway=gateway)
    balance = int(_get_json(f"{gateway}/wallet/{address}/balance"))
    assert balance == MINT_WINSTON, f"mint did not land: {balance} != {MINT_WINSTON}"
    return {"jwk": raw_jwk, "address": address}


def _new_wallet(gateway: str) -> dict:
    """A second, independent wallet (the one an attacker would use)."""
    raw_jwk = _helper("--genkey")
    jwk = json.loads(raw_jwk)
    address = _jwk_to_address(jwk)
    _helper("--mint", address, str(MINT_WINSTON), gateway=gateway)
    return {"jwk": raw_jwk, "address": address}


@pytest.fixture
def wallet_env(wallet: dict):
    """The JWK in the environment only, restored afterwards whatever the test does."""
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv(WALLET_ENV, wallet["jwk"])
    try:
        yield wallet["address"]
    finally:
        monkeypatch.undo()


@pytest.fixture
def store(gateway: str, wallet_env: str, tmp_path: Path) -> ArweaveStore:
    # No owner: the address comes from the wallet through the Node helper.
    return ArweaveStore(gateway, cache_dir=tmp_path / "cache")


def _mine(gateway: str) -> None:
    _helper("--mine", gateway=gateway)


def _put_and_mine(store: ArweaveStore, gateway: str, key: str, path: Path, meta: dict | None = None) -> str:
    txid = store.put(key, path, meta or {"kind": "final"})
    _mine(gateway)
    return txid


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_mint_gives_the_wallet_test_ar(wallet: dict, gateway: str) -> None:
    assert len(wallet["address"]) == 43
    balance = int(_get_json(f"{gateway}/wallet/{wallet['address']}/balance"))
    assert balance == MINT_WINSTON


def test_owner_is_derived_from_the_wallet(store: ArweaveStore, wallet: dict) -> None:
    assert store.owner == wallet["address"]
    assert store.owner == wallet["address"]  # cached after the first helper call


def test_roundtrip_1mb_mp4_through_a_second_store(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    data = random.Random(1234).randbytes(1 << 20)  # 1 MiB, so the chunked downloader runs
    source = tmp_path / "shot.mp4"
    source.write_bytes(data)
    key = "a" * 64

    txid = _put_and_mine(store, gateway, key, source)
    assert len(txid) == 43

    # A different store with an empty cache has to come down from the gateway.
    reader = ArweaveStore(gateway, cache_dir=tmp_path / "empty-cache", owner=store.owner)
    got = reader.get(key, tmp_path / "back")
    assert got is not None and got.suffix == ".mp4"
    assert got.read_bytes() == data
    assert reader.ref(key) == txid
    assert not list((tmp_path / "empty-cache" / "objects").rglob(".tmp"))  # no half-written blobs


def test_roundtrip_png_through_a_second_store(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "frame.png"
    source.write_bytes(PNG)
    key = "b" * 64

    txid = _put_and_mine(store, gateway, key, source, {"kind": "frame"})

    reader = ArweaveStore(gateway, cache_dir=tmp_path / "empty-cache", owner=store.owner)
    got = reader.get(key, tmp_path / "back")
    assert got is not None and got.suffix == ".png"
    assert got.read_bytes() == PNG
    assert reader.ref(key) == txid


def test_unknown_key_returns_none(store: ArweaveStore, tmp_path: Path) -> None:
    dest = tmp_path / "nothing-here"
    assert store.get("f" * 64, dest) is None
    assert store.ref("f" * 64) is None
    assert store.last_error is None
    assert not dest.exists()


def test_recipe_and_parents_are_tagged(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"not really a video, but the tags do not care")
    key = "c" * 64
    # Exactly what shotfarm.cache.Cache sends for a hit-able node.
    meta = {
        "kind": "final",
        "recipe": {"template": "ab" * 32, "prompt": "a red barn at dusk", "seed": 42, "guide_frames": 22},
        "parents": ["1" * 64, "2" * 64],
        "prompt": "a red barn at dusk",  # an extra plain string still becomes a Meta- tag
    }

    txid = _put_and_mine(store, gateway, key, source, meta)

    tags = _tags_for(gateway, txid)
    assert tags["App-Name"] == "ShotFarm"
    assert tags["App-Version"] == "1"
    assert tags["Shot-Key"] == key
    assert tags["Kind"] == "final"
    assert tags["Content-Type"] == "video/mp4"
    assert json.loads(tags["Recipe"]) == meta["recipe"]  # the recipe itself is on chain
    assert json.loads(tags["Parents"]) == meta["parents"]  # so is the line of descent
    assert "Recipe-Hash" not in tags and "Parents-Hash" not in tags
    assert tags["Meta-prompt"] == "a red barn at dusk"
    assert len(tags["Recipe"].encode()) <= 1024


def test_oversized_recipe_falls_back_to_a_hash(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "long.mp4"
    source.write_bytes(b"a recipe too big for one tag")
    key = "c1" + "d" * 62
    recipe = {"prompt": "x" * 5000, "seed": 1}

    txid = _put_and_mine(store, gateway, key, source, {"kind": "final", "recipe": recipe, "parents": ["p" * 64]})

    tags = _tags_for(gateway, txid)
    canonical = json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode()
    assert "Recipe" not in tags  # over Arweave's 1024-byte tag cap
    assert tags["Recipe-Hash"] == hashlib.sha256(canonical).hexdigest()
    assert json.loads(tags["Parents"]) == ["p" * 64]  # small enough, still verbatim


def test_cache_serves_reads_without_the_gateway(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "cached.mkv"
    source.write_bytes(b"cache me once")
    key = "d" * 64
    txid = _put_and_mine(store, gateway, key, source)

    first = store.get(key, tmp_path / "first")
    assert first is not None and first.read_bytes() == source.read_bytes()

    # A store pointed at a dead gateway still resolves the warmed key.
    offline = ArweaveStore("http://127.0.0.1:1", cache_dir=store.cache_dir, owner=store.owner)
    second = offline.get(key, tmp_path / "second")
    assert second is not None and second.read_bytes() == source.read_bytes()
    assert offline.ref(key) == txid
    assert offline.last_error is None


def test_other_wallets_upload_under_the_same_key_is_ignored(
    store: ArweaveStore, wallet: dict, gateway: str, tmp_path: Path
) -> None:
    """Shot keys are public in film.json; a stranger's look-alike must never win."""
    key = "e" * 64
    ours = tmp_path / "ours.json"
    ours.write_text('{"mine": true}')
    txid = _put_and_mine(store, gateway, key, ours, {"kind": "film"})
    _mine(gateway)  # a later block, so a height-first search would pick the stranger

    stranger = _new_wallet(gateway)
    dirty = tmp_path / "theirs.json"
    dirty.write_text('{"poisoned": true}')
    env = {**os.environ, WALLET_ENV: stranger["jwk"]}
    forged = json.loads(
        _helper(
            str(dirty),
            gateway=gateway,
            env=env,
            stdin=json.dumps({"tags": [
                {"name": "App-Name", "value": "ShotFarm"},
                {"name": "App-Version", "value": "1"},
                {"name": "Shot-Key", "value": key},
                {"name": "Content-Type", "value": "application/json"},
            ]}),
        )
    )["id"]
    _mine(gateway)
    assert forged != txid

    fresh = ArweaveStore(gateway, cache_dir=tmp_path / "fresh-cache", owner=wallet["address"])
    assert fresh.ref(key) == txid
    got = fresh.get(key, tmp_path / "back")
    assert got is not None and got.read_text() == '{"mine": true}'


def test_newest_own_transaction_wins(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    key = "e1" + "f" * 62
    older = tmp_path / "older.json"
    newer = tmp_path / "newer.json"
    older.write_text('{"version": 1}')
    newer.write_text('{"version": 2}')

    _put_and_mine(store, gateway, key, older)
    _mine(gateway)  # separate block height, so HEIGHT_DESC is unambiguous
    newest = _put_and_mine(store, gateway, key, newer)

    fresh = ArweaveStore(gateway, cache_dir=tmp_path / "fresh-cache", owner=store.owner)
    assert fresh.ref(key) == newest
    got = fresh.get(key, tmp_path / "back")
    assert got is not None and got.read_text() == '{"version": 2}'


def test_put_without_wallet_reports_the_variable_name(gateway: str, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(WALLET_ENV, raising=False)
    store = ArweaveStore(gateway, cache_dir=tmp_path / "cache")
    source = tmp_path / "orphan.bin"
    source.write_bytes(b"no wallet")
    with pytest.raises(RuntimeError, match=WALLET_ENV):
        store.put("1" * 64, source, {"kind": "final"})


def test_put_with_a_wallet_that_is_not_the_owner_is_refused(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    """Reads filter by owner, so an upload from another wallet would be invisible: fail loudly."""
    stranger = _new_wallet(gateway)
    source = tmp_path / "other.bin"
    source.write_bytes(b"x")
    mismatch = ArweaveStore(gateway, cache_dir=tmp_path / "cache", owner=stranger["address"])
    with pytest.raises(RuntimeError, match="does not match owner|invisible"):
        mismatch.put("2" * 64, source, {"kind": "final"})


def test_reads_without_a_wallet_need_an_owner_but_cached_reads_do_not(
    store: ArweaveStore, wallet: dict, gateway: str, tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "shot.mp4"
    source.write_bytes(b"owner-filtered")
    key = "3" * 64
    _put_and_mine(store, gateway, key, source)

    monkeypatch.delenv(WALLET_ENV, raising=False)
    walletless = ArweaveStore(gateway, cache_dir=tmp_path / "no-wallet-cache")
    with pytest.raises(RuntimeError, match="owner"):
        walletless.get(key, tmp_path / "back")
    with pytest.raises(RuntimeError, match="owner"):
        walletless.ref(key)

    # With the address passed explicitly, a wallet-less process can read the chain.
    reader = ArweaveStore(gateway, cache_dir=tmp_path / "reader-cache", owner=wallet["address"])
    got = reader.get(key, tmp_path / "back")
    assert got is not None and got.read_bytes() == b"owner-filtered"

    # A warm cache needs no address at all.
    warm = ArweaveStore(gateway, cache_dir=store.cache_dir)
    assert warm.get(key, tmp_path / "warm").read_bytes() == b"owner-filtered"
    assert warm.ref(key)


def test_mainnet_gateway_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(MAINNET_ENV, raising=False)
    with pytest.raises(RuntimeError, match=MAINNET_ENV):
        ArweaveStore("https://arweave.net", cache_dir=tmp_path / "cache")

    payload = tmp_path / "shot.bin"
    payload.write_bytes(b"x")
    proc = subprocess.run(
        [str(NODE), str(HELPER), str(payload), "--gateway", "https://arweave.net"],
        input=json.dumps({"tags": []}), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode != 0 and "local gateway" in proc.stderr

    # The opt-in is explicit, and then the store may point anywhere.
    monkeypatch.setenv(MAINNET_ENV, "1")
    allowed = ArweaveStore("https://arweave.net", cache_dir=tmp_path / "cache2", owner="0" * 43)
    assert allowed.gateway == "https://arweave.net"


def test_upload_byte_cap_is_enforced(gateway: str, store: ArweaveStore, tmp_path: Path) -> None:
    capped = ArweaveStore(gateway, cache_dir=tmp_path / "cache", max_upload_bytes=32)
    source = tmp_path / "big.mp4"
    source.write_bytes(b"x" * 33)
    with pytest.raises(RuntimeError, match="max_upload_bytes"):
        capped.put("4" * 64, source, {"kind": "final"})
    with pytest.raises(ValueError):
        ArweaveStore(gateway, cache_dir=tmp_path / "c2", max_upload_bytes=0)
    assert capped.ref("4" * 64) is None  # nothing was signed or sent


def test_gateway_failures_are_cache_misses(tmp_path: Path, wallet: dict, caplog) -> None:
    unreachable = ArweaveStore("http://127.0.0.1:1", cache_dir=tmp_path / "cache", owner=wallet["address"])
    broken_url, broken = _broken_gateway()
    try:
        down = ArweaveStore(broken_url, cache_dir=tmp_path / "cache2", owner=wallet["address"])
        with caplog.at_level(logging.WARNING, logger="shotfarm.arweave_store"):
            assert unreachable.get("a" * 64, tmp_path / "d") is None
            assert unreachable.ref("a" * 64) is None
            assert down.get("b" * 64, tmp_path / "d") is None
            assert down.ref("b" * 64) is None
        assert caplog.text.count("cache miss") == 4
        assert "GraphQL" in unreachable.last_error and "500" in down.last_error
    finally:
        broken.shutdown()
        broken.server_close()


def _broken_gateway() -> tuple[str, ThreadingHTTPServer]:
    """A localhost gateway whose /graphql answers 500 with a body that is not JSON."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep pytest output clean
            pass

        def do_POST(self):
            body = b"<html>upstream exploded</html>"
            self.send_response(500)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}", server


def test_concurrent_puts_keep_one_valid_index(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    keys = [f"{i:02x}{i:062x}" for i in range(6)]
    files = []
    for i in range(len(keys)):
        path = tmp_path / f"f{i}.bin"
        path.write_bytes(bytes([i]) * 64)
        files.append(path)

    errors: list[Exception] = []

    def work(i: int) -> None:
        try:
            store.put(keys[i], files[i], {"kind": "frame"})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(keys))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors

    index = json.loads((store.cache_dir / "index.json").read_text())
    assert set(keys) <= set(index)
    assert not list(store.cache_dir.glob(".index.*"))  # unique temp files are cleaned up
    assert not list((store.cache_dir / "objects").rglob(".tmp"))

    _mine(gateway)
    fresh = ArweaveStore(gateway, cache_dir=tmp_path / "fresh-cache", owner=store.owner)
    assert all(fresh.ref(key) for key in keys)


def test_arweave_store_through_cache_renders_once(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    """Cache + ArweaveStore driving a real (mock) render, then a hit on the next run."""
    sb = load(ROOT / "examples" / "storyboard.yaml")
    node = MockNode(render_seconds=0.1)
    try:
        first = Renderer(sb, TEMPLATES, tmp_path / "run1", store=store)
        key, clip = first.keyframe_node(node.url, 0)
        assert node.prompts == 1  # the mock GPU did the work
        assert clip.is_file() and clip.suffix == ".png"
        assert first.cache.flush() == {}  # uploads run in the background; finish() waits the same way

        _mine(gateway)
        # A fresh cache: the second run has to read the shot back from ArLocal.
        reader = ArweaveStore(gateway, cache_dir=tmp_path / "reader-cache", owner=store.owner)
        second = Renderer(sb, TEMPLATES, tmp_path / "run2", store=reader)
        again_key, again_clip = second.keyframe_node(node.url, 0)

        assert again_key == key
        assert node.prompts == 1  # a hit: no second GPU job
        assert again_clip.read_bytes() == clip.read_bytes()
        assert (second.cache.hits, second.cache.misses) == (1, 0)
        assert reader.ref(key) == store.ref(key)
    finally:
        node.close()
