#!/usr/bin/env python3
"""Start and stop Nosana GPU deployments for ShotFarm.

    export NOSANA_API_KEY=nos_...            # never printed, never written
    python3 nosana/farm.py up --count 4 --market nvidia-5090 --timeout-min 60
    python3 nosana/farm.py status
    python3 nosana/farm.py down              # stops everything this tool created

Every deployment is created with strategy ``SIMPLE``, one replica and a timeout,
so the only way it can keep spending credits is if nobody stops it. ``down``
stops the union of the ids recorded in ``nosana/.deployments.json`` and every
deployment whose name starts with our prefix, and waits until the API says they
are ``STOPPED``/``ARCHIVED``. It is safe to run twice.

``up`` merges its endpoint list into ``farm.yaml`` and leaves every other key
(``templates``, ``model``, ``usd_per_gpu_hour``, ...) exactly as it was. A run
that fails, is interrupted or leaves a deployment pending stops **everything**
it created, healthy deployments included: a half-broken run is not worth the
credits, and losing a run is better than leaving GPUs billing. ``--keep-partial``
keeps the healthy half instead, and says so on screen.

``--dry-run`` prints the exact HTTP method, URL and JSON body that would be
sent, and makes no network calls at all.

API notes and sources: ``nosana/API_NOTES.md``. Stdlib only.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_STATE = HERE / ".deployments.json"
DEFAULT_FARM = HERE.parent / "farm.yaml"
DEFAULT_JOB = HERE / "h3-i2v-job.json"

DEFAULT_API_BASE = "https://api.nosana.com"
KEY_ENV = "NOSANA_API_KEY"
DEFAULT_TEMPLATE = "minimax-h3-i2v-32gb"
DEFAULT_MARKET = "nvidia-5090"
DEFAULT_PREFIX = "shotfarm"
DEFAULT_TIMEOUT_MIN = 60
DEFAULT_POLL_SECONDS = 10.0
DEFAULT_WAIT_MIN = 20.0
DEFAULT_STOP_WAIT_SECONDS = 300.0
DEFAULT_MAX_USD = 10.0

#: Markets as read from GET /markets/ on 2026-12-07. Used by --dry-run (which
#: makes no calls) and as a fallback if the live list cannot be fetched.
KNOWN_MARKETS = {
    # slug: (address, name, USD per GPU-hour, market type)
    "nvidia-5090": ("6Xt8hgVLLL2PSHC9NtJP8E8oTdA5ZJc95hZEnHcdqKqb", "NVIDIA 5090", 0.4545, "PREMIUM"),
    "nvidia-5090-community": ("8pr3btRVcbqqGxaZspd18QWm41eByTjZR1cB58nVWiNg", "NVIDIA 5090 Community", 0.4545, "COMMUNITY"),
    "nvidia-pro6000": ("Ekro9NTNqLbnMkN7x7y2rY9AeTkazcHj2PPaTxT1Cogz", "NVIDIA Pro 6000 SE", 2.0391, "PREMIUM"),
    "nvidia-pro6000-community": ("3tB46gYRURjyhmdQkTBqjhfT7rR2h6qFCPC2jtHwuorA", "NVIDIA Pro 6000 Community", 0.6, "COMMUNITY"),
    "nvidia-pro6000-we": ("37VPcEfrA34vLRygFQd7bWiosBwv3a5jPv4hcXdumytC", "NVIDIA Pro 6000 WE", 5.0, "PREMIUM"),
    "nvidia-pro-6000-cc": ("EuYwNdSDduvFuTTS4fEgNL23rZRaTMbecM1J6fJJoQR1", "NVIDIA Pro 6000 SE (CC)", 2.13, "PREMIUM"),
}

TERMINAL = {"STOPPED", "ARCHIVED"}
#: States where calling /stop still makes sense. STOPPING is already on its way.
NEEDS_STOP = {"DRAFT", "STARTING", "RUNNING", "INSUFFICIENT_FUNDS", "ERROR"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str = "") -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Api:
    """Minimal Nosana client. Reads the key from the environment only."""

    def __init__(self, base: str, key: str, timeout: float = 45.0):
        self.base = base.rstrip("/")
        self.key = key
        self.timeout = timeout

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        # The key lives in this header and nowhere else: no logging, no state file.
        req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:400]
            raise ApiError(e.code, detail or e.reason) from None
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            # URLError, connection resets, read timeouts (TimeoutError is an
            # OSError) and malformed HTTP are all "we cannot talk to Nosana",
            # never "nothing happened": a create may still have landed, so
            # callers must treat status 0 as ambiguous and look for it.
            reason = getattr(e, "reason", None) or e
            raise ApiError(0, f"cannot reach {self.base}: {reason}") from None
        try:
            return json.loads(raw or "null")
        except json.JSONDecodeError:
            # A proxy page or a truncated body is an API error, not a traceback.
            raise ApiError(0, f"non-JSON response from {method} {path}: {raw[:200]!r}") from None

    def list_deployments(self) -> list[dict]:
        """All deployments, following cursors. Tolerates list or {deployments: []}."""
        out: list[dict] = []
        cursor = None
        for _ in range(50):  # hard stop; 50 * 100 = 5000 deployments
            path = "/deployments?limit=100"
            if cursor:
                path += f"&cursor={cursor}"
            payload = self.request("GET", path)
            batch, cursor = _as_deployments(payload)
            out.extend(batch)
            if not cursor or not batch:
                break
        return out

    def errors(self, deployment_id: str) -> list[str]:
        """Messages of the deployment's *_ERROR events (as the API returns them).

        The real reply (``tests/fixtures/nosana_events.json``) is
        ``{"events": [{category, deploymentId, type, message, created_at, tx}],
        "pagination": {...}}``, newest first, and repeats the same message once
        per retry. Order is kept so a caller can pick the newest message.
        """
        payload = self.request("GET", f"/deployments/{deployment_id}/events")
        events = payload.get("events", []) if isinstance(payload, dict) else payload or []
        return [str(ev.get("message", "")) for ev in events
                if isinstance(ev, dict) and str(ev.get("type", "")).endswith("_ERROR")]

    def get(self, deployment_id: str) -> dict:
        return self.request("GET", f"/deployments/{deployment_id}")


def _as_deployments(payload) -> tuple[list[dict], str | None]:
    if isinstance(payload, list):
        return payload, None
    if isinstance(payload, dict):
        for k in ("deployments", "items", "data", "results"):
            if isinstance(payload.get(k), list):
                nxt = payload.get("cursor") or payload.get("next_cursor") or payload.get("next")
                return payload[k], nxt if isinstance(nxt, str) else None
    return [], None


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state(path: Path) -> dict:
    if not path.exists():
        return {"name_prefix": DEFAULT_PREFIX, "prefixes": [], "deployments": []}
    try:
        state = json.loads(path.read_text())
    except json.JSONDecodeError:
        log(f"warning: {path} is not valid JSON, starting from an empty record")
        return {"name_prefix": DEFAULT_PREFIX, "prefixes": [], "deployments": []}
    state.setdefault("name_prefix", DEFAULT_PREFIX)
    state.setdefault("prefixes", [])
    state.setdefault("deployments", [])
    return state


def save_state(path: Path, state: dict) -> None:
    """Atomic write: a crash must never leave a truncated record of our deployments."""
    state["updated_at"] = utcnow()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(tmp, path)


def record(state: dict, path: Path, entry: dict) -> dict:
    state["deployments"].append(entry)
    save_state(path, state)
    return entry


def known_prefixes(state: dict, extra: str | None = None) -> list[str]:
    """Every name prefix this tool has used, newest first, without duplicates.

    ``up --prefix foo`` records ``foo`` so a later ``down`` with no arguments
    still scans for ``foo-*`` deployments that a crashed run never recorded.
    """
    out: list[str] = []
    for p in (extra, state.get("name_prefix"), *(state.get("prefixes") or []), DEFAULT_PREFIX):
        if p and p not in out:
            out.append(p)
    return out


# --------------------------------------------------------------------------- #
# Markets and job definition
# --------------------------------------------------------------------------- #
def fetch_markets(api: Api) -> dict[str, dict]:
    """slug/address/name -> market, from the live host manager (public route)."""
    payload = api.request("GET", "/markets/")
    items = payload if isinstance(payload, list) else payload.get("markets", [])
    index: dict[str, dict] = {}
    for m in items:
        info = {
            "address": m.get("address"),
            "slug": m.get("slug"),
            "name": m.get("name"),
            "type": m.get("type"),
            "usd_per_hour": m.get("usd_reward_per_hour"),
        }
        if not info["address"]:
            continue
        for k in (info["address"], info["slug"], info["name"]):
            if k:
                index[str(k).lower()] = info
    return index


def fallback_markets() -> dict[str, dict]:
    index: dict[str, dict] = {}
    for slug, (address, name, usd, kind) in KNOWN_MARKETS.items():
        info = {"address": address, "slug": slug, "name": name, "type": kind, "usd_per_hour": usd}
        for k in (slug, address, name):
            index[k.lower()] = info
    return index


def resolve_market(wanted: str, index: dict[str, dict]) -> dict:
    market = index.get(wanted.strip().lower())
    if not market:
        known = sorted({m["slug"] for m in index.values() if m.get("slug")})
        raise SystemExit(
            f"unknown market {wanted!r}. Known slugs: {', '.join(known)}"
        )
    return market


def known_price(market: dict) -> float | None:
    """The built-in USD/GPU-hour for a market, matched by address or slug."""
    address = str(market.get("address") or "").lower()
    for known_address, _name, usd, _kind in KNOWN_MARKETS.values():
        if address and address == known_address.lower():
            return usd
    slug = str(market.get("slug") or "").lower()
    if slug in KNOWN_MARKETS:
        return KNOWN_MARKETS[slug][2]
    return None


def market_price(market: dict) -> tuple[float | None, str]:
    """Price to estimate with, and where it came from.

    The live market list is the first choice, the price table in this file the
    fallback. The cost guard must not be skipped just because the API omitted a
    price: an unpriced run has to be refused on purpose (``--no-cost-guard``).
    """
    live = market.get("usd_per_hour")
    if isinstance(live, (int, float)) and float(live) > 0:
        return float(live), "live market price"
    known = known_price(market)
    if known is not None:
        return known, "built-in price table (the API listed no live price)"
    return None, "no price available"


def with_image(job: dict, image: str) -> dict:
    """The job with every container op running `image` instead (same models, port, GPU)."""
    job = json.loads(json.dumps(job))
    ops = [op for op in job.get("ops", []) if op.get("type") == "container/run"]
    if not ops:
        raise SystemExit("--image: the job definition has no container/run op")
    for op in ops:
        op.setdefault("args", {})["image"] = image
    return job


def load_job_definition(api: Api | None, template: str, offline: bool) -> tuple[dict, str]:
    """The H3 ComfyUI container. Live template first, committed copy as fallback."""
    local = json.loads(DEFAULT_JOB.read_text())
    if offline or api is None:
        return local, f"{DEFAULT_JOB.name} (local)"
    try:
        payload = api.request("GET", f"/templates/{template}")
    except ApiError as e:
        log(f"warning: could not read template {template} ({e}); using {DEFAULT_JOB.name}")
        return local, f"{DEFAULT_JOB.name} (local, template fetch failed)"
    job = (payload or {}).get("jobDefinition") or (payload or {}).get("job_definition")
    if not isinstance(job, dict) or not job.get("ops"):
        log(f"warning: template {template} has no job definition; using {DEFAULT_JOB.name}")
        return local, f"{DEFAULT_JOB.name} (local, template empty)"
    job.setdefault("meta", {})
    if isinstance(job["meta"], dict):
        job["meta"].setdefault("trigger", "api")
    return job, f"template {template}"


def make_run_id() -> str:
    suffix = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(6))
    return datetime.now(timezone.utc).strftime("%Y%m%dt%H%M") + "-" + suffix


def plan_up(count: int, start_index: int, prefix: str, run_id: str, market: dict,
            timeout_min: int, job_definition: dict) -> list[dict]:
    bodies = []
    for i in range(start_index, start_index + count):
        bodies.append({
            "name": f"{prefix}-{run_id}-{i}",
            "market": market["address"],
            "replicas": 1,
            "timeout": timeout_min,
            "strategy": "SIMPLE",
            "autostart": True,
            "job_definition": job_definition,
        })
    return bodies


# Nosana network fee from 10 Dec 2026: 10% on top of the job price, paid by the
# poster. The fee for the full timeout is escrowed up front.
NETWORK_FEE = 0.10
# Market timeout limit from 10 Dec 2026 (longer jobs fail with JobTimeoutTooLarge).
MAX_TIMEOUT_MIN = 12 * 60
# Credit-paid jobs need a timeout of at least 3000 s; shorter ones never get a
# node and only log JOB_LIST_ERROR events (seen on our first run, 9 Dec 2026).
MIN_TIMEOUT_MIN = 50


def estimate_usd(count: int, timeout_min: int, usd_per_hour: float | None) -> float | None:
    """Worst case: every GPU runs to its timeout, plus the network fee."""
    if usd_per_hour is None:
        return None
    return count * (timeout_min / 60.0) * usd_per_hour * (1 + NETWORK_FEE)


# --------------------------------------------------------------------------- #
# Deployment helpers
# --------------------------------------------------------------------------- #
def service_url(dep: dict) -> str:
    for e in dep.get("endpoints") or []:
        if isinstance(e, dict) and e.get("url"):
            return str(e["url"])
    return ""


def is_healthy(dep: dict) -> bool:
    if dep.get("status") != "RUNNING":
        return False
    return any(
        isinstance(e, dict) and e.get("online") and e.get("url")
        for e in dep.get("endpoints") or []
    )


def repeated_error(messages: list[str]) -> str | None:
    """The newest message that appears at least twice, or None.

    Nosana retries a job it cannot schedule and logs the same error each time.
    Two *different* errors are not a reason to give up: they can be a node
    joining late, and stopping a run that was about to start costs a cold start.
    The same message twice is the API saying the same thing again, so it will
    not change by waiting.
    """
    counts = Counter(m for m in messages if m)
    for message in messages:
        if message and counts[message] >= 2:
            return message
    return None


def is_ours(dep: dict, prefix: str) -> bool:
    name = str(dep.get("name") or "")
    return name == prefix or name.startswith(prefix + "-")


def print_table(rows: list[dict]) -> None:
    if not rows:
        log("  (none)")
        return
    width = max(len(r["id"]) for r in rows)
    for r in rows:
        log(f"  {r['id']:<{width}}  {r['status']:<18}  {r.get('url') or '-'}")
        if r.get("name"):
            log(f"  {'':<{width}}  {r['name']}")


def print_ids(ids: list[str]) -> None:
    """Deployment ids are the proof of work for the blog post; always print them."""
    if ids:
        log("deployment ids: " + " ".join(ids))


# --------------------------------------------------------------------------- #
# up
# --------------------------------------------------------------------------- #
def cmd_up(a) -> int:
    if not MIN_TIMEOUT_MIN <= a.timeout_min <= MAX_TIMEOUT_MIN:
        log(f"refusing: --timeout-min must be {MIN_TIMEOUT_MIN}..{MAX_TIMEOUT_MIN} "
            "(Nosana: credit-paid jobs need at least 3000 s; markets allow at most 12 h)")
        return 2
    offline = a.dry_run or a.offline
    prefix = a.prefix or DEFAULT_PREFIX
    state = load_state(a.state)
    run_id = make_run_id()

    if a.dry_run:
        api = None
        index = fallback_markets()
    else:
        api = Api(a.api_base, api_key(), timeout=a.api_timeout)
        try:
            index = fetch_markets(api)
        except ApiError as e:
            log(f"warning: could not list markets ({e}); using the built-in table")
            index = fallback_markets()

    market = resolve_market(a.market, index)
    usd_per_hour, price_src = market_price(market)
    usd = estimate_usd(a.count, a.timeout_min, usd_per_hour)
    log(f"run {run_id}: {a.count} x SIMPLE deployment(s), 1 replica, timeout {a.timeout_min} min")
    log(f"market {market['slug'] or market['address']} ({market['address']}), "
        f"{market['type'] or '?'}, ${usd_per_hour if usd_per_hour is not None else '?'}/GPU-hr "
        f"[{price_src}]")

    # The guard runs before anything is created, and before fetching the template:
    # a refused run must cost nothing. It fails closed: no price means no run
    # unless --no-cost-guard says otherwise.
    if a.no_cost_guard:
        log("cost guard disabled (--no-cost-guard): you accept an uncapped, possibly unpriced run")
    elif usd_per_hour is None:
        log("refusing: no USD price for this market, so the cost cannot be checked. "
            "Pass --no-cost-guard only if you accept an unpriced run.")
        return 2
    elif usd > a.max_usd:
        log(f"worst-case cost if nothing is stopped early: ${usd:.2f}")
        log(f"refusing: estimate ${usd:.2f} exceeds --max-usd {a.max_usd:.2f} "
            "(raise it deliberately if this run really needs that much)")
        return 2
    else:
        log(f"worst-case cost if nothing is stopped early: ${usd:.2f} "
            f"(cap ${a.max_usd:.2f})")

    job_definition, job_src = load_job_definition(api, a.template, offline)
    if a.image:
        job_definition = with_image(job_definition, a.image)
        job_src += f", image {a.image}"
    log(f"job definition: {job_src}")
    index_of_first = len(state["deployments"]) + 1
    bodies = plan_up(a.count, index_of_first, prefix, run_id, market, a.timeout_min, job_definition)

    if a.dry_run:
        log("dry run: nothing was sent to Nosana. Requests that would be made:")
        for body in bodies:
            log(f"\nPOST {a.api_base.rstrip('/')}/deployments/create")
            log(json.dumps(body, indent=2))
        return 0

    # From here on there may be GPUs billing. Record the prefix first (so a later
    # `down` scans for it even if this process dies), then guarantee that every
    # deployment this run does not deliberately keep is stopped, whatever
    # happens: create errors, network timeouts, Ctrl-C, non-JSON replies, or a
    # deadline that passes with deployments still pending.
    state["name_prefix"] = prefix
    if prefix not in state["prefixes"]:
        state["prefixes"].append(prefix)
    save_state(a.state, state)

    entries: list[dict] = []
    keep: set[str] = set()
    code = 1
    failure: BaseException | None = None
    try:
        code = _up_create_and_wait(a, api, state, run_id, prefix, market, bodies, entries, keep)
    except BaseException as exc:  # KeyboardInterrupt included: the GPUs must go
        failure = exc

    # Anything ambiguous (a create we could not confirm) is found by name, so a
    # reply lost in transit cannot leave an unrecorded GPU running.
    if failure is not None or code != 0:
        _adopt_unrecorded(api, a, state, f"{prefix}-{run_id}", entries)

    leaked = [e for e in entries if e.get("id") and e["id"] not in keep]
    stops_ok = True
    if leaked:
        log("")
        log(f"stopping {len(leaked)} deployment(s) from this run that are not kept:")
        stops_ok = _stop_all(api, leaked)
        save_state(a.state, state)
        if stops_ok:
            log("every stop was accepted (run `down` to confirm the final state)")
        else:
            log("WARNING: at least one deployment could not be stopped.")
            log("Run `python3 nosana/farm.py down` now; it retries and lists what is left.")

    if failure is not None:
        raise failure
    if not stops_ok:
        return 1
    return code


def _up_create_and_wait(a, api: Api, state: dict, run_id: str, prefix: str, market: dict,
                        bodies: list[dict], entries: list[dict], keep: set[str]) -> int:
    """Create the deployments and wait for healthy endpoints.

    ``entries`` and ``keep`` are filled in place: ``cmd_up`` stops every entry
    whose id is not in ``keep`` when this returns or raises.
    """
    for body in bodies:
        try:
            dep = api.request("POST", "/deployments/create", body)
        except ApiError as e:
            log(f"error creating {body['name']}: {e}")
            return 1
        entry = {
            "id": dep.get("id") or "",
            "name": dep.get("name") or body["name"],
            "run_id": run_id,
            "market": market["address"],
            "timeout_min": a.timeout_min,
            "status": dep.get("status") or "STARTING",
            "url": service_url(dep),
            "created_at": dep.get("created_at") or utcnow(),
        }
        record(state, a.state, entry)
        entries.append(entry)
        log(f"created {entry['id']}  {entry['name']}  status={entry['status']}")
        log(f"  watch: POST/GET {a.api_base.rstrip('/')}/deployments/{entry['id']}")

    print_ids([e["id"] for e in entries])

    if a.no_wait:
        keep.update(e["id"] for e in entries)
        log("not waiting (--no-wait). Check with `status`; stop with `down` when the run ends.")
        return 0

    deadline = time.monotonic() + a.wait_min * 60
    healthy: list[dict] = []
    failed: list[dict] = []
    pending = list(entries)
    while True:
        still = []
        for e in pending:
            try:
                dep = api.get(e["id"])
            except ApiError as err:
                # Transient API trouble must not drop the deployment from
                # tracking: it is still billing, so it stays pending (and is
                # therefore stopped at the deadline) and the error is kept for
                # the report. The status string is not touched.
                e["last_error"] = f"{err.status}: {err.message}"[:200]
                still.append(e)
                continue
            e.pop("last_error", None)
            e["status"] = dep.get("status") or e["status"]
            e["url"] = service_url(dep) or e["url"]
            if is_healthy(dep):
                healthy.append(e)
                log(f"healthy {e['id']}  {e['url']}")
                continue
            try:
                # A deployment with a job running has nothing to give up on: the
                # GPU is working, only the endpoint is not up yet.
                errs = api.errors(e["id"]) if not dep.get("active_jobs") else []
            except ApiError:
                errs = []
            repeated = repeated_error(errs)
            if repeated:
                # Nosana keeps retrying a job it can't schedule. Give up when the
                # same error comes back twice instead of waiting out --wait-min.
                e["last_error"] = repeated[:200]
                log(f"giving up on {e['id']}: {repeated[:200]}")
                failed.append(e)
            else:
                still.append(e)
        pending = still
        save_state(a.state, state)
        if not pending or time.monotonic() > deadline:
            break
        if failed and not a.keep_partial:
            # Everything gets stopped below anyway; waiting only bills the healthy GPUs.
            log("a deployment failed: stopping the run now instead of waiting out --wait-min")
            break
        time.sleep(a.poll_seconds)

    # Money safety: a half-broken run is not worth the credits. Unless the
    # operator asked for --keep-partial, everything this run created is stopped
    # (healthy ones included) as soon as one deployment failed or stayed pending.
    partial = bool(failed or pending)
    kept = healthy if (a.keep_partial or not partial) else []
    write_farm(a.farm, kept, market, a.template, run_id)
    keep.update(e["id"] for e in kept)
    log("")
    log("status:")
    print_table([{"id": e["id"], "status": e["status"], "url": e["url"], "name": e["name"]}
                 for e in entries])
    log(f"wrote {a.farm} with {len(kept)} endpoint(s)")

    if partial and kept:
        log(f"{len(kept)} healthy deployment(s) are still billing; run `down` when done")
    others = len(healthy) + (len(pending) if failed else 0)
    if partial and not a.keep_partial and others:
        log(f"{others} other deployment(s) (healthy or still starting) are being stopped too: "
            "a run with any failure is stopped in full (pass --keep-partial to keep them billing)")

    if failed:
        log(f"{len(failed)} deployment(s) failed on Nosana and are being stopped now:")
        for e in failed:
            log(f"  {e['id']}: {e['last_error']}")
        print_ids([e["id"] for e in failed])
        return 2
    if pending:
        log(f"{len(pending)} deployment(s) did not come online within {a.wait_min:g} min.")
        for e in pending:
            if e.get("last_error"):
                log(f"  {e['id']}: last API error: {e['last_error']}")
        log("They are still billing, so they are being stopped now "
            "(no need to run `down` for them).")
        print_ids([e["id"] for e in pending])
        return 2
    log("next: python3 -m shotfarm check --farm " + str(a.farm))
    return 0


def _adopt_unrecorded(api: Api, a, state: dict, name_prefix: str, entries: list[dict]) -> int:
    """Record deployments named ``name_prefix-*`` that no entry knows about.

    A create whose reply was lost (timeout, connection reset, non-JSON page) can
    still have started a deployment. Listing by name finds it so ``cmd_up`` can
    stop it, instead of leaving it to its timeout.
    """
    try:
        found = api.list_deployments()
    except ApiError as e:
        log(f"warning: could not list deployments to look for unrecorded ones ({e}); "
            "run `python3 nosana/farm.py down`, it scans by name too")
        return 0
    known = {e.get("id") for e in entries}
    added = 0
    for dep in found:
        did = dep.get("id")
        if not did or did in known or dep.get("status") in TERMINAL:
            continue
        if not is_ours(dep, name_prefix):
            continue
        entry = {
            "id": did,
            "name": dep.get("name") or "",
            "run_id": "",
            "market": dep.get("market") or "",
            "timeout_min": a.timeout_min,
            "status": dep.get("status") or "?",
            "url": service_url(dep),
            "created_at": dep.get("created_at") or utcnow(),
        }
        record(state, a.state, entry)
        entries.append(entry)
        known.add(did)
        added += 1
        log(f"found unrecorded deployment {did}  {entry['name']}  status={entry['status']}")
    return added


def _stop(api: Api, deployment_id: str) -> bool:
    """Stop one deployment. 404 means it is gone, which is also fine."""
    try:
        api.request("POST", f"/deployments/{deployment_id}/stop")
        return True
    except ApiError as e:
        if e.status == 404:
            log(f"  {deployment_id}: not found (already gone)")
            return True
        log(f"  {deployment_id}: stop failed: {e}")
        return False


def _stop_all(api: Api, entries: list[dict], attempts: int = 3, delay: float = 1.0) -> bool:
    """Stop every entry, retrying the ones the API refused. True if all accepted."""
    ok = True
    for e in entries:
        did = e.get("id")
        if not did:
            continue
        stopped = False
        for attempt in range(1, attempts + 1):
            stopped = _stop(api, did)
            if stopped:
                break
            if attempt < attempts:
                log(f"  {did}: retrying stop ({attempt}/{attempts - 1})")
                time.sleep(delay)
        if stopped:
            e["status"] = "STOPPING"
            log(f"  {did}: stop sent")
        else:
            ok = False
            log(f"  {did}: STOP FAILED after {attempts} attempts")
    return ok


# --------------------------------------------------------------------------- #
# farm.yaml
# --------------------------------------------------------------------------- #
#: Keys this tool owns. Everything else in farm.yaml (templates, model,
#: usd_per_gpu_hour, cold_start_seconds, max_usd, comments) is the user's and is
#: left byte-for-byte alone: `render` reads those keys, so wiping them after the
#: cold start has already been paid for breaks the run.
OWNED_KEYS = ("endpoints", "deployments")
_TOP_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):")


def _split_trailing_loose(body: list[str]) -> tuple[list[str], list[str]]:
    """Split off the blank/comment lines that introduce the *next* YAML key.

    They belong to the next key's block, not to the one above them, so a comment
    above a key we keep is not thrown away with a key we replace.
    """
    i = len(body)
    while i > 0:
        stripped = body[i - 1].strip()
        if stripped == "" or stripped.startswith("#"):
            i -= 1
        else:
            break
    return body[:i], body[i:]


def _split_farm_text(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Header lines, then (key, block-lines) for each top-level key, in order."""
    preamble: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    key: str | None = None
    body: list[str] = []
    head: list[str] = []
    for line in text.splitlines(keepends=True):
        m = _TOP_KEY.match(line)
        if m:
            if key is None:
                preamble, body = body, []
            else:
                content, loose = _split_trailing_loose(body)
                blocks.append((key, content))
                head = loose
            key = m.group(1)
            body = head + [line]
            head = []
        else:
            body.append(line)
    if key is None:
        preamble = preamble + body
    else:
        blocks.append((key, body))
    return preamble, blocks


