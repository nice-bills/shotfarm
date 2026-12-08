"""A hard spending cap for one render run.

Nosana's default deployment strategy restarts forever, so the safe way to run a
batch is to refuse work *before* it can overspend. This is a local ledger: it
cannot stop a node that is already booting, so the cap is a ceiling on what we
ask for, never a refund.
"""
from __future__ import annotations

import threading

_EPS = 1e-9  # dollars; lets a charge that lands exactly on the cap through


class BudgetExceeded(RuntimeError):
    """The next charge would take the run over its cap."""

    def __init__(self, requested_usd: float, spent_usd: float, max_usd: float, what: str = ""):
        self.requested_usd = requested_usd
        self.spent_usd = spent_usd
        self.max_usd = max_usd
        super().__init__(
            f"budget cap ${max_usd:.4f} would be exceeded: spent ${spent_usd:.4f} "
            f"+ ${requested_usd:.4f} requested"
            + (f" for {what}" if what else "")
        )


class Budget:
    """Thread-safe ledger: workers charge GPU time, the ledger says yes or no.

    A node bills from the moment it boots, so every charge adds the one-off cold
    start: call ``charge`` once per node lifetime, with its compute seconds.
    """

    def __init__(self, max_usd: float, usd_per_gpu_hour: float = 0.48,
                 cold_start_seconds: float = 0.0):
        if max_usd < 0:
            raise ValueError("max_usd must be >= 0")
        if usd_per_gpu_hour <= 0:
            raise ValueError("usd_per_gpu_hour must be > 0")
        if cold_start_seconds < 0:
            raise ValueError("cold_start_seconds must be >= 0")
        self.max_usd = float(max_usd)
        self.usd_per_gpu_hour = float(usd_per_gpu_hour)
        self.cold_start_seconds = float(cold_start_seconds)
        self._spent = 0.0
        self._lock = threading.Lock()

    def cost_of(self, gpu_seconds: float) -> float:
        """USD for one node's billed time: compute plus its cold start."""
        if gpu_seconds < 0:
            raise ValueError("gpu_seconds must be >= 0")
        return (gpu_seconds + self.cold_start_seconds) / 3600.0 * self.usd_per_gpu_hour

    def _compute_cost(self, gpu_seconds: float) -> float:
        if gpu_seconds < 0:
            raise ValueError("gpu_seconds must be >= 0")
        return gpu_seconds / 3600.0 * self.usd_per_gpu_hour

    def _add(self, cost: float, what: str = "") -> float:
        """Check-and-add under one lock, so two workers cannot both see the last dollar as free."""
        with self._lock:
            if self._spent + cost > self.max_usd + _EPS:
                raise BudgetExceeded(cost, self._spent, self.max_usd, what)
            self._spent += cost
            return cost

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent

    @property
    def remaining_usd(self) -> float:
        with self._lock:
            return max(self.max_usd - self._spent, 0.0)

    @property
    def exhausted(self) -> bool:
        """True once the cap is reached. The scheduler stops dispatching on this."""
        with self._lock:
            return self._spent >= self.max_usd - _EPS

    def would_exceed(self, extra_gpu_seconds: float) -> bool:
        """True when the next charge would break the cap. Silent, for planning."""
        cost = self.cost_of(extra_gpu_seconds)
        with self._lock:
            return self._spent + cost > self.max_usd + _EPS

    def check(self, extra_gpu_seconds: float) -> float:
        """Raise BudgetExceeded unless the extra fits; return its cost either way. Books nothing."""
        cost = self.cost_of(extra_gpu_seconds)
        with self._lock:
            if self._spent + cost > self.max_usd + _EPS:
                raise BudgetExceeded(cost, self._spent, self.max_usd)
        return cost

    def charge(self, gpu_seconds: float) -> float:
        """Book one node's GPU time (compute plus its cold start) and return the USD spent."""
        return self._add(self.cost_of(gpu_seconds))

    def charge_compute(self, gpu_seconds: float) -> float:
        """Book one finished job's compute alone: a node's boot is charged once, by charge_boot."""
        return self._add(self._compute_cost(gpu_seconds), "a job")

    def charge_boot(self) -> float:
        """Book one rented node's cold start: it bills from the moment `farm up` boots it."""
        return self._add(self.cold_start_seconds / 3600.0 * self.usd_per_gpu_hour, "a node boot")

    def book(self, gpu_seconds: float) -> float:
        """Record time already spent, past the cap if need be: a cap stops new work, it cannot un-bill."""
        cost = self._compute_cost(gpu_seconds)
        with self._lock:
            self._spent += cost
            return cost

    def as_dict(self) -> dict:
        """Snapshot for the render report: the cap, what we spent, what is left."""
        with self._lock:
            return {
                "max_usd": round(self.max_usd, 4),
                "spent_usd": round(self._spent, 4),
                "remaining_usd": round(max(self.max_usd - self._spent, 0.0), 4),
                "usd_per_gpu_hour": self.usd_per_gpu_hour,
                "cold_start_seconds": self.cold_start_seconds,
            }
