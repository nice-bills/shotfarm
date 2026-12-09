"""Tests for the MEXC quote and the spending cap.

The ticker is faked on a real local HTTP server rather than mocked in-process,
so the URL, headers and error handling are the ones production will use. The
real MEXC endpoint is hit only when SHOTFARM_LIVE=1, so CI stays offline.
"""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from shotfarm.budget import Budget, BudgetExceeded
from shotfarm.quote import PriceError, fetch_prices, quote, recommend_gpus
from shotfarm.scheduler import Job, run_pool


class _TickerHandler(BaseHTTPRequestHandler):
    """Mimics MEXC /api/v3/ticker/price, plus two deliberate failure modes."""

    prices = {"NOSUSDT": "0.28881", "ARUSDT": "7.42"}

    def log_message(self, fmt, *args):  # keep pytest output clean
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path != "/api/v3/ticker/price":
            return self._send(404, b'{"msg":"not found"}')
        symbol = (parse_qs(url.query).get("symbol") or [""])[0]
        if symbol == "ERRUSDT":
            return self._send(500, b'{"msg":"internal error"}')
        if symbol == "BADUSDT":
            return self._send(200, b"<html>this is not json</html>")
        if symbol in self.prices:
            body = {"symbol": symbol, "price": self.prices[symbol]}
            return self._send(200, json.dumps(body).encode())
        return self._send(400, b'{"code":400,"msg":"Invalid symbol"}')

    def _send(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def mexc_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TickerHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


# ----------------------------- prices -------------------------------------

def test_fetch_prices(mexc_url):
    prices = fetch_prices(("NOSUSDT", "ARUSDT"), base_url=mexc_url)
    assert prices == {"NOSUSDT": 0.28881, "ARUSDT": 7.42}


def test_fetch_prices_http_error(mexc_url):
    with pytest.raises(PriceError, match="ERRUSDT"):
        fetch_prices(("ERRUSDT",), base_url=mexc_url)


def test_fetch_prices_malformed_json(mexc_url):
    with pytest.raises(PriceError, match="BADUSDT"):
        fetch_prices(("BADUSDT",), base_url=mexc_url)


def test_fetch_prices_unknown_symbol(mexc_url):
    with pytest.raises(PriceError, match="NOPEUSDT"):
        fetch_prices(("NOPEUSDT",), base_url=mexc_url)


@pytest.mark.skipif(os.environ.get("SHOTFARM_LIVE") != "1", reason="set SHOTFARM_LIVE=1 for the real MEXC call")
def test_fetch_prices_live():
    prices = fetch_prices(("NOSUSDT", "ARUSDT"))
    assert prices["NOSUSDT"] > 0
    assert prices["ARUSDT"] > 0


# ------------------------------ quote -------------------------------------

@pytest.fixture()
def fixed_prices():
    return {"NOSUSDT": 0.25, "ARUSDT": 5.0}


def test_quote_math_and_tokens(fixed_prices):
    q = quote(24, gpus=4, prices=fixed_prices)
    seq, par = q["strategies"]["sequential"], q["strategies"]["parallel"]

    # One GPU: 240 s boot + 24 x 120 s render.
    assert seq["wall_seconds"] == pytest.approx(3120)
    assert seq["usd"] == pytest.approx(3120 / 3600 * 0.48 * 1.1, abs=1e-4)
    # Four GPUs: six batches, and every node pays its own boot.
    assert par["wall_seconds"] == pytest.approx(960)
    assert par["gpu_seconds"] == pytest.approx(4 * 240 + 2880)
    assert par["usd"] == pytest.approx(3840 / 3600 * 0.48 * 1.1, abs=1e-4)
    assert par["nos"] == pytest.approx(par["usd"] / 0.25, rel=1e-3)
    assert par["ar"] == pytest.approx(par["usd"] / 5.0, rel=1e-3)

    assert q["speedup_vs_sequential"] == pytest.approx(3.25, abs=0.01)
    assert q["fastest"] == "parallel"
    assert q["prices_error"] is None
    assert q["prices_at"]


def test_quote_draft_pass_is_serial(fixed_prices):
    q = quote(24, gpus=8, draft_seconds_per_segment=30, prices=fixed_prices)
    draft = q["strategies"]["draft-parallel"]
    # 240 s boot + 24 x 30 s serial animatic + three parallel batches.
    assert draft["wall_seconds"] == pytest.approx(240 + 720 + 360)
    assert draft["usd"] > q["strategies"]["parallel"]["usd"]


def test_quote_bills_every_node_through_the_serial_draft(fixed_prices):
    q = quote(24, gpus=8, draft_seconds_per_segment=30, prices=fixed_prices)
    par, draft = q["strategies"]["parallel"], q["strategies"]["draft-parallel"]
    # `farm up` boots all eight nodes at once, so the seven waiting for the animatic still bill.
    assert draft["gpu_seconds"] == pytest.approx(par["gpu_seconds"] + 8 * 720)
    assert draft["usd"] == pytest.approx((par["gpu_seconds"] + 8 * 720) / 3600 * 0.48 * 1.1, abs=1e-4)


def test_quote_never_rents_more_nodes_than_shots(fixed_prices):
    q = quote(4, gpus=32, prices=fixed_prices)
    par = q["strategies"]["parallel"]
    assert par["gpus_used"] == 4
    assert par["wall_seconds"] == pytest.approx(360)
    assert par["gpu_seconds"] == pytest.approx(4 * 240 + 4 * 120)


def test_quote_uses_live_prices_when_given_a_server(mexc_url):
    q = quote(6, gpus=2, base_url=mexc_url)
    assert q["prices"]["NOSUSDT"] == pytest.approx(0.28881)
    assert q["prices_at"] and q["source"].startswith(mexc_url)
    assert q["strategies"]["parallel"]["nos"] > 0
    assert q["strategies"]["parallel"]["ar"] > 0


def test_quote_degrades_to_usd_when_prices_fail(mexc_url):
    q = quote(6, gpus=2, symbols=("ERRUSDT",), base_url=mexc_url)
    assert q["prices"] == {}
    assert "ERRUSDT" in q["prices_error"]
    par = q["strategies"]["parallel"]
    assert par["usd"] > 0
    assert "nos" not in par and "ar" not in par


# -------------------------- recommend_gpus --------------------------------

def test_recommend_picks_smallest_working_count(fixed_prices):
    rec = recommend_gpus(24, deadline_seconds=660, max_usd=1.0, max_gpus=32, prices=fixed_prices)
    # 240 + ceil(24/g)*120 <= 660 needs three batches or fewer, so 8 GPUs.
    assert rec["gpus"] == 8
    assert rec["strategy"] == "parallel"
    assert rec["meets_deadline"] and rec["within_budget"]
    assert rec["wall_seconds"] <= 660
    assert rec["usd"] <= 1.0


def test_recommend_fails_on_budget(fixed_prices):
    rec = recommend_gpus(24, deadline_seconds=600, max_usd=0.5, max_gpus=16, prices=fixed_prices)
    assert rec["gpus"] is None
    assert "budget" in rec["reason"]
    assert "8 GPUs" in rec["reason"]


def test_recommend_fails_on_deadline(fixed_prices):
    rec = recommend_gpus(24, deadline_seconds=300, max_usd=10.0, max_gpus=4, prices=fixed_prices)
    assert rec["gpus"] is None
    assert rec["meets_deadline"] is False
    assert "deadline" in rec["reason"]


# ------------------------------ budget ------------------------------------

def test_budget_charges_until_cap():
    budget = Budget(1.0, usd_per_gpu_hour=0.48)
    assert budget.charge(3600) == pytest.approx(0.48)
    assert budget.remaining_usd == pytest.approx(0.52)
    assert budget.would_exceed(3600) is False
    budget.charge(3600)
    assert budget.remaining_usd == pytest.approx(0.04)
    assert budget.would_exceed(3600) is True
    with pytest.raises(BudgetExceeded):
        budget.check(3600)
    with pytest.raises(BudgetExceeded):
        budget.charge(3600)
    assert budget.spent_usd == pytest.approx(0.96)  # a refused charge books nothing


def test_budget_allows_a_charge_exactly_on_the_cap():
    budget = Budget(0.48, usd_per_gpu_hour=0.48)
    assert budget.charge(3600) == pytest.approx(0.48)
    assert budget.remaining_usd == pytest.approx(0.0)


def test_budget_bills_cold_start_with_each_node():
    budget = Budget(10.0, usd_per_gpu_hour=0.48, cold_start_seconds=3600)
    assert budget.cost_of(0) == pytest.approx(0.48)
    assert budget.charge(0) == pytest.approx(0.48)


def test_budget_rejects_nonsense():
    with pytest.raises(ValueError):
        Budget(-1)
    with pytest.raises(ValueError):
        Budget(1.0, usd_per_gpu_hour=0)
    budget = Budget(1.0)
    with pytest.raises(ValueError):
        budget.charge(-5)
    assert isinstance(budget.as_dict(), dict)


def test_budget_is_thread_safe():
    # One gpu-second costs one dollar here, so the cap is exactly ten charges.
    budget = Budget(10.0, usd_per_gpu_hour=3600.0)
    success = []
    refused = []
    lock = threading.Lock()

    def worker():
        for _ in range(10):
            try:
                budget.charge(1)
            except BudgetExceeded:
                with lock:
                    refused.append(1)
            else:
                with lock:
                    success.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(success) == 10
    assert len(refused) == 70
    assert budget.spent_usd == pytest.approx(10.0)
    assert budget.remaining_usd == pytest.approx(0.0)


# --------------------- budget as the scheduler's ledger --------------------
def test_budget_charges_a_boot_once_and_jobs_without_it():
    budget = Budget(10.0, usd_per_gpu_hour=0.48, cold_start_seconds=3600)
    assert budget.charge_boot() == pytest.approx(0.48)          # one rented node, billed from boot
    assert budget.charge_compute(3600) == pytest.approx(0.48)    # its job, without a second cold start
    assert budget.spent_usd == pytest.approx(0.96)


def test_budget_check_books_nothing():
    budget = Budget(1.0, usd_per_gpu_hour=0.48)
    assert budget.check(3600) == pytest.approx(0.48)   # planning only
    assert budget.spent_usd == 0.0


def test_budget_books_time_already_spent():
    # A cap stops the next job; it cannot un-bill the one that just finished.
    budget = Budget(0.01, usd_per_gpu_hour=3600.0)
    budget.book(5)
    assert budget.spent_usd == pytest.approx(5.0) and budget.exhausted
    assert budget.remaining_usd == 0.0


def test_run_pool_stops_dispatching_when_the_cap_is_reached():
    budget = Budget(0.001, usd_per_gpu_hour=3600.0)  # $3.60/hour: any job over ~1 ms breaks it
    ran = []

    def work(ep):
        ran.append(ep)
        time.sleep(0.02)
        return ep

    jobs = [Job(f"j{i}", work) for i in range(10)]
    res = run_pool(jobs, ["ep1", "ep2"], log=lambda *_: None, budget=budget)

    assert len(ran) <= 2                       # no wave of jobs nobody can pay for
    assert "budget cap" in res.stop_reason
    assert res.results                          # the job that finished is still a result
    assert set(res.results) | set(res.failed) == {j.key for j in jobs}
    assert all("budget cap" in why for why in res.failed.values())   # the rest say why they never ran
    assert budget.spent_usd > budget.max_usd and budget.exhausted