def _yaml_blocks(endpoints: list[str], deployments: list[dict],
                 comment: list[str] | None = None) -> dict[str, list[str]]:
    ep = list(comment or [])
    if endpoints:
        ep.append("endpoints:")
        ep += [f"  - {json.dumps(url)}" for url in endpoints]
    else:
        ep.append("endpoints: []")
    dep = ["deployments:"]
    if deployments:
        for d in deployments:
            dep.append(f"  - id: {json.dumps(d['id'])}")
            dep.append(f"    name: {json.dumps(d['name'])}")
            dep.append(f"    url: {json.dumps(d['url'])}")
    else:
        dep = ["deployments: []"]
    return {"endpoints": ep, "deployments": dep}


def _merge_farm(path: Path, new_blocks: dict[str, list[str]]) -> None:
    """Rewrite only ``new_blocks``' keys in farm.yaml; keep everything else.

    Text-level, not yaml.safe_load/dump: a round trip would drop the comments
    that explain the rest of the file.
    """
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ""
    preamble, blocks = _split_farm_text(text)
    out = list(preamble)
    for key, body in blocks:
        if key not in new_blocks:
            out.extend(body)
    for key in OWNED_KEYS:
        block = new_blocks.get(key)
        if not block:
            continue
        if out and out[-1].strip():
            out.append("\n")
        out.extend(line if line.endswith("\n") else line + "\n" for line in block)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(out))



