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
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import media
from .budget import Budget
from .cache import Cache
from .comfy import ComfyClient, ComfyFatal
from .graph import template_hash
from .quote import NOSANA_NETWORK_FEE
from .scheduler import Job, RunResult, run_pool
from .storyboard import Segment, Storyboard, frames_for
from .store import Store
from .workflow import fill, load_template

GUIDE_FRAMES = 22  # H3 guide clips must be 5, 22, 39... frames; 22 is ~0.9 s of motion and sound
DRAFT_MEGAPIXELS = 0.3   # the animatic only has to fix motion and sound, not look finished
GRID = 32                # H3 wants multiples of 32; it is also how the drafts snap to the ratio


def draft_size(width: int, height: int, megapixels: float = DRAFT_MEGAPIXELS,
               step: int = GRID) -> tuple[int, int]:
    """Draft resolution for a storyboard size: the storyboard's ratio on the 32 grid, ~0.3 MP.

    A draft at another ratio would not line up with the film: H3 stretches the first frame
    to the model size but centre-crops last-frame and guide images, so a 16:9 animatic under
    a 5:3 film moves the framing at every join. So the draft keeps the ratio (within 1%:
    some ratios have no exact 32 multiple) and takes the 32-aligned pair closest to the
    target area. 1280x768 -> 640x384; portrait mirrors it.

    Whichever pair wins, the animatic's own ratio is what decides the framing, not its size.
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"storyboard size {width}x{height} is not positive")
    target = megapixels * 1_000_000
    aspect = width / height
    best, best_gap = (step, step), float("inf")
    near, near_err = (step, step), float("inf")
    w = step
    # 4x the target bounds the search: no ratio-matched pair that far out is ever closer.
    while w * w <= 4 * target:
        h = max(round(w / aspect / step) * step, step)
        err = abs(w / h - aspect) / aspect
        if err < near_err:
            near, near_err = (w, h), err
        gap = abs(w * h - target)
        if err <= 0.01 and gap < best_gap:
            best, best_gap = (w, h), gap
        w += step
    if best_gap < float("inf"):
        return best
    return near  # no 32-aligned pair within 1%: take the closest the grid allows


def final_frames(base: int) -> int:
    """Generated length of a guided final: the kept frames plus the guide frames H3 must produce.

    A guided segment generates base + 17 frames to stay on H3's 5 + 17k grid; the 22 guide
    frames are cut afterwards, so it keeps base - 5. Both come from GUIDE_FRAMES.
    """
    return base + GUIDE_FRAMES - 5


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
_RECIPE_VALUES = ("PROMPT", "SEED", "SECONDS", "FRAMES", "WIDTH", "HEIGHT", "DRAFT_WIDTH",
                  "DRAFT_HEIGHT", "AUDIO")
_ROLES = ("FIRST_FRAME", "LAST_FRAME", "GUIDE_CLIP")


def check_guide_clip(path: str | Path, fps: int = 24) -> None:
    """A guide is exactly GUIDE_FRAMES of video plus its sound, or the guided shot is wrong.

    AddGuide reads the clip's frames and audio separately; a 23-frame clip (a seconds-based
    cut of 0.9 s rounds up) or one without sound shifts every anchor after it, silently.
    """
    frames = media.frame_count(path, fps)
    if frames != GUIDE_FRAMES:
        raise ComfyFatal(f"guide clip {path} has {frames} video frames, not {GUIDE_FRAMES}")
    if not media.has_audio(path):
        raise ComfyFatal(f"guide clip {path} has no audio stream: the guided shot would lose its sound")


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
        dw, dh = draft_size(self.sb.width, self.sb.height)
        v = {"PROMPT": prompt, "SEED": seed, "SECONDS": seconds, "FRAMES": frames,
             "WIDTH": self.sb.width, "HEIGHT": self.sb.height,
             # The animatic must keep the film's ratio or the framing moves at every join.
             "DRAFT_WIDTH": dw, "DRAFT_HEIGHT": dh, "AUDIO": seg.audio if seg else ""}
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
            check_guide_clip(seg.guide_clip, self.sb.fps)  # before it costs a paid upload + sampling pass
            uploads["GUIDE_CLIP"] = seg.guide_clip
        roles = [k for k in _ROLES if k in uploads]
        keys = keys or {}
        parents = [keys.get(k) or f"path:{uploads[k]}" for k in roles]
        prompt = f"{seg.prompt} Audio: {seg.audio}".strip() if seg.audio else seg.prompt
        values = self._values(seg, prompt, seg.seed, seg.seconds)
        recipe = self._recipe(template, values, roles)

        def produce() -> Path:
            out = self._run(endpoint, template, dict(values), uploads, self.dir / tag / f"seg_{seg.index:03d}.mp4")
            # Frame count, not seconds: 22/24 s cut by time loses 23 frames.
            if "GUIDE_CLIP" not in uploads:
                return out
            # Keep what the model made under the guide too: it is the only way to see
            # whether the guide took.
            shutil.copyfile(out, out.with_suffix(".raw.mp4"))
            return media.trim_frames(out, GUIDE_FRAMES, self.sb.fps)

        return self.cache.node(kind or _KIND[template], recipe, parents, produce)

    def segment(self, endpoint: str, seg: Segment, template: str, tag: str) -> Path:
        return self.segment_node(endpoint, seg, template, tag)[1]


_LAST, _FIRST = {"op": "frame", "at": "last"}, {"op": "frame", "at": "first"}


def _require(res: RunResult, what: str) -> None:
    """Fail loudly, quoting the scheduler's stop reason so a budget stop is not read as a broken node."""
    if res.failed:
        raise RuntimeError(f"{what} failed: {res.failed}" + (f" ({res.stop_reason})" if res.stop_reason else ""))


