"""film.json: the recipe of a finished film, and edit(), which re-renders one shot of it."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import media
from .budget import Budget
from .graph import node_key
from .storyboard import Segment, Storyboard
from .store import Store
from .strategies import (Renderer, Templates, _final_pass, _last_frame, charge_serial, finish)

LOG = logging.getLogger("shotfarm.manifest")


def _storyboard_data(sb: Storyboard) -> dict:
    """Only what the user wrote. Frame counts and file paths are derived, so they stay out."""
    return {"title": sb.title, "style": sb.style, "width": sb.width, "height": sb.height, "fps": sb.fps,
            "keyframes": list(sb.keyframes),
            "segments": [{"index": s.index, "prompt": s.prompt, "seconds": s.seconds, "audio": s.audio, "seed": s.seed}
                         for s in sb.segments]}


def _storyboard(data: dict) -> Storyboard:
    sb = Storyboard(data["title"], data["style"], list(data["keyframes"]), [Segment(**s) for s in data["segments"]],
                    data["width"], data["height"], data["fps"])
    sb.validate()
    return sb


def _reachable(nodes: dict, shots: list[str], drafts: list[str]) -> dict:
    """Only nodes the film still needs: walking parents from the shots and drafts.

    An edit reuses the old manifest's nodes; without this it would keep the replaced
    draft, its anchors and its finals, and a chain of edits would grow the old film
    inside the new one.
    """
    keep: set[str] = set()
    stack = [*shots, *drafts]
    while stack:
        k = stack.pop()
        if k in keep or k not in nodes:
            continue
        keep.add(k)
        stack.extend(nodes[k].get("parents") or [])
    return {k: n for k, n in nodes.items() if k in keep}


def record(result: dict, workdir: Path, strategy: str) -> dict:
    """Write film.json next to the film and put it in the store; its key is the film id."""
    r: Renderer = result["renderer"]
    store = r.cache.store
    shots, drafts = result["shot_keys"], result.get("draft_keys", [])
    nodes = _reachable({**result.get("base_nodes", {}), **r.cache.nodes}, shots, drafts)
    film_id = node_key("film", {"title": r.sb.title, "strategy": strategy, "drafts": drafts}, shots)
    m = {"v": 1, "id": film_id, "title": r.sb.title, "strategy": strategy, "storyboard": _storyboard_data(r.sb),
         "shots": [{"index": i, "key": k, "ref": store.ref(k)} for i, k in enumerate(shots)],
         "nodes": {k: {**n, "ref": store.ref(k)} for k, n in nodes.items()}, "drafts": drafts}
    path = Path(workdir) / "film.json"
    path.write_text(json.dumps(m, indent=1))
    try:
        store.put(film_id, path, {"kind": "film"})
    except Exception as exc:  # noqa: BLE001 - the film is on disk; only its store ref is missing
        LOG.warning("film.json was written but not stored: %r", exc)
        m["store_error"] = repr(exc)
    return m


def load(path: str | Path) -> dict:
    return json.loads(Path(path).read_text())


def edit(manifest: dict, shot: int, prompt: str, seed: int | None = None, *, store: Store, templates: Templates,
         endpoints: list[str], workdir: Path, model: str = "", usd_per_gpu_hour: float = 0.48,
         crossfade: float = 0.0, cold_start_seconds: float = 240, budget: Budget | None = None,
         quote: dict | None = None, log=print) -> dict:
    """Change one shot of a draft-parallel film and re-render only what that touches.

    Re-drafting shot k in the chain would change every later draft, so draft k is rendered pinned to
    the last frame of draft k-1 and the first frame of draft k+1. Every other draft is reused by key;
    anchors and finals then go back through the cache and only those whose inputs changed miss.
    """
    if manifest["strategy"] != "draft-parallel":
        raise ValueError(f"edit needs a draft-parallel film, not {manifest['strategy']!r}")
    sb = _storyboard(manifest["storyboard"])
    n = len(sb.segments)
    if not 0 <= shot < n:
        raise ValueError(f"shot {shot} is outside 0..{n - 1}")
    workdir = Path(workdir)
    seg = sb.segments[shot]
    seg.prompt = f"{prompt} {sb.style}".strip()
    if seed is not None:
        seg.seed = seed
    r = Renderer(sb, templates, workdir, store=store, model=model)

    def fetch(key: str) -> Path:
        p = store.get(key, workdir / "old")
        if p is None:
            raise RuntimeError(f"store has no {key[:12]}: cannot edit a film whose shots were never stored")
        return p

    t0 = time.time()
    drafts = [(k, fetch(k)) for k in manifest["drafts"]]
    kf0 = next(k for k, nd in manifest["nodes"].items() if nd["kind"] == "keyframe")
    first = _last_frame(r, *drafts[shot - 1], workdir / "draft_frames" / f"{shot}.png") if shot else (kf0, fetch(kf0))
    seg.first_frame, keys = str(first[1]), {"FIRST_FRAME": first[0]}
    if shot < n - 1:
        # Pin the end to what the next draft starts with, so the join to it stays seamless.
        last = r.cache.node("frame", {"op": "frame", "at": "first"}, [drafts[shot + 1][0]],
                            lambda: media.extract_frame(drafts[shot + 1][1], workdir / "draft_first" / f"{shot + 1}.png", "first"))
        seg.last_frame, keys["LAST_FRAME"] = str(last[1]), last[0]
        drafts[shot] = r.segment_node(endpoints[0], seg, "draft_pinned", "draft", kind="draft_pinned", keys=keys)
    else:
        drafts[shot] = r.segment_node(endpoints[0], seg, "draft", "draft", kind="draft", keys=keys)
    t_draft = time.time() - t0
    charge_serial(budget, t_draft, len(endpoints), "the re-draft")

    try:
        res, shot_keys = _final_pass(r, endpoints, drafts, log, budget)
    finally:
        r.cache.flush()  # keep paid renders even when the final pass fails
    result = {"clips": [res.results[f"seg{s.index}"][1] for s in sb.segments],
              # The re-draft is a paid render too: a stages block without it understates the edit.
              "stages": {"draft": t_draft, "final": res.wall_seconds, "total": t_draft + res.wall_seconds},
              "gpus": len(endpoints), "timeline": [e.__dict__ for e in res.timeline], "renderer": r,
              "shot_keys": shot_keys, "draft_keys": [k for k, _ in drafts], "base_nodes": manifest["nodes"]}
    report = finish(result, workdir, "draft-parallel", usd_per_gpu_hour, crossfade, cold_start_seconds,
                    quote=quote, budget=budget)
    m = load(workdir / "film.json")
    m["edit"] = {"shot": shot, "from": manifest["id"], "film": report["film"], "cache": r.cache.summary(),
                 "stages": report["stages"],
                 "misses": [{"key": k, "kind": kind} for k, kind, hit in r.cache.events if not hit]}
    (workdir / "film.json").write_text(json.dumps(m, indent=1))
    return m