def write_farm(path: Path, healthy: list[dict], market: dict, template: str, run_id: str) -> None:
    comment = [
        f"# nosana/farm.py: endpoints from run {run_id}\n",
        f"# market: {market.get('slug') or market.get('address')} {market['address']}; "
        f"template: {template}\n",
        "# Every other key in this file is left as it was. "
        "Stop the GPUs: python3 nosana/farm.py down\n",
    ]
    _merge_farm(path, _yaml_blocks(
        [e["url"] for e in healthy],
        [{"id": e["id"], "name": e["name"], "url": e["url"]} for e in healthy],
        comment,
    ))


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
def cmd_status(a) -> int:
    state = load_state(a.state)
    tracked = state["deployments"]
    if a.dry_run:
        log("dry run: would GET /deployments and /deployments/{id}; recorded state:")
        print_table([{"id": d.get("id", "?"), "status": d.get("status", "?"),
                      "url": d.get("url", ""), "name": d.get("name", "")} for d in tracked])
        return 0
    if not tracked:
        log(f"no deployments recorded in {a.state}")
        return 0

    api = Api(a.api_base, api_key(), timeout=a.api_timeout)
    rows = []
    for d in tracked:
        try:
            dep = api.get(d["id"])
        except ApiError as e:
            d["status"] = "GONE" if e.status == 404 else f"error {e.status}"
            rows.append({"id": d["id"], "status": d["status"], "url": d.get("url", ""),
                         "name": d.get("name", "")})
            continue
        d["status"] = dep.get("status") or d.get("status")
        d["url"] = service_url(dep) or d.get("url", "")
        d["healthy"] = is_healthy(dep)
        rows.append({"id": d["id"], "status": d["status"] + ("  online" if d["healthy"] else ""),
                     "url": d["url"], "name": d.get("name", "")})
    save_state(a.state, state)
    log("recorded deployments:")
    print_table(rows)

    try:
        untracked = [
            dep for dep in api.list_deployments()
            if any(is_ours(dep, p) for p in known_prefixes(state))
            and dep.get("id") not in {d["id"] for d in tracked}
            and dep.get("status") not in TERMINAL
        ]
    except ApiError as e:
        log(f"warning: could not list all deployments ({e}); tracked ids above are still correct")
        untracked = []
    if untracked:
        log("")
        log("deployments with our name prefix that are NOT recorded here (a crashed run?):")
        print_table([{"id": d["id"], "status": d.get("status", "?"),
                      "url": service_url(d), "name": d.get("name", "")} for d in untracked])
        log("`python3 nosana/farm.py down` stops these too.")
    return 0


