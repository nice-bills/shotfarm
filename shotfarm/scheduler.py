"""Fan jobs out over a pool of GPU endpoints.

One worker thread per endpoint pulls the next job from a shared queue, so fast
nodes take more work and a slow or dead node can't hold the film hostage.
Failed jobs are retried on whichever node is free next. Every attempt is logged
to a timeline so we can plot node utilisation and compute the real speedup.

One class of error is not retried: a ComfyUI rejection (400 with node_errors) or
a node that raised mid-execution (a /history execution error) is a fault in the
workflow, not in the node, so the job fails at once and the pool stops. Retrying
it on another node would only buy another full sampling pass for the same error.
"""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .budget import Budget, BudgetExceeded
from .comfy import ComfyFatal


@dataclass
class Job:
    key: str
    run: Callable[[str], Any]   # called with the endpoint URL
    attempts: int = 0


@dataclass
class Event:
    job: str
    endpoint: str
    start: float
    end: float
    ok: bool
    error: str = ""


@dataclass
class RunResult:
    results: dict[str, Any] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    timeline: list[Event] = field(default_factory=list)
    wall_seconds: float = 0.0
    stop_reason: str = ""   # why the pool stopped taking jobs (budget cap, no nodes left)

    @property
    def busy_seconds(self) -> float:
        return sum(e.end - e.start for e in self.timeline)


def run_pool(
    jobs: list[Job],
    endpoints: list[str],
    max_attempts: int = 3,
    max_consecutive_failures: int = 2,
    log: Callable[[str], None] = print,
    budget: Budget | None = None,
) -> RunResult:
    """Run the jobs over the pool. With a budget, every finished job is charged and the pool
    stops dispatching the moment a charge would pass the cap; the jobs left in the queue fail
    with that reason instead of starting work nobody can pay for. Jobs are charged when they
    finish, so up to one job per GPU already running can overshoot the cap: a known limit."""
    if not endpoints:
        raise ValueError("no endpoints")
    q: queue.Queue[Job] = queue.Queue()
    for j in jobs:
        q.put(j)
    out = RunResult()
    lock = threading.Lock()
    remaining = [len(jobs)]
    t0 = time.time()

    def stop(reason: str) -> None:
        with lock:
            out.stop_reason = out.stop_reason or reason

    def worker(ep: str):
        fails = 0
        while True:
            with lock:
                if remaining[0] == 0 or out.stop_reason:
                    return
            if budget is not None and budget.exhausted:
                stop(f"budget cap ${budget.max_usd:.2f} reached")
                return
            try:
                job = q.get(timeout=0.2)
            except queue.Empty:
                continue
            job.attempts += 1
            start = time.time()
            try:
                res = job.run(ep)
                ev = Event(job.key, ep, start - t0, time.time() - t0, True)
                with lock:
                    out.results[job.key] = res
                    out.timeline.append(ev)
                    remaining[0] -= 1
                log(f"[ok]   {job.key} on {ep} in {ev.end - ev.start:.1f}s")
                fails = 0
                if budget is not None:
                    try:
                        budget.charge_compute(ev.end - ev.start)
                    except BudgetExceeded as e:
                        budget.book(ev.end - ev.start)  # the money is spent; the cap only stops new work
                        log(f"[budget] {e}: no more jobs will be dispatched")
                        stop(f"budget cap ${budget.max_usd:.2f} reached: {e}")
            except ComfyFatal as e:
                # A broken graph is broken on every node: no retry, no dropped node, and the run
                # stops dispatching rather than paying for the same error on each remaining job.
                ev = Event(job.key, ep, start - t0, time.time() - t0, False, str(e))
                with lock:
                    out.timeline.append(ev)
                    out.failed[job.key] = str(e)
                    remaining[0] -= 1
                log(f"[fatal] {job.key} on {ep}: {e}")
                stop(f"ComfyUI rejected or failed the workflow, not retried: {e}")
                return
            except Exception as e:  # noqa: BLE001 - any other node error is retryable
                ev = Event(job.key, ep, start - t0, time.time() - t0, False, repr(e))
                with lock:
                    out.timeline.append(ev)
                fails += 1
                if job.attempts < max_attempts:
                    log(f"[retry] {job.key} failed on {ep}: {e!r}")
                    q.put(job)
                else:
                    with lock:
                        out.failed[job.key] = repr(e)
                        remaining[0] -= 1
                    log(f"[fail] {job.key}: {e!r}")
                if fails >= max_consecutive_failures:
                    log(f"[drop] endpoint {ep} after {fails} consecutive failures")
                    return

    threads = [threading.Thread(target=worker, args=(ep,), daemon=True) for ep in endpoints]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Whatever is still queued failed: no healthy endpoints, or no budget left.
    while not q.empty():
        j = q.get()
        out.failed.setdefault(j.key, out.stop_reason or "no healthy endpoints left")
    out.wall_seconds = time.time() - t0
    return out
