"""Integration tests for ArweaveStore against ArLocal on localhost.

No mainnet, no real funds: the gateway is a throwaway ``arlocal`` process on a
free port, and the wallet is generated in memory per test run and passed to the
Node helper through the environment only.

Run with ``python3 -m pytest -q tests/test_arweave_store.py``. Install the Node
side once with ``npm ci --prefix arweave`` (or let ``npx arlocal@1.1.66`` fetch
the gateway on first use). The module skips cleanly when node/npx/arlocal are
missing.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from shotfarm.arweave_store import ArweaveStore

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "arweave" / "upload.mjs"
SHIM = ROOT / "arweave" / "arlocal-shim.cjs"
WALLET_ENV = "SHOTFARM_ARWEAVE_JWK"
MINT_WINSTON = 10 * 10**12  # 10 AR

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


@pytest.fixture(scope="module")
def store(gateway: str, wallet: dict, tmp_path_factory) -> ArweaveStore:
    previous = os.environ.get(WALLET_ENV)
    os.environ[WALLET_ENV] = wallet["jwk"]
    cache = tmp_path_factory.mktemp("arweave-cache")
    try:
        yield ArweaveStore(gateway, cache_dir=cache)
    finally:
        if previous is None:
            os.environ.pop(WALLET_ENV, None)
        else:
            os.environ[WALLET_ENV] = previous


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


def test_roundtrip_1mb_mp4(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    data = random.Random(1234).randbytes(1 << 20)  # 1 MiB
    source = tmp_path / "shot.mp4"
    source.write_bytes(data)
    key = "a" * 64

    txid = _put_and_mine(store, gateway, key, source)
    assert len(txid) == 43

    got = store.get(key, tmp_path / "back")
    assert got is not None and got.suffix == ".mp4"
    assert got.read_bytes() == data
    assert store.ref(key) == txid


def test_roundtrip_png(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "frame.png"
    source.write_bytes(PNG)
    key = "b" * 64

    txid = _put_and_mine(store, gateway, key, source, {"kind": "frame"})

    got = store.get(key, tmp_path / "back")
    assert got is not None and got.suffix == ".png"
    assert got.read_bytes() == PNG
    assert store.ref(key) == txid


def test_unknown_key_returns_none(store: ArweaveStore, tmp_path: Path) -> None:
    dest = tmp_path / "nothing-here"
    assert store.get("f" * 64, dest) is None
    assert store.ref("f" * 64) is None
    assert not dest.exists()


def test_tags_are_written(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"not really a video, but the tags do not care")
    key = "c" * 64

    txid = _put_and_mine(
        store,
        gateway,
        key,
        source,
        {"kind": "final", "prompt": "a red barn at dusk", "seed": 42, "note": "x" * 2000},
    )

    tags = _tags_for(gateway, txid)
    assert tags["App-Name"] == "ShotFarm"
    assert tags["App-Version"] == "1"
    assert tags["Shot-Key"] == key
    assert tags["Kind"] == "final"
    assert tags["Content-Type"] == "video/mp4"
    assert tags["Meta-prompt"] == "a red barn at dusk"
    # Non-string meta is not tagged; neither is a value over Arweave's 1024-byte cap.
    assert "Meta-seed" not in tags
    assert "Meta-note" not in tags


def test_cache_serves_reads_without_the_gateway(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    source = tmp_path / "cached.mkv"
    source.write_bytes(b"cache me once")
    key = "d" * 64
    txid = _put_and_mine(store, gateway, key, source)

    first = store.get(key, tmp_path / "first")
    assert first is not None and first.read_bytes() == source.read_bytes()

    # A store pointed at a dead gateway still resolves the warmed key.
    offline = ArweaveStore("http://127.0.0.1:1", cache_dir=store.cache_dir)
    second = offline.get(key, tmp_path / "second")
    assert second is not None and second.read_bytes() == source.read_bytes()
    assert offline.ref(key) == txid


def test_newest_transaction_wins(store: ArweaveStore, gateway: str, tmp_path: Path) -> None:
    key = "e" * 64
    older = tmp_path / "older.json"
    newer = tmp_path / "newer.json"
    older.write_text('{"version": 1}')
    newer.write_text('{"version": 2}')

    _put_and_mine(store, gateway, key, older)
    _mine(gateway)  # separate block height, so HEIGHT_DESC is unambiguous
    newest = _put_and_mine(store, gateway, key, newer)

    fresh = ArweaveStore(gateway, cache_dir=tmp_path / "fresh-cache")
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
