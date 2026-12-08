# Arweave shot store (phase 2)

`shotfarm/arweave_store.py` is a `Store` backend (see [core-spec.md](core-spec.md) §2) that
keeps shot files on Arweave and finds them by content key.

- **Reads** use only the Python standard library: a GraphQL query on the gateway for
  transactions tagged `App-Name: ShotFarm`, `App-Version: 1`, `Shot-Key: <key>` **and signed
  by our own address** (`owners: [...]`), newest first, then `GET <gateway>/<txid>` for the
  data.
- **Writes** call `arweave/upload.mjs`, a small Node ESM script using the official
  [`arweave`](https://www.npmjs.com/package/arweave) package (`1.15.7`, pinned) and its
  chunked uploader, so files of tens of MB work.
- **Every upload** carries `App-Name`, `App-Version`, `Shot-Key`, `Content-Type` (from the
  file suffix) and `Kind` (from `meta["kind"]`).
- **The recipe and parents go on chain too**: `Recipe` and `Parents` hold the compact JSON
  (`{"seed":1,...}` / `["<key>", ...]`) so a shot is recoverable from Arweave alone. Arweave
  caps a tag value at 1024 bytes; when a value does not fit, the tag becomes
  `Recipe-Hash` / `Parents-Hash` (sha256 of the same compact JSON) and the full value lives
  only in `film.json`. That fallback is logged at INFO.
- Other **string** values in `meta` become `Meta-<Name>` tags (e.g. `Meta-prompt`);
  non-strings and values over the 1024-byte tag limit are skipped.
- **Local cache**: `~/.cache/shotfarm/arweave` by default (`cache_dir=` overrides). A `put`
  warms it and `get` copies from it, so repeated reads never hit the gateway. Cache files
  and `index.json` are written with unique temp names plus `os.replace`, and `put` holds a
  per-key lock, so concurrent workers cannot corrupt the index. (Two *processes* sharing one
  cache dir can still lose one another's index line; the transaction ids are always
  recoverable from the gateway.)

```python
from pathlib import Path
from shotfarm.arweave_store import ArweaveStore

store = ArweaveStore("http://127.0.0.1:1984")   # gateway URL; owner derived from the wallet
ref = store.put(key, Path("shot.mp4"), {"kind": "final", "recipe": {...}, "parents": [...]})  # tx id
store.ref(key)                                   # tx id, newest first, or None
store.get(key, Path("work/"))                    # local copy (key + suffix), or None
```

## Owner filtering: shot keys are public

Every key is listed in `film.json`, which is public. Anyone can therefore post a transaction
carrying somebody else's `Shot-Key`. Reads only accept transactions signed by **our** address,
passed as `owner=` or derived once from the wallet through the helper (`--address`):

```python
ArweaveStore(gateway)                                   # owner derived from SHOTFARM_ARWEAVE_JWK
ArweaveStore(gateway, owner="43-character-address")     # no wallet needed to read
```

- A read with neither an `owner` nor a wallet raises `RuntimeError` naming the variable.
- A warm local cache still answers without an address.
- If you pass `owner=` that is **not** the wallet that signs, `put()` refuses: the upload
  would be invisible to every later read. Pass the matching pair.
- `put()` still wins over older uploads of the same key by the same wallet (newest first).

## Wallet handling

The wallet JWK is read by the Node helper from the environment variable named by
`wallet_env` (default `SHOTFARM_ARWEAVE_JWK`). The Python side only forwards that one
variable, in the child process environment. It is never written to disk, never placed in
argv, never logged, and never committed.

```bash
export SHOTFARM_ARWEAVE_JWK='{"kty":"RSA", ...}'   # from your secret manager, not a repo file
```

`put()` raises `RuntimeError` naming the variable if it is unset. Nothing in the test suite
touches a real wallet.

## Failures are cache misses

A gateway that is down, slow, or answering 500 is not an exception in the middle of a render:
`get()` and `ref()` log a warning and return `None`, i.e. "not cached", and the shot is
produced again. `store.last_error` holds the reason for the most recent miss (cleared on
success) so a report can show why a run did not hit.

## Local development: ArLocal

ArLocal is a local Arweave gateway. Everything below is localhost only.

```bash
npm ci --prefix arweave          # arweave 1.15.7 + arlocal 1.1.66
NODE_OPTIONS="--require $PWD/arweave/arlocal-shim.cjs" npx arlocal 1984
```

The `NODE_OPTIONS` shim restores `buffer.SlowBuffer` in `arweave/arlocal-shim.cjs`, which
Node 24+ removed but `avsc` (an ArLocal dependency) still imports at startup.

In another shell:

```bash
node arweave/upload.mjs --genkey > /dev/null            # prints a throwaway JWK (do not save it)
SHOTFARM_ARWEAVE_JWK="$JWK" node arweave/upload.mjs --address   # the wallet's address
node arweave/upload.mjs --mint <address> 10000000000000 --gateway http://127.0.0.1:1984
# upload (tags JSON on stdin), mine a block, then read it back through the store
echo '{"tags":[{"name":"App-Name","value":"ShotFarm"}]}' | \
  SHOTFARM_ARWEAVE_JWK="$JWK" node arweave/upload.mjs work/shot.mp4 --gateway http://127.0.0.1:1984
node arweave/upload.mjs --mine --gateway http://127.0.0.1:1984
```

`--mint` and `--mine` refuse any gateway whose host is not localhost/127.0.0.1/::1, and so
does an upload unless mainnet is explicitly allowed (below).

### Tests

```bash
python3 -m pytest -q tests/test_arweave_store.py
```

The fixture starts `arlocal` on a free port (using the local `arweave/node_modules/.bin/arlocal`
when present, otherwise `npx arlocal@1.1.66`), generates an in-memory wallet, mints 10 test
AR, then checks: byte-identical round trips through a **second store with an empty cache**
(so the 1 MiB file really exercises the chunked download), `ref()`, `None` for unknown keys,
`Recipe`/`Parents` tags and the `-Hash` fallback, newest-first lookup, cache-only reads,
another wallet's upload under the same key being ignored, gateway failures as misses, the
mainnet guard, the upload byte cap, concurrent puts into one cache, and a render through
`shotfarm.cache.Cache` against a mock node where the second run is a cache hit from Arweave.
The wallet env var is set through `pytest.MonkeyPatch` and restored afterwards. The module
skips when node/npx/arlocal are unavailable. No mainnet, no real funds.

Note: `put()` returns as soon as the transaction is posted. On ArLocal, mine a block before
reading the data back. On mainnet, confirmation takes its own time.

## Mainnet

**Never point this at mainnet without an explicitly approved wallet.** Uploading costs AR
and is permanent: a wrong or private file cannot be deleted.

- The constructor and `upload.mjs` both refuse a non-localhost gateway unless
  `SHOTFARM_ARWEAVE_ALLOW_MAINNET=1` is exported; the message names the variable.
- `max_upload_bytes` (constructor kwarg, default 200 MB) caps a single `put`; raise it
  deliberately if a file really must be bigger.
- The code defaults are localhost and the test suite only uses ArLocal; the gateway URL is
  always passed explicitly.

The straightforward path implemented here is a signed base-layer transaction with a reward
paid from the wallet in `SHOTFARM_ARWEAVE_JWK`. For media in the tens of MB, the likely
cheaper and simpler production path is **ArDrive Turbo** (a bundler that accepts fiat/credits
and posts data items), but it is **not implemented** in this repo yet. If you add it, keep
the same tag schema, owner filter and GraphQL lookup so the store API does not change.