def _keyframes_parallel(r: Renderer, endpoints: list[str], log, budget: Budget | None) -> RunResult:
    n = len(r.sb.keyframes)
    jobs = [Job(f"kf{i}", (lambda ep, i=i: r.keyframe_node(ep, i))) for i in range(n)]
    res = run_pool(jobs, endpoints, log=log, budget=budget)
    _require(res, "keyframes")
    return res


def _last_frame(r: Renderer, key: str, clip: Path, dest: Path) -> tuple[str, Path]:
    return r.cache.node("frame", _LAST, [key], lambda: media.extract_frame(clip, dest))


def sequential(r: Renderer, endpoints: list[str], log=print, budget: Budget | None = None) -> dict:
    ep = endpoints[0]
    t0 = time.time()
    # One job at a time on one node, but still through run_pool so the budget is charged.
    kf0 = run_pool([Job("kf0", lambda e: r.keyframe_node(e, 0))], [ep], log=log, budget=budget)
    _require(kf0, "keyframe 0")
    clips, keys, prev = [], [], None
    for seg in r.sb.segments:
        first = kf0.results["kf0"] if prev is None else _last_frame(
            r, prev[0], prev[1], r.dir / "seq_frames" / f"{seg.index}.png")
        seg.first_frame = str(first[1])
        res = run_pool([Job(f"seg{seg.index}", lambda e, s=seg, f=first: r.segment_node(
            e, s, "i2v", "sequential", keys={"FIRST_FRAME": f[0]}))], [ep], log=log, budget=budget)
        _require(res, f"segment {seg.index}")
        prev = res.results[f"seg{seg.index}"]
        keys.append(prev[0])
        clips.append(prev[1])
        log(f"[seq] segment {seg.index} done at {time.time() - t0:.1f}s")
    return {"clips": clips, "stages": {"total": time.time() - t0}, "gpus": 1, "renderer": r, "shot_keys": keys}


def parallel_keyframes(r: Renderer, endpoints: list[str], log=print, budget: Budget | None = None) -> dict:
    t0 = time.time()
    kf = _keyframes_parallel(r, endpoints, log, budget)
    t_kf = time.time() - t0
    for seg in r.sb.segments:
        seg.first_frame = str(kf.results[f"kf{seg.index}"][1])
        seg.last_frame = str(kf.results[f"kf{seg.index + 1}"][1])
    jobs = [Job(f"seg{s.index}", (lambda ep, s=s: r.segment_node(
        ep, s, "fl2v", "parallel", keys={"FIRST_FRAME": kf.results[f"kf{s.index}"][0],
                                         "LAST_FRAME": kf.results[f"kf{s.index + 1}"][0]}))) for s in r.sb.segments]
    res = run_pool(jobs, endpoints, log=log, budget=budget)
    _require(res, "segments")
    return {"clips": [res.results[f"seg{s.index}"][1] for s in r.sb.segments],
            "stages": {"keyframes": t_kf, "segments": res.wall_seconds, "total": time.time() - t0},
            "gpus": len(endpoints), "timeline": [e.__dict__ for e in kf.timeline + res.timeline],
            "renderer": r, "shot_keys": [res.results[f"seg{s.index}"][0] for s in r.sb.segments]}