# --------------------------------------------------------------------------- #
# down
# --------------------------------------------------------------------------- #
def cmd_down(a) -> int:
    state = load_state(a.state)
    # Every prefix this tool has used, including one a crashed `up` recorded:
    # `up --prefix foo` must be stoppable by a plain `down`.
    prefixes = known_prefixes(state, a.prefix)

    if a.dry_run:
        log("dry run: no calls. Targets (recorded ids that are not already stopped):")
        todo = [d for d in state["deployments"] if d.get("status") not in TERMINAL]
        if not todo:
            log("  nothing recorded that looks stoppable; a real `down` would also scan")
            log(f"  GET {a.api_base.rstrip('/')}/deployments for names starting with {prefixes!r}")
            return 0
        for d in todo:
            log(f"\nPOST {a.api_base.rstrip('/')}/deployments/{d['id']}/stop")
        return 0

    api = Api(a.api_base, api_key(), timeout=a.api_timeout)

    # 1. Everything the account lists under one of our prefixes, plus everything recorded.
    by_id: dict[str, dict] = {}
    for d in state["deployments"]:
        if d.get("id"):
            by_id[d["id"]] = {"id": d["id"], "name": d.get("name", ""), "status": d.get("status", "?")}
    try:
        for dep in api.list_deployments():
            if any(is_ours(dep, p) for p in prefixes):
                by_id[dep["id"]] = {
                    "id": dep["id"],
                    "name": dep.get("name", ""),
                    "status": dep.get("status", "?"),
                }
    except ApiError as e:
        log(f"warning: could not list deployments ({e}); stopping recorded ids only")
        if not by_id:
            return 1

    if not by_id:
        log(f"nothing to stop: no deployments recorded and none named {prefixes!r} found")
        _clear_farm(a.farm, dry=False)
        return 0

    # 2. Stop whatever is not already on its way down.
    log(f"stopping {len(by_id)} deployment(s) matching {prefixes!r}:")
    failures = []
    for did, rec in sorted(by_id.items()):
        if rec["status"] in TERMINAL or rec["status"] == "STOPPING":
            log(f"  {did}: {rec['status']} (skip)")
            continue
        ok = _stop(api, did)
        log(f"  {did}: stop {'sent' if ok else 'FAILED'} (was {rec['status']})")
        if not ok:
            failures.append(did)

    # 3. Wait for the API to agree, then print the final state.
    ids = list(by_id)
    deadline = time.monotonic() + a.wait_seconds
    final: dict[str, dict] = {}
    while True:
        remaining = 0
        for did in ids:
            try:
                dep = api.get(did)
            except ApiError as e:
                final[did] = {"id": did, "status": "GONE" if e.status == 404 else f"error {e.status}",
                              "url": "", "name": by_id[did].get("name", "")}
                continue
            status = dep.get("status") or "?"
            final[did] = {"id": did, "status": status, "url": service_url(dep),
                          "name": by_id[did].get("name", "")}
            if status not in TERMINAL and status != "GONE":
                remaining += 1
        if not remaining or time.monotonic() > deadline:
            break
        time.sleep(min(a.poll_seconds, 5.0))

    for d in state["deployments"]:
        f = final.get(d.get("id"))
        if f:
            d["status"] = f["status"]
            if f["status"] in TERMINAL:
                d["stopped_at"] = utcnow()
    save_state(a.state, state)

    log("")
    log("final state:")
    print_table([final[i] for i in ids])
    print_ids(ids)

    still_up = [i for i, f in final.items() if f["status"] not in TERMINAL and f["status"] != "GONE"]
    if still_up or failures:
        log(f"NOT all stopped after {a.wait_seconds:g}s ({len(still_up)} still active).")
        log("Re-run `down`; if it keeps failing, stop them in https://deploy.nosana.com")
        return 1
    _clear_farm(a.farm, dry=False)
    log("all stopped; endpoints removed from " + str(a.farm))
    return 0


