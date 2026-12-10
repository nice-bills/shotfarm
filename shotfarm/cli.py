"""ShotFarm command line.

    python -m shotfarm render examples/storyboard.yaml --farm farm.yaml --strategy draft-parallel
    python -m shotfarm edit out/draft-parallel/film.json --shot 2 --prompt "..." --store store/
    python -m shotfarm check --farm farm.yaml
    python -m shotfarm quote examples/storyboard.yaml --gpus 8 --deadline 900 --max-usd 1.00
    python -m shotfarm seams out/a.mp4 out/b.mp4 ...
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import yaml

from . import manifest, media
from .budget import Budget, BudgetExceeded
from .comfy import ComfyClient
from .quote import NOSANA_NETWORK_FEE, quote, recommend_gpus
from .store import LocalStore, NullStore, Store
from .storyboard import load
from .strategies import STRATEGIES, Renderer, Templates, finish
from .workflow import load_template


def _farm(path: str) -> dict:
    cfg = _farm_opt(path)
    if not cfg.get("endpoints"):
        sys.exit("farm config has no endpoints: add your Nosana service URLs")
    return cfg


def _farm_opt(path: str) -> dict:
    """The farm config when there is one: a quote or a cap still works without endpoints."""
    p = Path(path)
    return (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}


def _store_spec(spec: str | None) -> tuple[str, str]:
    """Split --store into (kind, where): 'arweave:<gateway>' or a plain directory."""
    if spec and spec.startswith("arweave:"):
        gateway = spec.split(":", 1)[1].strip()
        if not gateway:
            sys.exit("--store arweave:<gateway> needs a gateway, e.g. arweave:http://localhost:1984")
        return "arweave", gateway
    return "local", (spec or "")


def _store(spec: str | None, owner: str | None = None) -> Store:
    """Local directory, Arweave gateway, or no store at all.

    Arweave needs our address as well as the wallet: the cache lookup is filtered by
    owner, so a stranger who uploads under one of our public keys cannot poison it.
    """
    kind, where = _store_spec(spec)
    if kind == "local":
        return LocalStore(where) if where else NullStore()
    owner = owner or os.environ.get("SHOTFARM_ARWEAVE_OWNER")
    if not owner:
        sys.exit("--store arweave: needs --owner <arweave address> (or SHOTFARM_ARWEAVE_OWNER): "
                 "without it the cache cannot tell our uploads from anyone else's")
    from .arweave_store import ArweaveStore

    return ArweaveStore(where, owner=owner)


def _budget(cfg: dict, gpus: int) -> Budget | None:
    """farm.yaml's max_usd as a hard cap, with every rented node's boot charged up front."""
    max_usd = cfg.get("max_usd")
    if max_usd is None:
        return None
    # The cap counts Nosana's 10% network fee, so it limits what is actually paid.
    usd = float(cfg.get("usd_per_gpu_hour", 0.48)) * (1 + NOSANA_NETWORK_FEE)
    budget = Budget(float(max_usd), usd, float(cfg.get("cold_start_seconds", 240)))
    try:
        for _ in range(gpus):
            budget.charge_boot()
    except BudgetExceeded as e:
        sys.exit(f"{e}: the GPU boots alone cost more than max_usd, so nothing was rendered")
    return budget


def _run_quote(cfg: dict, segments: int, gpus: int, base_url: str) -> dict:
    """Price this run, MEXC spot included; it goes into the report so a cost read
    weeks later can still be converted at the rate we actually faced."""
    return quote(segments, gpus=gpus,
                 usd_per_gpu_hour=float(cfg.get("usd_per_gpu_hour", 0.48)),
                 cold_start_seconds=float(cfg.get("cold_start_seconds", 240)),
                 render_seconds_per_segment=float(cfg.get("render_seconds_per_segment", 120)),
                 # Without a draft estimate the quote has no draft-parallel plan to check the cap against.
                 draft_seconds_per_segment=float(cfg.get("draft_seconds_per_segment", 30)),
                 base_url=base_url)


def _check_cap(budget: Budget | None, priced: dict, strategy: str, gpus: int) -> None:
    """Refuse the run when the quote itself is already over the cap: a render we cannot pay for."""
    if budget is None:
        return
    plan = priced["strategies"][strategy]["usd"]
    if plan > budget.max_usd:
        sys.exit(f"{strategy} on {gpus} GPU(s) is quoted at ${plan:.4f}, over max_usd "
                 f"${budget.max_usd:.2f}: raise the cap or render fewer shots")


# Nodes the draft-then-parallel method needs even before real workflows are exported.
# farm.yaml `required_nodes` replaces this list.
METHOD_NODES = ["MiniMaxH3ImageToVideo", "MiniMaxH3AddGuide"]

#: /system_stats is a tiny reply: a proxy that stalls is DOWN, not slow.
CHECK_HEALTH_TIMEOUT = 10.0
#: /object_info is several MB of JSON on a loaded node; give it time.
CHECK_INFO_TIMEOUT = 60.0
CHECK_POLL_SECONDS = 10.0


def _template_nodes(templates: dict) -> tuple[set[str], list[str]]:
    """Node class_types the templates use, and every template path that is broken.

    A path in farm.yaml that is not there is a *check failure*, not a warning:
    render would die on its first job, after the GPUs were already paid for.
    """
    needed: set[str] = set()
    problems: list[str] = []
    for name, path in (templates or {}).items():
        p = Path(str(path))
        if not p.is_file():
            problems.append(f"missing template {name!r}: {path}")
            continue
        try:
            needed |= {n["class_type"] for n in load_template(str(p)).values() if "class_type" in n}
        except (ValueError, KeyError, OSError) as e:
            problems.append(f"unreadable template {name!r}: {path} ({e})")
    return needed, problems


def _probe(ep: str, needed: set[str], save: str | None) -> tuple[bool, set[str], str]:
    """Ask one node what it is and what it has.

    Returns (up, missing_nodes, why_down). An empty ``why_down`` with ``up`` false
    means "still starting": the node is polled again next round.
    """
    probe = ComfyClient(ep, timeout=CHECK_HEALTH_TIMEOUT)
    # A Nosana node reports "online" while it still downloads models and its
    # proxy answers 503, so wait for ComfyUI itself.
    if not probe.healthy():
        return False, set(), ""
    client = ComfyClient(ep, timeout=CHECK_INFO_TIMEOUT)
    try:
        info = json.loads(client._get("/object_info"))
    except Exception as e:  # a node that cannot list its nodes is DOWN, not a traceback
        return False, set(), f"/object_info failed: {e}"
    missing = needed - info.keys()
    if save:
        out = Path(save)
        out.mkdir(parents=True, exist_ok=True)
        host = ep.split("//", 1)[-1].split(".", 1)[0].split(":", 1)[0]
        (out / f"object_info-{host}.json").write_text(json.dumps(info, indent=1))
        try:
            (out / f"system_stats-{host}.json").write_bytes(client._get("/system_stats"))
        except Exception as e:
            return False, missing, f"/system_stats failed: {e}"
    return True, missing, ""


def cmd_check(a):
    cfg = _farm(a.farm)
    templates = cfg.get("templates") or {}
    warnings = [] if templates else ["no templates configured: render will fail"]
    needed, problems = _template_nodes(templates)
    # Catch a node image without the nodes our workflows need before paying for a run.
    needed |= set(cfg.get("required_nodes", METHOD_NODES))

    endpoints = list(cfg["endpoints"])
    # One deadline for the whole farm: N slow nodes must not mean N x --wait-min.
    deadline = time.monotonic() + a.wait_min * 60
    results: dict[str, tuple[bool, set[str], str]] = {}
    pending = list(endpoints)
    while True:
        for ep in list(pending):
            up, missing, why = _probe(ep, needed, a.save)
            if up or why:
                results[ep] = (up, missing, why)
                pending.remove(ep)
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(min(CHECK_POLL_SECONDS, max(0.0, deadline - time.monotonic())))

    for w in warnings:
        print(w)
    for p in problems:
        print(f"problem: {p}")
    ok = 0
    for ep in endpoints:
        up, missing, why = results.get(
            ep, (False, set(), f"still not answering after {a.wait_min:g} min"))
        ok += up and not missing
        line = f"{'UP  ' if up else 'DOWN'} {ep}"
        if missing:
            line += f"  missing nodes: {sorted(missing)}"
        if why and not missing:
            line += f"  {why}"
        print(line)
    print(f"{ok}/{len(endpoints)} nodes healthy")
    if problems:
        print(f"{len(problems)} template path(s) broken: render will fail until they are fixed")
    return 1 if problems or warnings or ok != len(endpoints) else 0


def cmd_render(a):
    cfg = _farm(a.farm)
    sb = load(a.storyboard)
    endpoints = cfg["endpoints"][: a.gpus] if a.gpus else cfg["endpoints"]
    work = Path(a.out) / a.strategy
    work.mkdir(parents=True, exist_ok=True)
    print(f"'{sb.title}': {len(sb.segments)} segments, {sb.total_seconds:.0f}s of film, "
          f"{len(endpoints)} GPU(s), strategy={a.strategy}")
    priced = _run_quote(cfg, len(sb.segments), len(endpoints), base_url=a.base_url)
    budget = _budget(cfg, len(endpoints))
    _check_cap(budget, priced, a.strategy, len(endpoints))
    r = Renderer(sb, Templates(**cfg.get("templates", {})), work,
                 store=_store(a.store, a.owner), model=cfg.get("model", ""))
    try:
        result = STRATEGIES[a.strategy](r, endpoints, budget=budget)
    finally:
        r.cache.flush()  # a failed run must not throw away shots it already paid to render
    rep = finish(result, work, a.strategy, float(cfg.get("usd_per_gpu_hour", 0.48)), a.crossfade,
                 float(cfg.get("cold_start_seconds", 240)), quote=priced, budget=budget)
    rep.pop("timeline")
    print(json.dumps(rep, indent=2))


def cmd_edit(a):
    cfg = _farm(a.farm)
    endpoints = cfg["endpoints"][: a.gpus] if a.gpus else cfg["endpoints"]
    old = manifest.load(a.film)
    work = Path(a.out)
    work.mkdir(parents=True, exist_ok=True)
    priced = _run_quote(cfg, len(old["storyboard"]["segments"]), len(endpoints), base_url=a.base_url)
    budget = _budget(cfg, len(endpoints))
    _check_cap(budget, priced, "draft-parallel", len(endpoints))
    m = manifest.edit(old, a.shot, a.prompt, a.seed, store=_store(a.store, a.owner),
                      templates=Templates(**cfg.get("templates", {})), endpoints=endpoints, workdir=work,
                      model=cfg.get("model", ""), usd_per_gpu_hour=float(cfg.get("usd_per_gpu_hour", 0.48)),
                      crossfade=a.crossfade, cold_start_seconds=float(cfg.get("cold_start_seconds", 240)),
                      budget=budget, quote=priced)
    print(json.dumps({"film_id": m["id"], "film": m["edit"]["film"], "cache": m["edit"]["cache"],
                      "stages": m["edit"]["stages"],
                      "misses": [x["kind"] for x in m["edit"]["misses"]]}, indent=2))


def cmd_quote(a):
    sb = load(a.storyboard)
    cfg = _farm_opt(a.farm)
    usd = float(cfg.get("usd_per_gpu_hour", 0.48))
    cold = float(a.cold_start if a.cold_start is not None else cfg.get("cold_start_seconds", 240))
    if a.gpus < 1:
        sys.exit("--gpus must be at least 1")
    opts = {"render_seconds_per_segment": a.render_seconds, "cold_start_seconds": cold,
            "usd_per_gpu_hour": usd, "draft_seconds_per_segment": a.draft_seconds, "base_url": a.base_url}
    n = len(sb.segments)
    if a.deadline is None and a.max_usd is None:
        print(json.dumps(quote(n, gpus=a.gpus, **opts), indent=2))
        return
    if a.deadline is None or a.max_usd is None:
        sys.exit("--deadline and --max-usd go together: one alone cannot pick a GPU count")
    print(json.dumps(recommend_gpus(n, a.deadline, a.max_usd, max_gpus=a.max_gpus, **opts), indent=2))


def cmd_seams(a):
    print(json.dumps(media.seam_report(a.clips), indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(prog="shotfarm", description="Parallel long-form AI video on Nosana GPUs")
    ticker = argparse.ArgumentParser(add_help=False)
    ticker.add_argument("--base-url", default="https://api.mexc.com",
                        help="MEXC price API; point it elsewhere to stay offline in tests")
    store = argparse.ArgumentParser(add_help=False)
    store.add_argument("--store", help="a directory, or arweave:<gateway>, that caches every rendered node")
    store.add_argument("--owner", help="our Arweave address, so the cache ignores other people's uploads "
                                       "(default: $SHOTFARM_ARWEAVE_OWNER)")
    farm = argparse.ArgumentParser(add_help=False)
    farm.add_argument("--farm", default="farm.yaml")
    sub = p.add_subparsers(required=True)

    c = sub.add_parser("check", help="ping every node in the farm", parents=[farm])
    c.add_argument("--wait-min", type=float, default=0,
                   help="retry nodes that are still starting for this many minutes in total "
                        "(one shared deadline for the whole farm, not per node)")
    c.add_argument("--save", metavar="DIR",
                   help="save each node's /object_info and /system_stats here")
    c.set_defaults(fn=cmd_check)

    r = sub.add_parser("render", help="render a storyboard", parents=[farm, store, ticker])
    r.add_argument("storyboard")
    r.add_argument("--strategy", choices=list(STRATEGIES), default="draft-parallel")
    r.add_argument("--gpus", type=int, default=0, help="use only the first N endpoints")
    r.add_argument("--crossfade", type=float, default=0.0, help="seconds of dissolve at each join (0 = hard cut)")
    r.add_argument("--out", default="out")
    r.set_defaults(fn=cmd_render)

    e = sub.add_parser("edit", help="change one shot of a rendered film and re-render only what it touches",
                       parents=[farm, ticker])
    e.add_argument("film", help="film.json from a draft-parallel render")
    e.add_argument("--shot", type=int, required=True)
    e.add_argument("--prompt", required=True)
    e.add_argument("--seed", type=int)
    e.add_argument("--store", required=True, help="the store the film was rendered into")
    e.add_argument("--owner", help="our Arweave address when --store is arweave:<gateway>")
    e.add_argument("--gpus", type=int, default=0)
    e.add_argument("--crossfade", type=float, default=0.0)
    e.add_argument("--out", default="out/edit")
    e.set_defaults(fn=cmd_edit)

    q = sub.add_parser("quote", help="what this film costs in money, time and tokens, before renting anything",
                       parents=[farm, ticker])
    q.add_argument("storyboard")
    q.add_argument("--gpus", type=int, default=1)
    q.add_argument("--deadline", type=float, help="seconds you can wait; picks the GPU count with --max-usd")
    q.add_argument("--max-usd", type=float, help="budget for the run; picks the GPU count with --deadline")
    q.add_argument("--max-gpus", type=int, default=32)
    q.add_argument("--render-seconds", type=float, default=120.0, help="one segment on one GPU")
    q.add_argument("--draft-seconds", type=float, help="one cheap animatic segment, for draft-parallel")
    q.add_argument("--cold-start", type=float, help="seconds a node needs before its first job")
    q.set_defaults(fn=cmd_quote)

    s = sub.add_parser("seams", help="measure join quality between consecutive clips")
    s.add_argument("clips", nargs="+")
    s.set_defaults(fn=cmd_seams)

    a = p.parse_args(argv)
    try:
        rc = a.fn(a)
    except RuntimeError as e:  # a failed run, not a bug: say what happened, drop the traceback
        sys.exit(str(e))
    if a.fn is cmd_check and rc:
        sys.exit(rc)


if __name__ == "__main__":
    main()