def charge_serial(budget: Budget | None, seconds: float, gpus: int, what: str) -> None:
    """Book serial work outside run_pool. Every rented node bills while one of them drafts, so the
    wall time is charged once per GPU; past the cap the run stops before the next paid step."""
    if budget is None:
        return
    budget.book(seconds * gpus)
    if budget.exhausted:
        raise RuntimeError(f"budget cap ${budget.max_usd:.2f} reached during {what}")


def _animatic_drafts(r: Renderer, ep: str, budget: Budget | None = None, gpus: int = 1) -> list[tuple[str, Path]]:
    """Cheap sequential pass that fixes motion + sound for the whole film."""
    t = time.time()
    kf0 = r.keyframe_node(ep, 0)
    charge_serial(budget, time.time() - t, gpus, "the first keyframe")
    drafts: list[tuple[str, Path]] = []
    for seg in r.sb.segments:
        t = time.time()
        first = kf0 if not drafts else _last_frame(r, *drafts[-1], r.dir / "draft_frames" / f"{seg.index}.png")
        seg.first_frame = str(first[1])
        drafts.append(r.segment_node(ep, seg, "draft", "draft", kind="draft", keys={"FIRST_FRAME": first[0]}))
        charge_serial(budget, time.time() - t, gpus, f"draft {seg.index}")
    return drafts


def _final_pass(r: Renderer, endpoints: list[str], drafts: list[tuple[str, Path]], log,
                budget: Budget | None = None) -> tuple[RunResult, list[str]]:
    """Slice anchors out of the drafts, then render every segment at once.

    A guided segment generates base + 17 frames to stay on H3's grid and keeps base - 5 once the
    22 guide frames are cut, so the anchor windows are computed on that shorter timeline and drift
    5 frames earlier per join. Each window is cut from just the drafts it overlaps, so an anchor
    depends only on those drafts: editing one draft leaves the rest alone. Windows and pins are
    frame indices, so nothing here can round a 22-frame guide into 23.
    """
    fps = r.sb.fps
    nominal = [frames_for(seg.seconds, fps) for seg in r.sb.segments]
    real = [media.frame_count(clip, fps) for _, clip in drafts]
    for i, (want, got) in enumerate(zip(nominal, real)):
        # Timings below come from nominal frames; a draft that really is another length would pin
        # at a clamped frame while the next guide still starts at the nominal time. Say so.
        if abs(got - want) > 1:
            log(f"[warn] draft {i} is {got} frames, not the nominal {want}: the join after it may jump")
    starts, end = [], 0
    for n in nominal:
        starts.append(end)
        end += n
    spans = [(s, s + n) for s, n in zip(starts, nominal)]

    def point(at: int) -> tuple[int, int]:
        """Which draft a frame of the animatic timeline sits in, and its index inside that draft."""
        j = next((j for j, (a, b) in enumerate(spans) if a <= at < b), len(spans) - 1)
        return j, at - spans[j][0]

    def frame_node(kind: str, at: int, dest: Path) -> tuple[str, Path]:
        j, local = point(at)
        local = min(local, max(real[j] - 1, 0))   # a short draft clamps here; the warning above explains it
        return r.cache.node(kind, {"op": "frame_at", "frame": local}, [drafts[j][0]],
                            lambda: media.extract_frame_at(drafts[j][1], local, dest))

    def guide_node(end: int, i: int) -> tuple[str, Path]:
        start = end - GUIDE_FRAMES
        wins = [(j, max(start, a) - a, min(end, b) - max(start, a)) for j, (a, b) in enumerate(spans)
                if min(end, b) - max(start, a) > 0]
        dest = r.dir / "anchors" / f"{i}_guide.mp4"

        def produce() -> Path:
            pieces = []
            for n, (j, ls, dur) in enumerate(wins):
                ls = min(ls, max(real[j] - dur, 0))
                # Upscaled to the final's size: a 640x384 guide in a 1280x768 shot was ignored
                # on the first real run (docs/nosana-first-run.md, run 4).
                pieces.append(media.cut_frames(drafts[j][1], dest if len(wins) == 1 else dest.with_suffix(f".{n}.mp4"),
                                               ls, dur, fps, size=(r.sb.width, r.sb.height)))
            return pieces[0] if len(pieces) == 1 else media.stitch(pieces, dest)

        return r.cache.node("anchor_guide",
                            {"op": "cut_frames", "fps": fps, "size": [r.sb.width, r.sb.height], "windows": [[ls, d] for _, ls, d in wins]},
                            [drafts[j][0] for j, _, _ in wins], produce)

    keys: dict[int, dict[str, str]] = {}
    t = 0
    for seg in r.sb.segments:
        base = nominal[seg.index]
        if seg.index == 0:
            seg.frames, kept = base, base
            fk, fp = frame_node("frame", 0, r.dir / "anchors" / "0_first.png")
            seg.first_frame, seg.guide_clip, keys[0] = str(fp), None, {"FIRST_FRAME": fk}
        else:
            seg.frames, kept = final_frames(base), base - 5
            gk, gp = guide_node(t, seg.index)
            seg.first_frame, seg.guide_clip, keys[seg.index] = None, str(gp), {"GUIDE_CLIP": gk}
        t += kept
        lk, lp = frame_node("anchor_last", t - 1, r.dir / "anchors" / f"{seg.index}_last.png")
        seg.last_frame = str(lp)
        keys[seg.index]["LAST_FRAME"] = lk

    # Segment 0 has nothing before it to be guided by.
    jobs = [Job(f"seg{s.index}", (lambda ep, s=s: r.segment_node(
        ep, s, "final" if s.guide_clip else "fl2v", "final", kind="final", keys=keys[s.index]))) for s in r.sb.segments]
    res = run_pool(jobs, endpoints, log=log, budget=budget)
    _require(res, "segments")
    return res, [res.results[f"seg{s.index}"][0] for s in r.sb.segments]