def _clear_farm(path: Path, dry: bool) -> None:
    """Empty the endpoint list so no tool points at dead GPUs, keeping the rest."""
    if dry or not path.exists():
        return
    _merge_farm(path, _yaml_blocks([], [], [
        "# nosana/farm.py down: every deployment is stopped; run `up` to create new ones.\n",
    ]))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def api_key() -> str:
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise SystemExit(
            f"{KEY_ENV} is not set. Create a key at https://deploy.nosana.com "
            "(Account -> API Keys, needs deployments:read and deployments:write) and "
            f"export it in this shell only. It is never printed or written by this tool."
        )
    return key


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="farm.py",
        description="Start and stop Nosana GPU deployments for ShotFarm (strategy SIMPLE).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(target: argparse.ArgumentParser, after_subcommand: bool) -> None:
        """Global options, accepted before or after the subcommand.

        With ``after_subcommand`` the defaults are SUPPRESS, so a value given
        before the subcommand is not overwritten by the subparser's default.
        """
        sup = {"default": argparse.SUPPRESS} if after_subcommand else {}

        def default(value):
            return {"default": argparse.SUPPRESS} if after_subcommand else {"default": value}

        target.add_argument(
            "--api-base",
            **default(os.environ.get("NOSANA_API_BASE", DEFAULT_API_BASE)),
            help=f"API base URL (default {DEFAULT_API_BASE})")
        target.add_argument(
            "--state", type=Path, **default(DEFAULT_STATE),
            help="where created deployment ids are recorded (gitignored)")
        target.add_argument(
            "--farm", type=Path, **default(DEFAULT_FARM),
            help="farm.yaml to write/clear")
        target.add_argument(
            "--api-timeout", type=float, **default(45.0),
            help="seconds to wait for one API reply (default 45)")
        target.add_argument("--dry-run", action="store_true", **sup,
                            help="print the requests that would be sent; make no calls")

    add_common(p, after_subcommand=False)

    def subcommand(name: str, help_text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text)
        add_common(sp, after_subcommand=True)
        return sp

    up = subcommand("up", "create and start N deployments, wait until healthy")
    up.add_argument("--count", type=int, default=1, help="number of deployments (default 1)")
    up.add_argument("--market", default=DEFAULT_MARKET,
                   help=f"market slug, name or address (default {DEFAULT_MARKET})")
    up.add_argument("--timeout-min", type=int, default=DEFAULT_TIMEOUT_MIN,
                    help=f"job timeout in minutes (default {DEFAULT_TIMEOUT_MIN})")
    up.add_argument("--template", default=DEFAULT_TEMPLATE,
                    help=f"Nosana template id to copy the job definition from (default {DEFAULT_TEMPLATE})")
    up.add_argument("--image", default=None,
                    help="run this container image instead of the template's, by tag or "
                         "digest (e.g. ghcr.io/nice-bills/shotfarm-comfyui@sha256:96d5...)")
    up.add_argument("--prefix", default=None, help=f"deployment name prefix (default {DEFAULT_PREFIX})")
    up.add_argument("--offline", action="store_true",
                    help="use nosana/h3-i2v-job.json instead of the live template")
    up.add_argument("--no-wait", action="store_true", help="do not wait for endpoints")
    up.add_argument("--wait-min", type=float, default=DEFAULT_WAIT_MIN,
                    help=f"minutes to wait for all endpoints (default {DEFAULT_WAIT_MIN:g})")
    up.add_argument("--max-usd", type=float, default=DEFAULT_MAX_USD,
                    help=f"refuse a run whose worst-case cost exceeds this "
                         f"(default {DEFAULT_MAX_USD:g}; 0 refuses any non-zero estimate)")
    up.add_argument("--no-cost-guard", action="store_true",
                    help="run even if the cost is unknown or above --max-usd (deliberate)")
    up.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS,
                    help=f"status polling interval (default {DEFAULT_POLL_SECONDS:g})")
    up.add_argument("--keep-partial", action="store_true",
                    help="if only some deployments come online, keep the healthy ones "
                         "billing instead of stopping every deployment from this run")
    up.set_defaults(func=cmd_up)

    st = subcommand("status", "show recorded deployments and any orphaned ones")
    st.set_defaults(func=cmd_status)

    dn = subcommand("down", "stop every deployment this tool created")
    dn.add_argument("--prefix", default=None, help="also stop deployments named with this prefix")
    dn.add_argument("--wait-seconds", type=float, default=DEFAULT_STOP_WAIT_SECONDS,
                    help=f"seconds to wait for STOPPED (default {DEFAULT_STOP_WAIT_SECONDS:g})")
    dn.add_argument("--poll-seconds", type=float, default=5.0, help="status polling interval")
    dn.set_defaults(func=cmd_down)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ApiError as e:
        log(f"error: {e}")
        return 1
    except KeyboardInterrupt:
        log("\ninterrupted. Any deployment this run created was stopped; "
            "run `python3 nosana/farm.py down` to confirm nothing is still billing.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
