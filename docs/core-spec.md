# Core spec: content-addressed shots, store, manifest, edit (phase 1)

Goal: a film is a graph of render nodes. Each node's identity is a hash of its **recipe**,
so re-running a storyboard only renders nodes that are not already in the store, and an edit to one
shot re-renders a small, predictable set of nodes. Arweave becomes one backend of the store (phase 2).
MEXC price quote is phase 3. Nothing here talks to a real network; tests use mock nodes + a local dir.

## 1. Node keys (`shotfarm/graph.py`)
- `node_key(kind: str, recipe: dict, parents: list[str]) -> str` = sha256 hex of canonical JSON
  (`json.dumps(..., sort_keys=True, separators=(",", ":"))`) of `{"v": 1, "kind", "recipe", "parents"}`.
- **Key on the recipe, never on output bytes.** Renders and ffmpeg cuts are not byte-reproducible.
- Recipe for a render node includes: template *content* hash (sha256 of canonical template JSON, not its path),
  every filled value except uploaded file names (prompt, seed, seconds, frames, width, height,
  draft width and height, fps, audio),
  `GUIDE_FRAMES`, and an optional `model` tag from farm config. File inputs appear only as parent keys.
- Recipe for a derived node (frame extract, cut, trim) includes the operation and its numeric
  parameters (frame indices, e.g. `{"op": "cut", "start_frame": 74, "frames": 22}`), parents = source node keys.
- Kinds: `keyframe`, `draft`, `draft_pinned`, `frame`, `anchor_guide`, `anchor_last`, `final`, `seq`, `fl2v`.

## 2. Store (`shotfarm/store.py`)
```python
class Store(Protocol):
    def get(self, key: str, dest_dir: Path) -> Path | None   # local copy if present, else None
    def put(self, key: str, path: Path, meta: dict) -> str   # returns a ref (local: relative path; arweave: tx id)
    def ref(self, key: str) -> str | None
```
- `LocalStore(root)`: files at `root/objects/<key[:2]>/<key><suffix>`, `root/index.json` maps key → {ref, suffix, meta}.
  Thread-safe (scheduler runs workers in threads). Writes are atomic (tmp file + rename).
- `NullStore` (no caching) keeps today's behaviour; it is the default when no store is configured.

## 3. Cached rendering
- One helper, e.g. `Cache(store, workdir).node(kind, recipe, parents, produce: Callable[[], Path]) -> (key, Path)`:
  look up; on miss call `produce()`, `put` the result, record a miss; on hit record a hit. Keep
  counters `hits`, `misses`, and a list of `(key, kind, hit: bool)` for the report and tests.
- Wire it into `Renderer` and all three strategies so every render AND every derived file
  (extracted frame, guide cut, last-frame anchor, trimmed final) goes through it. Strategy behaviour
  and outputs stay the same when the store is `NullStore`. Existing tests must still pass unchanged.
- A render node's parents are the keys of the files it uploads (FIRST_FRAME, LAST_FRAME, GUIDE_CLIP).

## 4. Anchor windows in draft-then-parallel
Today anchors are cut from the stitched animatic at times that drift 5 frames earlier per join
(finals keep base−5 frames). A guide window can therefore overlap more than one draft.
- Compute each draft's nominal start/end on the animatic timeline from its frame count (recipe-derived, no ffprobe).
- An anchor node's parents = the keys of the drafts its window overlaps, in order, and its recipe = the window
  in *local* times of those drafts. Cut it from those drafts (concatenate the overlapping parts if it spans two),
  not from the stitched animatic, so an anchor does not depend on unrelated drafts.
- Keep the produced timings identical to today's within 1 frame.

## 5. Manifest (`shotfarm/manifest.py`)
- After a render, write `film.json`: `{"v":1, "title", "strategy", "storyboard": <segments+keyframes as data>,
  "shots": [{"index", "key", "ref"}], "nodes": {key: {"kind", "parents", "ref"}}, "drafts": [keys in order]}`.
  Include every node the film depends on (drafts and anchors too) so a fork can re-render any shot.
- The manifest itself is put into the store; its key is the film id. `finish()` report gains
  `film_id`, `cache: {hits, misses, by_kind}`.

## 6. Edit (the point of the whole thing)
`edit(manifest, shot=k, prompt=..., seed=None) -> new manifest`, CLI `python -m shotfarm edit film.json --shot k --prompt "..."`.
- Strategy draft-parallel. Re-drafting shot k sequentially would change every later draft (the chain), so instead:
  render **draft k as `draft_pinned`**: first frame = last frame of draft k−1 (a `frame` node), last frame =
  first frame of draft k+1 (a `frame` node), template `draft_pinned` (falls back to `fl2v`). Draft k=0 pins only its end;
  the last shot pins only its start (use `draft`).
- All other drafts are reused from the old manifest by key. Anchors and finals are then recomputed through the cache:
  only nodes whose parents or recipe changed miss.
- **Required test** (6-segment storyboard, mock nodes, LocalStore): full render, then edit shot 2.
  Assert: exactly 1 draft miss (draft 2, kind `draft_pinned`); final misses = {2} ∪ {finals whose anchors overlap draft 2},
  and that set has ≤ 3 members; every other final is a hit; the new film stitches and plays;
  the old manifest still resolves (all its refs still in the store). Also: re-running the unchanged storyboard is 100% hits, 0 GPU jobs.
- Also test edit for k = 0 and k = last.

## 7. Out of scope for phase 1
Arweave backend, MEXC quote, spending cap, UI. Do not add dependencies beyond numpy, PyYAML, pytest.

## Honest numbers for the post
An edit costs 1 cheap draft + about 2–3 final renders (≈ $0.03–0.05 at $0.48/GPU-hr), not 1 render.
Wall time ≈ draft + one final render on warm nodes; add ~4 min if nodes are cold.