def draft_then_parallel(r: Renderer, endpoints: list[str], log=print, budget: Budget | None = None) -> dict:
    t0 = time.time()
    drafts = _animatic_drafts(r, endpoints[0], budget, len(endpoints))
    t_draft = time.time() - t0
    res, shot_keys = _final_pass(r, endpoints, drafts, log, budget)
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
           cold_start_seconds: float = 240, *, quote: dict | None = None,
           budget: Budget | None = None) -> dict:
    film = media.stitch(result["clips"], workdir / f"{name}.mp4", crossfade=crossfade)
    total = result["stages"]["total"]
    report = {
        "strategy": name,
        "gpus": result["gpus"],
        "film": str(film),
        "film_seconds": round(media.duration(film), 2),
        "wall_seconds": round(total, 1),
        "stages": {k: round(v, 1) for k, v in result["stages"].items()},
        # Nodes bill from cold start, and Nosana adds a 10% network fee on top of the job price.
        "est_cost_usd": round((total + cold_start_seconds) / 3600 * result["gpus"] * usd_per_gpu_hour
                              * (1 + NOSANA_NETWORK_FEE), 4),
        "seams": media.seam_report(result["clips"]),
        "timeline": result.get("timeline", []),
    }
    if quote:
        report["quote"] = quote
    if budget is not None:
        report["budget"] = budget.as_dict()
    if "renderer" in result:
        from . import manifest  # late: manifest imports this module for edit()
        cache = result["renderer"].cache
        cache.flush()  # the manifest needs every upload's ref before it is written
        if cache.upload_errors:
            print(f"[warn] {len(cache.upload_errors)} node(s) rendered but not stored: "
                  "their refs are missing from the manifest (see cache.upload_failures)")
        m = manifest.record(result, workdir, name)
        report.update(film_id=m["id"], cache=cache.summary())
        if m.get("store_error"):
            report["film_store_error"] = m["store_error"]
    (workdir / f"{name}.report.json").write_text(json.dumps(report, indent=2, default=str))
    return report
