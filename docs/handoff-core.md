# Handoff: core phase done (Dec 8 2026)

Branch `core-cache` (local, not pushed). Full suite: 121 passed, 1 skipped (live MEXC test, needs SHOTFARM_LIVE=1).
Run tests with `.venv/bin/python -m pytest -q` (system python has no pytest); Arweave tests need `cd arweave && npm ci`.

Built: content-addressed shot cache (graph.py, cache.py, store.py), film manifest + one-shot edit (manifest.py),
Arweave store with owner filter and mainnet guard (arweave_store.py, arweave/upload.mjs, ArLocal tests),
MEXC read-only price quote + hard budget cap (quote.py, budget.py, `shotfarm quote`), Nosana up/status/down
with fail-closed cost guard and stop-on-any-failure (nosana/farm.py, dry-run and fake-API tests only).

Reviews: docs/review/round1.md (24 findings, all fixed), then a confirming round; its 4 new findings fixed by hand.

Known limits: the cap charges jobs when they finish (up to one job per GPU can overshoot); nothing has run on a
real GPU, real gateway or the real Nosana API yet.

Next (needs the user): claim the Nosana credits, then `nosana/farm.py up --count 1` (needs a Rule 0 yes),
`shotfarm check`, export the real H3 workflows. Then the UI phase: ask the user for UI ideas first.
Posts: docs/posts/01-idea-post-draft.md waits on the user's title pick and rewording of 2 sections.
