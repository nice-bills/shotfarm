# Arweave shot store (phase 2)

`shotfarm/arweave_store.py` is a `Store` backend (see [core-spec.md](core-spec.md) §2) that
keeps shot files on Arweave and finds them by content key.

- **Reads** use only the Python standard library: a GraphQL query on the gateway for
  transactions tagged `App-Name: ShotFarm`, `App-Version: 1`, `Shot-Key: <key>`, newest
  first, then `GET <gateway>/<txid>` for the data.
- **Writes** call `arweave/upload.mjs`, a small Node ESM script using the official
  [`arweave`](https://www.npmjs.com/package/arweave) package (`1.15.7`, pinned) and its
  chunked uploader, so files of tens of MB work.
- **Every upload** carries `App-Name`, `App-Version`, `Shot-Key`, `Content-Type` (from the
  file suffix) and `Kind` (from `meta["kind"]`). Other **string** values in `meta` become
  `Meta-<Name>` tags (e.g. `Meta-prompt`); non-strings and values over Arweave's 1024-byte
  tag limit are skipped.
- **Local cache**: `~/.cache/shotfarm/arweave` by default (`cache_dir=` overrides). A `put`
  warms it and `get` copies from it, so repeated reads never hit the gateway. Cache files
  are written atomically; the index is `index.json`.

```python
from pathlib import Path
from shotfarm.arweave_store import ArweaveStore

store = ArweaveStore("http://127.0.0.1:1984")   # gateway URL
ref = store.put(key, Path("shot.mp4"), {"kind": "final", "prompt": "..."})  # tx id
store.ref(key)                                   # tx id, newest first, or None
store.get(key, Path("work/"))                    # local copy (key + suffix), or None
```

## Wallet handling

The wallet JWK is read by the Node helper from the environment variable named by
`wallet_env` (default `SHOTFARM_ARWEAVE_JWK`). The Python side only forwards that one
variable, in the child process environment. It is never written to disk, never placed in
argv, and never logged.

```bash
export SHOTFARM_ARWEAVE_JWK='{"kty":"RSA", ...}'   # from your secret manager, not a repo file
```

`put()` raises `RuntimeError` naming the variable if it is unset. Nothing in the test suite
touches a real wallet.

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
node arweave/upload.mjs --mint <address> 10000000000000 --gateway http://127.0.0.1:1984
# upload (tags JSON on stdin), mine a block, then read it back through the store
echo '{"tags":[{"name":"App-Name","value":"ShotFarm"}]}' | \
  SHOTFARM_ARWEAVE_JWK="$JWK" node arweave/upload.mjs work/shot.mp4 --gateway http://127.0.0.1:1984
node arweave/upload.mjs --mine --gateway http://127.0.0.1:1984
```

`--mint` and `--mine` refuse any gateway whose host is not localhost/127.0.0.1/::1.

### Tests

```bash
python3 -m pytest -q tests/test_arweave_store.py
```

The fixture starts `arlocal` on a free port (using the local `arweave/node_modules/.bin/arlocal`
when present, otherwise `npx arlocal@1.1.66`), generates an in-memory wallet, mints 10 test
AR, uploads a ~1 MiB file and a 1x1 PNG, mines, and asserts byte-identical round trips,
`ref()`, `None` for unknown keys, tag contents, newest-first lookup, and cache-only reads.
The module skips when node/npx/arlocal are unavailable. No mainnet, no real funds.

Note: `put()` returns as soon as the transaction is posted. On ArLocal, mine a block before
reading the data back. On mainnet, confirmation takes its own time.

## Mainnet

**Never point this at mainnet without an explicitly approved wallet.** Uploading costs AR
and is permanent: a wrong or private file cannot be deleted. The code defaults are localhost
and the test suite only uses ArLocal; the gateway URL is always passed explicitly.

The straightforward path implemented here is a signed base-layer transaction with a reward
paid from the wallet in `SHOTFARM_ARWEAVE_JWK`. For media in the tens of MB, the likely
cheaper and simpler production path is **ArDrive Turbo** (a bundler that accepts fiat/credits
and posts data items), but it is **not implemented** in this repo yet. If you add it, keep
the same tag schema and GraphQL lookup so the store API does not change.
