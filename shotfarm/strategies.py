"""Three ways to render a long film with a 15-second model.

sequential          Baseline / prior art. Each segment starts from the last
                    frame of the previous one. Seams are good, but it is
                    inherently serial: N segments = N x render time, on one GPU.

parallel_keyframes  Render every keyframe image first (in parallel), then render
                    every segment pinned between keyframe i and i+1 (in parallel).
                    Wall-clock ~= one segment. Known weakness: each segment starts
                    from zero velocity, so motion can stall at the joins.

draft_then_parallel ShotFarm's method. A cheap low-res, low-step sequential
                    *animatic* fixes motion and sound for the whole film. Then
                    the expensive final pass renders every segment in parallel.
                    Each one starts from a 22-frame clip of the animatic just
                    before its join, guiding motion and sound, and ends pinned
                    to the animatic's frame at the next join. The guide frames
                    are cut off afterwards. This is how film render farms work:
                    animatic first, final frames in parallel.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import media
from .cache import Cache
from .comfy import ComfyClient
from .graph import r4, template_hash
from .scheduler import Job, RunResult, run_pool
from .storyboard import Segment, Storyboard, frames_for
from .store import Store
from .workflow import fill, load_template

GUIDE_FRAMES = 22  # H3 guide clips must be 5, 22, 39... frames; 22 is ~0.9 s of motion and sound


@dataclass
class Templates:
    image: str | None = None    # text -> keyframe image
    i2v: str | None = None      # first frame -> video   (sequential)
    fl2v: str | None = None     # first + last frame -> video (parallel)
    draft: str | None = None    # cheap i2v for the animatic
    final: str | None = None    # guide clip + last frame -> video
    draft_pinned: str | None = None  # draft pinned at both ends, for edits; falls back to fl2v

    def get(self, name: str) -> dict:
        path = getattr(self, name) or (self.fl2v if name == "draft_pinned" else None)
        if not path:
            raise ValueError(f"farm config is missing the '{name}' workflow template")
        return load_template(path)


_KIND = {"i2v": "seq", "fl2v": "fl2v", "draft": "draft", "draft_pinned": "draft_pinned", "final": "final"}
_RECIPE_VALUES = ("PROMPT", "SEED", "SECONDS", "FRAMES", "WIDTH", "HEIGHT", "AUDIO")
_ROLES = ("FIRST_FRAME", "LAST_FRAME", "GUIDE_CLIP")


class Renderer:
    """Turns one unit of work into one ComfyUI job on a given endpoint, through the cache."""

    def __init__(self, sb: Storyboard, templates: Templates, workdir: Path,
                 client_factory: Callable[[str], ComfyClient] = ComfyClient,
                 store: Store | None = None, model: str = ""):
        self.sb, self.t, self.dir = sb, templates, workdir
        self.client = client_factory
        self.model = model
        self.cache = Cache(store, workdir)
        self._thash: dict[str, str] = {}

    def _values(self, seg: Segment | None, prompt: str, seed: int, seconds: float = 5, **files) -> dict:
        frames = seg.frames if seg and seg.frames else frames_for(seconds, self.sb.fps)
        v = {"PROMPT": prompt, "SEED": seed, "SECONDS": seconds, "FRAMES": frames,
             "WIDTH": self.sb.width, "HEIGHT": self.sb.height, "AUDIO": seg.audio if seg else ""}
        v.update(files)
        return v

    def _recipe(self, template: str, values: dict, roles: list[str]) -> dict:
        """Everything that shapes the output except uploaded files, which enter as parent keys."""
        if template not in self._thash:
            self._thash[template] = template_hash(self.t.get(template))
        return {"template": self._thash[template], **{k: values[k] for k in _RECIPE_VALUES},
                "fps": self.sb.fps, "guide_frames": GUIDE_FRAMES, "model": self.model, "inputs": roles}

    def _run(self, endpoint: str, template: str, values: dict, uploads: dict, dest: Path) -> Path:
        c = self.client(endpoint)
        for key, path in uploads.items():
            values[key] = c.upload(path)
        wf = fill(self.t.get(template), values)
        outputs = c.wait(c.queue(wf))
        return c.download_first(outputs, dest)

    def keyframe_node(self, endpoint: str, i: int) -> tuple[str, Path]:
        dest = self.dir / "keyframes" / f"kf_{i:03d}.png"
        values = self._values(None, self.sb.keyframes[i], 1000 + i)

        def produce() -> Path:
            out = self._run(endpoint, "image", dict(values), {}, dest)
            # Nosana's H3 template has no image model, so "image" may be a 5-frame T2VA clip.
            return out if out.suffix == dest.suffix else media.extract_frame(out, dest, "first")

        return self.cache.node("keyframe", self._recipe("image", values, []), [], produce)

    def keyframe(self, endpoint: str, i: int) -> Path:
        return self.keyframe_node(endpoint, i)[1]

    def segment_node(self, endpoint: str, seg: Segment, template: str, tag: str,
                     kind: str | None = None, keys: dict[str, str] | None = None) -> tuple[str, Path]:
        """keys maps each uploaded role (FIRST_FRAME...) to the node key of that file."""
        uploads = {}
        if seg.first_frame:
            uploads["FIRST_FRAME"] = seg.first_frame
        if seg.last_frame and template in ("fl2v", "final", "draft_pinned"):
            uploads["LAST_FRAME"] = seg.last_frame
        if seg.guide_clip and template == "final":
            uploads["GUIDE_CLIP"] = seg.guide_clip
        roles = [k for k in _ROLES if k in uploads]
        keys = keys or {}
        parents = [keys.get(k) or f"path:{uploads[k]}" for k in roles]
        prompt = f"{seg.prompt} Audio: {seg.audio}".strip() if seg.audio else seg.prompt
        values = self._values(seg, prompt, seg.seed, seg.seconds)
        recipe = self._recipe(template, values, roles)

        def produce() -> Path:
            out = self._run(endpoint, template, dict(values), uploads, self.dir / tag / f"seg_{seg.index:03d}.mp4")
            return media.trim_head(out, GUIDE_FRAMES / self.sb.fps) if "GUIDE_CLIP" in uploads else out

        return self.cache.node(kind or _KIND[template], recipe, parents, produce)

    def segment(self, endpoint: str, seg: Segment, template: str, tag: str) -> Path:
        return self.segment_node(endpoint, seg, template, tag)[1]


_LAST, _FIRST = {"op": "frame", "at": "last"}, {"op": "frame", "at": "first"}


def _keyframes_parallel(r: Renderer, endpoints: list[str], log) -> RunResult:
    n = len(r.sb.keyframes)
    jobs = [Job(f"kf{i}", (lambda ep, i=i: r.keyframe_node(ep, i))) for i in range(n)]
    res = run_pool(jobs, endpoints, log=log)
    if res.failed:
        raise RuntimeError(f"keyframes failed: {res.failed}")
    return res


def _last_frame(r: Renderer, key: str, clip: Path, dest: Path) -> tuple[str, Path]:
    return r.cache.node("frame", _LAST, [key], lambda: media.extract_frame(clip, dest))


def sequential(r: Renderer, endpoints: list[str], log=print) -> dict:
    ep = endpoints[0]
    t0 = time.time()
    kf0 = r.keyframe_node(ep, 0)
    clips, keys, prev = [], [], None
    for seg in r.sb.segments:
        first = kf0 if prev is None else _last_frame(r, prev[0], prev[1], r.dir / "seq_frames" / f"{seg.index}.png")
        seg.first_frame = str(first[1])
        prev = r.segment_node(ep, seg, "i2v", "sequential", keys={"FIRST_FRAME": first[0]})
        keys.append(prev[0])
        clips.append(prev[1])
        log(f"[seq] segment {seg.index} done at {time.time() - t0:.1f}s")
    return {"clips": clips, "stages": {"total": time.time() - t0}, "gpus": 1, "renderer": r, "shot_keys": keys}


def parallel_keyframes(r: Renderer, endpoints: list[str], log=print) -> dict:
    t0 = time.time()
    kf = _keyframes_parallel(r, endpoints, log)
    t_kf = time.time() - t0
    for seg in r.sb.segments:
        seg.first_frame = str(kf.results[f"kf{seg.index}"][1])
        seg.last_frame = str(kf.results[f"kf{seg.index + 1}"][1])
    jobs = [Job(f"seg{s.index}", (lambda ep, s=s: r.segment_node(
        ep, s, "fl2v", "parallel", keys={"FIRST_FRAME": kf.results[f"kf{s.index}"][0],
                                         "LAST_FRAME": kf.results[f"kf{s.index + 1}"][0]}))) for s in r.sb.segments]
    res = run_pool(jobs, endpoints, log=log)
    if res.failed:
        raise RuntimeError(f"segments failed: {res.failed}")
    return {"clips": [res.results[f"seg{s.index}"][1] for s in r.sb.segments],
            "stages": {"keyframes": t_kf, "segments": res.wall_seconds, "total": time.time() - t0},
            "gpus": len(endpoints), "timeline": [e.__dict__ for e in kf.timeline + res.timeline],
            "renderer": r, "shot_keys": [res.results[f"seg{s.index}"][0] for s in r.sb.segments]}


def _animatic_drafts(r: Renderer, ep: str) -> list[tuple[str, Path]]:
    """Cheap sequential pass that fixes motion + sound for the whole film."""
    kf0 = r.keyframe_node(ep, 0)
    drafts: list[tuple[str, Path]] = []
    for seg in r.sb.segments:
        first = kf0 if not drafts else _last_frame(r, *drafts[-1], r.dir / "draft_frames" / f"{seg.index}.png")
        seg.first_frame = str(first[1])
        drafts.append(r.segment_node(ep, seg, "draft", "draft", kind="draft", keys={"FIRST_FRAME": first[0]}))
    return drafts


def _final_pass(r: Renderer, endpoints: list[str], drafts: list[tuple[str, Path]], log) -> tuple[RunResult, list[str]]:
    """Slice anchors out of the drafts, then render every segment at once.

    A guided segment generates base + 17 frames to stay on H3's grid and keeps base - 5 once the
    guide is cut, so the anchor windows drift 5 frames earlier per join. Each window is computed
    on the drafts' nominal timeline (from frame counts, no ffprobe) and cut from just the drafts
    it overlaps, so an anchor depends only on those drafts: editing one draft leaves the rest alone.
    """
    fps = r.sb.fps
    guide_s = GUIDE_FRAMES / fps
    spans, t0 = [], 0.0
    for seg in r.sb.segments:
        spans.append((t0, t0 + frames_for(seg.seconds, fps) / fps))
        t0 = spans[-1][1]

    def point(at: float) -> tuple[int, float]:
        j = next((j for j, (a, b) in enumerate(spans) if a <= at < b), len(spans) - 1)
        return j, r4(at - spans[j][0])

    def frame_node(kind: str, at: float, dest: Path) -> tuple[str, Path]:
        j, local = point(at)
        return r.cache.node(kind, {"op": "frame_at", "t": local}, [drafts[j][0]], lambda: media.extract_frame_at(
            drafts[j][1], min(local, max(media.duration(drafts[j][1]) - 1 / fps, 0)), dest))  # clamp: real drafts may run short

    def guide_node(start: float, i: int) -> tuple[str, Path]:
        end = start + guide_s
        wins = [(j, r4(max(start, a) - a), r4(min(end, b) - max(start, a))) for j, (a, b) in enumerate(spans)
                if min(end, b) - max(start, a) > 1e-6]
        dest = r.dir / "anchors" / f"{i}_guide.mp4"

        def produce() -> Path:
            pieces = []
            for n, (j, ls, dur) in enumerate(wins):
                ls = min(ls, max(media.duration(drafts[j][1]) - dur, 0))
                pieces.append(media.cut(drafts[j][1], dest if len(wins) == 1 else dest.with_suffix(f".{n}.mp4"), ls, dur))
            return pieces[0] if len(pieces) == 1 else media.stitch(pieces, dest)

        return r.cache.node("anchor_guide", {"op": "cut", "windows": [[ls, d] for _, ls, d in wins]},
                            [drafts[j][0] for j, _, _ in wins], produce)

    keys: dict[int, dict[str, str]] = {}
    t = 0.0
    for seg in r.sb.segments:
        base = frames_for(seg.seconds, fps)
        if seg.index == 0:
            seg.frames, kept = base, base
            fk, fp = frame_node("frame", 0.0, r.dir / "anchors" / "0_first.png")
            seg.first_frame, seg.guide_clip, keys[0] = str(fp), None, {"FIRST_FRAME": fk}
        else:
            seg.frames, kept = base + 17, base - 5
            gk, gp = guide_node(t - guide_s, seg.index)
            seg.first_frame, seg.guide_clip, keys[seg.index] = None, str(gp), {"GUIDE_CLIP": gk}
        t += kept / fps
        lk, lp = frame_node("anchor_last", t - 1 / fps, r.dir / "anchors" / f"{seg.index}_last.png")
        seg.last_frame = str(lp)
        keys[seg.index]["LAST_FRAME"] = lk

    # Segment 0 has nothing before it to be guided by.
    jobs = [Job(f"seg{s.index}", (lambda ep, s=s: r.segment_node(
        ep, s, "final" if s.guide_clip else "fl2v", "final", kind="final", keys=keys[s.index]))) for s in r.sb.segments]
    res = run_pool(jobs, endpoints, log=log)
    if res.failed:
        raise RuntimeError(f"segments failed: {res.failed}")
    return res, [res.results[f"seg{s.index}"][0] for s in r.sb.segments]


def draft_then_parallel(r: Renderer, endpoints: list[str], log=print) -> dict:
    t0 = time.time()
    drafts = _animatic_drafts(r, endpoints[0])
    t_draft = time.time() - t0
    res, shot_keys = _final_pass(r, endpoints, drafts, log)
    return {"clips": [res.results[f"seg{s.index}"][1] for s in r.sb.segments],
            "stages": {"draft": t_draft, "final": res.wall_seconds, "total": time.time() - t0},
            "gpus": len(endpoints), "timeline": [e.__dict__ for e in res.timeline],
            "renderer": r, "shot_keys": shot_keys, "draft_keys": [k for k, _ in drafts]}


STRATEGIES = {
    "sequential": sequential,
    "parallel": parallel_keyframes,
    "draft-parallel": draft_then_parallel,
}


def finish(result: dict, workdir: Path, name: str, usd_per_gpu_hour: float, crossfade: float,
           cold_start_seconds: float = 240) -> dict:
    film = media.stitch(result["clips"], workdir / f"{name}.mp4", crossfade=crossfade)
    total = result["stages"]["total"]
    report = {
        "strategy": name,
        "gpus": result["gpus"],
        "film": str(film),
        "film_seconds": round(media.duration(film), 2),
        "wall_seconds": round(total, 1),
        "stages": {k: round(v, 1) for k, v in result["stages"].items()},
        # Nodes bill from cold start, so more GPUs cost more than their render time.
        "est_cost_usd": round((total + cold_start_seconds) / 3600 * result["gpus"] * usd_per_gpu_hour, 4),
        "seams": media.seam_report(result["clips"]),
        "timeline": result.get("timeline", []),
    }
    if "renderer" in result:
        from . import manifest  # late: manifest imports this module for edit()
        m = manifest.record(result, workdir, name)
        report.update(film_id=m["id"], cache=result["renderer"].cache.summary())
    (workdir / f"{name}.report.json").write_text(json.dumps(report, indent=2, default=str))
    return report
