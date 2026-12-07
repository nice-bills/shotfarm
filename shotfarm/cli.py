"""ShotFarm command line.

    python -m shotfarm render examples/storyboard.yaml --farm farm.yaml --strategy draft-parallel
    python -m shotfarm edit out/draft-parallel/film.json --shot 2 --prompt "..." --store store/
    python -m shotfarm check --farm farm.yaml
    python -m shotfarm seams out/a.mp4 out/b.mp4 ...
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from . import manifest, media
from .comfy import ComfyClient
from .storyboard import load
from .store import LocalStore, NullStore
from .strategies import STRATEGIES, Renderer, Templates, finish
from .workflow import load_template


def _farm(path: str) -> dict:
    cfg = yaml.safe_load(Path(path).read_text())
    if not cfg.get("endpoints"):
        sys.exit("farm config has no endpoints: add your Nosana service URLs")
    return cfg


def cmd_check(a):
    cfg = _farm(a.farm)
    # Catch a node image without the nodes our workflows need before paying for a run.
    needed = {n["class_type"] for p in cfg.get("templates", {}).values() if Path(p).exists()
              for n in load_template(p).values() if "class_type" in n}
    ok = 0
    for ep in cfg["endpoints"]:
        c = ComfyClient(ep, timeout=10)
        h = c.healthy()
        missing = c.missing_nodes(needed) if h else set()
        ok += h and not missing
        print(f"{'UP  ' if h else 'DOWN'} {ep}" + (f"  missing nodes: {sorted(missing)}" if missing else ""))
    print(f"{ok}/{len(cfg['endpoints'])} nodes healthy")


def cmd_render(a):
    cfg = _farm(a.farm)
    sb = load(a.storyboard)
    endpoints = cfg["endpoints"][: a.gpus] if a.gpus else cfg["endpoints"]
    work = Path(a.out) / a.strategy
    work.mkdir(parents=True, exist_ok=True)
    print(f"'{sb.title}': {len(sb.segments)} segments, {sb.total_seconds:.0f}s of film, "
          f"{len(endpoints)} GPU(s), strategy={a.strategy}")
    store = LocalStore(a.store) if a.store else NullStore()
    r = Renderer(sb, Templates(**cfg.get("templates", {})), work, store=store, model=cfg.get("model", ""))
    result = STRATEGIES[a.strategy](r, endpoints)
    rep = finish(result, work, a.strategy, float(cfg.get("usd_per_gpu_hour", 0.48)), a.crossfade,
                 float(cfg.get("cold_start_seconds", 240)))
    rep.pop("timeline")
    print(json.dumps(rep, indent=2))


def cmd_edit(a):
    cfg = _farm(a.farm)
    endpoints = cfg["endpoints"][: a.gpus] if a.gpus else cfg["endpoints"]
    old = manifest.load(a.film)
    work = Path(a.out)
    work.mkdir(parents=True, exist_ok=True)
    m = manifest.edit(old, a.shot, a.prompt, a.seed, store=LocalStore(a.store), templates=Templates(**cfg.get("templates", {})),
                      endpoints=endpoints, workdir=work, model=cfg.get("model", ""),
                      usd_per_gpu_hour=float(cfg.get("usd_per_gpu_hour", 0.48)), crossfade=a.crossfade,
                      cold_start_seconds=float(cfg.get("cold_start_seconds", 240)))
    print(json.dumps({"film_id": m["id"], "film": m["edit"]["film"], "cache": m["edit"]["cache"],
                      "misses": [x["kind"] for x in m["edit"]["misses"]]}, indent=2))


def cmd_seams(a):
    print(json.dumps(media.seam_report(a.clips), indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(prog="shotfarm", description="Parallel long-form AI video on Nosana GPUs")
    sub = p.add_subparsers(required=True)

    c = sub.add_parser("check", help="ping every node in the farm")
    c.add_argument("--farm", default="farm.yaml")
    c.set_defaults(fn=cmd_check)

    r = sub.add_parser("render", help="render a storyboard")
    r.add_argument("storyboard")
    r.add_argument("--farm", default="farm.yaml")
    r.add_argument("--strategy", choices=list(STRATEGIES), default="draft-parallel")
    r.add_argument("--gpus", type=int, default=0, help="use only the first N endpoints")
    r.add_argument("--crossfade", type=float, default=0.0, help="seconds of dissolve at each join (0 = hard cut)")
    r.add_argument("--out", default="out")
    r.add_argument("--store", help="directory that caches every rendered node; unchanged shots are reused")
    r.set_defaults(fn=cmd_render)

    e = sub.add_parser("edit", help="change one shot of a rendered film and re-render only what it touches")
    e.add_argument("film", help="film.json from a draft-parallel render")
    e.add_argument("--shot", type=int, required=True)
    e.add_argument("--prompt", required=True)
    e.add_argument("--seed", type=int)
    e.add_argument("--store", required=True, help="the store the film was rendered into")
    e.add_argument("--farm", default="farm.yaml")
    e.add_argument("--gpus", type=int, default=0)
    e.add_argument("--crossfade", type=float, default=0.0)
    e.add_argument("--out", default="out/edit")
    e.set_defaults(fn=cmd_edit)

    s = sub.add_parser("seams", help="measure join quality between consecutive clips")
    s.add_argument("clips", nargs="+")
    s.set_defaults(fn=cmd_seams)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
