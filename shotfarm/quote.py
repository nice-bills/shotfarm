"""Price a render before it runs, from MEXC's public market data.

MEXC is a price oracle here and nothing else: one unauthenticated GET per token,
no account, no API key, no orders. It matters because a dollar figure alone
cannot say what a render cost in a report read weeks later, while NOS and AR
move; a quote taken at render time can. It also lets us pick a GPU count from a
deadline and a budget instead of guessing one.
"""
from __future__ import annotations

import json
import math
import urllib.parse
import urllib.request
from datetime import datetime, timezone

MEXC_BASE = "https://api.mexc.com"
DEFAULT_SYMBOLS = ("NOSUSDT", "ARUSDT")


class PriceError(ValueError):
    """A ticker could not be read. The quote falls back to USD only."""


NOSANA_NETWORK_FEE = 0.10


def fetch_prices(
    symbols: tuple[str, ...] | list[str] = DEFAULT_SYMBOLS,
    base_url: str = MEXC_BASE,
    timeout: float = 10.0,
) -> dict[str, float]:
    """Spot price per symbol, e.g. ``{"NOSUSDT": 0.28881}``.

    USDT is treated as USD throughout: it is a dollar peg, and the peg's error is
    far below the uncertainty in our own render-time estimates.
    """
    out: dict[str, float] = {}
    for sym in symbols:
        url = f"{base_url.rstrip('/')}/api/v3/ticker/price?symbol={urllib.parse.quote(sym)}"
        try:
            data = _get_json(url, timeout)
            price = float(data["price"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # OSError covers HTTPError and URLError; ValueError covers bad JSON.
            raise PriceError(f"{sym}: {exc}") from exc
        if not price > 0:
            raise PriceError(f"{sym}: non-positive price {price!r}")
        out[sym.upper()] = price
    return out


def quote(
    n_segments: int,
    gpus: int = 1,
    render_seconds_per_segment: float = 120.0,
    cold_start_seconds: float = 240.0,
    usd_per_gpu_hour: float = 0.48,
    draft_seconds_per_segment: float | None = None,
    prices: dict[str, float] | None = None,
    *,
    symbols: tuple[str, ...] | list[str] = DEFAULT_SYMBOLS,
    base_url: str = MEXC_BASE,
    timeout: float = 10.0,
) -> dict:
    """Wall time and money for the film, sequential vs parallel vs draft-parallel.

    Sequential is one GPU by definition; ``gpus`` only speeds up the stages that
    run in parallel. The draft pass is serial (Amdahl), so a bigger
    draft-parallel job still pays it in full. That floor is the honest part of
    the estimate and the number the post should quote.
    """
    if int(n_segments) < 1:
        raise ValueError("n_segments must be >= 1")
    if int(gpus) < 1:
        raise ValueError("gpus must be >= 1")
    if render_seconds_per_segment <= 0:
        raise ValueError("render_seconds_per_segment must be > 0")
    if cold_start_seconds < 0 or usd_per_gpu_hour <= 0:
        raise ValueError("cold_start_seconds must be >= 0 and usd_per_gpu_hour > 0")
    if draft_seconds_per_segment is not None and draft_seconds_per_segment < 0:
        raise ValueError("draft_seconds_per_segment must be >= 0")

    n_segments, gpus = int(n_segments), int(gpus)
    pb = _price_block(prices, symbols, base_url, timeout)
    strategies: dict[str, dict] = {}

    used, wall, gpu_seconds = _parallel_plan(
        n_segments, 1, render_seconds_per_segment, cold_start_seconds
    )
    strategies["sequential"] = _cost_cell(
        "sequential", used, wall, gpu_seconds, usd_per_gpu_hour, pb["prices"]
    )

    used, wall, gpu_seconds = _parallel_plan(
        n_segments, gpus, render_seconds_per_segment, cold_start_seconds
    )
    strategies["parallel"] = _cost_cell(
        "parallel", used, wall, gpu_seconds, usd_per_gpu_hour, pb["prices"]
    )
    wall_parallel = wall

    if draft_seconds_per_segment is not None:
        draft = n_segments * draft_seconds_per_segment
        # `farm up` boots every node at once, so all of them bill through the serial draft:
        # the idle ones wait for work, they do not wait to be billed.
        strategies["draft-parallel"] = _cost_cell(
            "draft-parallel", used, wall + draft, gpu_seconds + used * draft,
            usd_per_gpu_hour, pb["prices"],
        )

    seq_wall = strategies["sequential"]["wall_seconds"]
    return {
        "segments": n_segments,
        "gpus": gpus,
        "assumptions": {
            "render_seconds_per_segment": render_seconds_per_segment,
            "draft_seconds_per_segment": draft_seconds_per_segment,
            "cold_start_seconds": cold_start_seconds,
            "usd_per_gpu_hour": usd_per_gpu_hour,
        },
        **pb,
        "strategies": strategies,
        "cheapest": min(strategies, key=lambda k: strategies[k]["usd"]),
        "fastest": min(strategies, key=lambda k: strategies[k]["wall_seconds"]),
        # Parallelism buys time, not money: each extra node pays a cold start.
        "speedup_vs_sequential": round(seq_wall / wall_parallel, 2) if wall_parallel else None,
    }


def recommend_gpus(
    n_segments: int,
    deadline_seconds: float,
    max_usd: float,
    render_seconds_per_segment: float = 120.0,
    cold_start_seconds: float = 240.0,
    usd_per_gpu_hour: float = 0.48,
    draft_seconds_per_segment: float | None = None,
    max_gpus: int = 32,
    prices: dict[str, float] | None = None,
    *,
    symbols: tuple[str, ...] | list[str] = DEFAULT_SYMBOLS,
    base_url: str = MEXC_BASE,
    timeout: float = 10.0,
) -> dict:
    """Smallest GPU count that lands the film on time and inside the budget.

    Cost rises with the node count (more cold starts), so the cheapest on-time
    answer is the smallest on-time count. When nothing fits, ``gpus`` is None,
    ``meets_deadline``/``within_budget`` say which constraint is achievable on
    its own, and ``reason`` names the one to relax.
    """
    if deadline_seconds <= 0:
        raise ValueError("deadline_seconds must be > 0")
    if max_usd < 0:
        raise ValueError("max_usd must be >= 0")
    if int(max_gpus) < 1:
        raise ValueError("max_gpus must be >= 1")

    n_segments, max_gpus = int(n_segments), int(max_gpus)
    pb = _price_block(prices, symbols, base_url, timeout)

    candidates: list[dict] = []
    for g in range(1, max_gpus + 1):
        used, wall, gpu_seconds = _parallel_plan(
            n_segments, g, render_seconds_per_segment, cold_start_seconds
        )
        candidates.append(
            _cost_cell("parallel", used, wall, gpu_seconds, usd_per_gpu_hour, pb["prices"])
        )
        if draft_seconds_per_segment is not None:
            draft = n_segments * draft_seconds_per_segment
            candidates.append(
                _cost_cell(
                    "draft-parallel", used, wall + draft, gpu_seconds + used * draft,
                    usd_per_gpu_hour, pb["prices"],
                )
            )

    on_time = [c for c in candidates if c["wall_seconds"] <= deadline_seconds]
    in_budget = [c for c in candidates if c["usd"] <= max_usd]
    feasible = [c for c in on_time if c["usd"] <= max_usd]

    out = {
        "deadline_seconds": deadline_seconds,
        "max_usd": max_usd,
        "max_gpus": max_gpus,
        **pb,
        "meets_deadline": bool(on_time),
        "within_budget": bool(in_budget),
        "gpus": None,
    }
    if feasible:
        pick = min(feasible, key=lambda c: (c["gpus_used"], c["usd"]))
        out.update(pick)
        out["gpus"] = pick["gpus_used"]
        out["reason"] = (
            f"{pick['gpus_used']} GPUs ({pick['strategy']}): {pick['wall_minutes']:.1f} min "
            f"for ${pick['usd']:.4f} — inside the {deadline_seconds:.0f} s deadline "
            f"and the ${max_usd:.2f} budget."
        )
        return out

    if not on_time:
        best = min(candidates, key=lambda c: c["wall_seconds"])
        reason = (
            f"no count up to {max_gpus} GPUs meets the {deadline_seconds:.0f} s deadline: "
            f"the fastest is {best['wall_minutes']:.1f} min at {best['gpus_used']} GPUs "
            f"({best['strategy']})."
        )
        if draft_seconds_per_segment is not None:
            draft = n_segments * draft_seconds_per_segment
            if draft > deadline_seconds:
                reason += (
                    f" The serial draft pass alone is {draft / 60:.1f} min, "
                    f"so more GPUs cannot help; shorten the film or start earlier."
                )
    else:
        best = min(on_time, key=lambda c: c["usd"])
        reason = (
            f"the {deadline_seconds:.0f} s deadline needs at least {best['gpus_used']} GPUs, "
            f"which costs ${best['usd']:.4f}, over the ${max_usd:.2f} budget; raise the "
            f"budget or relax the deadline."
        )

    out.update(best)
    out["gpus"] = None
    out["reason"] = reason
    return out


def _get_json(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": "shotfarm-quote"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _price_block(
    prices: dict[str, float] | None,
    symbols: tuple[str, ...] | list[str],
    base_url: str,
    timeout: float,
) -> dict:
    """Live prices plus when and where they came from, or an error and none.

    Offline is a feature, not an edge case: a quote that fails because a ticker
    was down would block a render, and USD alone is still a usable estimate.
    """
    source = f"{base_url.rstrip('/')}/api/v3/ticker/price"
    if prices is not None:
        return {
            "source": source,
            "prices": {str(k).upper(): float(v) for k, v in prices.items()},
            "prices_at": _now_iso(),
            "prices_error": None,
        }
    try:
        return {
            "source": source,
            "prices": fetch_prices(symbols, base_url, timeout),
            "prices_at": _now_iso(),
            "prices_error": None,
        }
    except Exception as exc:  # any failure degrades to USD-only, never to a crash
        return {
            "source": source,
            "prices": {},
            "prices_at": None,
            "prices_error": f"{type(exc).__name__}: {exc}",
        }


def _parallel_plan(
    n_segments: int, gpus: int, seconds_per_segment: float, cold_start_seconds: float
) -> tuple[int, float, float]:
    """Split the shots into batches over the nodes we actually rent.

    Renting more nodes than shots is waste, so the used count caps at the shot
    count; nodes we never ask boot cost nothing.
    """
    used = min(gpus, n_segments)
    batches = math.ceil(n_segments / used)
    wall = cold_start_seconds + batches * seconds_per_segment
    gpu_seconds = used * cold_start_seconds + n_segments * seconds_per_segment
    return used, wall, gpu_seconds


def _cost_cell(
    strategy: str,
    gpus_used: int,
    wall_seconds: float,
    gpu_seconds: float,
    usd_per_gpu_hour: float,
    prices: dict[str, float],
) -> dict:
    """One row of the comparison table: time, USD, and the same money in tokens."""
    # Nosana adds a 10% network fee on top of the job price (from 10 Dec 2026).
    usd = gpu_seconds / 3600.0 * usd_per_gpu_hour * (1 + NOSANA_NETWORK_FEE)
    tokens = {}
    for sym, price in prices.items():
        if price > 0:
            tokens[sym.upper().removesuffix("USDT").lower()] = round(usd / price, 6)
    return {
        "strategy": strategy,
        "gpus_used": gpus_used,
        "wall_seconds": round(wall_seconds, 1),
        "wall_minutes": round(wall_seconds / 60.0, 2),
        "gpu_seconds": round(gpu_seconds, 1),
        "usd": round(usd, 4),
        **tokens,
    }
