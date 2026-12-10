"""The CLI: store specs, the quote subcommand, and what a render report records."""
from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from shotfarm import cli
from tests.mock_node import MockNode
from tests.test_quote_budget import _TickerHandler

ROOT = Path(__file__).resolve().parents[1]
STORY = ROOT / "examples" / "storyboard.yaml"
T = ROOT / "tests" / "templates"
TEMPLATES = {"image": "image.json", "i2v": "i2v.json", "fl2v": "fl2v.json",
             "draft": "i2v.json", "final": "final.json", "draft_pinned": "fl2v.json"}


@pytest.fixture()
def mexc_url():
    """The fake MEXC ticker as a real local server, so the CLI's HTTP path is the real one."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TickerHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _farm(tmp_path: Path, nodes: list[MockNode], **extra) -> Path:
    cfg = {"endpoints": [n.url for n in nodes], "model": "h3",
           "templates": {k: str(T / v) for k, v in TEMPLATES.items()},
           "usd_per_gpu_hour": 0.48, "cold_start_seconds": 240, **extra}
    p = tmp_path / "farm.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


# ------------------------------------------------------------------- stores
def test_store_spec_understands_arweave_and_a_directory():
    assert cli._store_spec(None) == ("local", "")
    assert cli._store_spec("store/") == ("local", "store/")
    assert cli._store_spec("arweave:http://localhost:1984") == ("arweave", "http://localhost:1984")
    with pytest.raises(SystemExit):  # a gateway we cannot guess
        cli._store_spec("arweave:")


def test_arweave_store_needs_our_address(monkeypatch):
    # Without an owner the cache lookup cannot tell our uploads from anyone else's, so refuse.
    monkeypatch.delenv("SHOTFARM_ARWEAVE_OWNER", raising=False)
    with pytest.raises(SystemExit, match="--owner"):
        cli._store("arweave:http://localhost:1984")


# -------------------------------------------------------------------- quote
def test_quote_prints_prices_for_every_strategy(mexc_url, capsys):
    cli.main(["quote", str(STORY), "--gpus", "4", "--draft-seconds", "30", "--base-url", mexc_url])
    q = json.loads(capsys.readouterr().out)
    assert q["segments"] == 6 and q["gpus"] == 4
    assert q["prices"]["NOSUSDT"] == pytest.approx(0.28881) and q["prices_at"]
    assert set(q["strategies"]) == {"sequential", "parallel", "draft-parallel"}
    assert q["strategies"]["draft-parallel"]["gpus_used"] == 4


def test_quote_picks_a_gpu_count_from_deadline_and_budget(mexc_url, capsys):
    cli.main(["quote", str(STORY), "--deadline", "600", "--max-usd", "1.0", "--max-gpus", "8",
              "--base-url", mexc_url])
    r = json.loads(capsys.readouterr().out)
    assert r["gpus"] >= 1 and r["wall_seconds"] <= 600 and r["usd"] <= 1.0


def test_quote_refuses_half_a_plan(mexc_url):
    with pytest.raises(SystemExit, match="together"):
        cli.main(["quote", str(STORY), "--deadline", "600", "--base-url", mexc_url])


# ------------------------------------------------------------------- render
def test_render_records_the_quote_and_stays_inside_the_cap(tmp_path, mexc_url):
    nodes = [MockNode(render_seconds=0.05) for _ in range(2)]
    try:
        farm = _farm(tmp_path, nodes, max_usd=5.0)
        out = tmp_path / "out"
        cli.main(["render", str(STORY), "--farm", str(farm), "--strategy", "parallel", "--gpus", "2",
                  "--store", str(tmp_path / "store"), "--out", str(out), "--base-url", mexc_url])
        rep = json.loads((out / "parallel" / "parallel.report.json").read_text())
        # The quote: prices and when they were read, so a cost shown later can be converted.
        assert rep["quote"]["prices"]["ARUSDT"] == pytest.approx(7.42)
        assert rep["quote"]["prices_at"] and rep["quote"]["strategies"]["parallel"]["gpus_used"] == 2
        # The cap: boots plus every finished job, never over max_usd.
        assert 0 < rep["budget"]["spent_usd"] <= rep["budget"]["max_usd"] == 5.0
        assert (out / "parallel" / "parallel.mp4").exists()
    finally:
        for n in nodes:
            n.close()


def test_default_strategy_with_a_cap_charges_the_draft_pass(tmp_path, mexc_url):
    """draft-parallel is the default: the cap must price it, and the serial drafts must be charged."""
    nodes = [MockNode(render_seconds=0.05) for _ in range(2)]
    try:
        farm = _farm(tmp_path, nodes, max_usd=5.0)
        out = tmp_path / "out"
        cli.main(["render", str(STORY), "--farm", str(farm), "--gpus", "2",
                  "--store", str(tmp_path / "store"), "--out", str(out), "--base-url", mexc_url])
        rep = json.loads((out / "draft-parallel" / "draft-parallel.report.json").read_text())
        assert "draft-parallel" in rep["quote"]["strategies"]
        assert 0 < rep["budget"]["spent_usd"] <= 5.0
    finally:
        for n in nodes:
            n.close()


def test_render_refuses_a_quote_over_max_usd(tmp_path, mexc_url):
    nodes = [MockNode(render_seconds=0.05)]
    try:
        farm = _farm(tmp_path, nodes, max_usd=0.05)  # boots fit, six 5 s segments do not
        with pytest.raises(SystemExit, match="max_usd"):
            cli.main(["render", str(STORY), "--farm", str(farm), "--strategy", "parallel", "--gpus", "1",
                      "--store", str(tmp_path / "store"), "--out", str(tmp_path / "out"),
                      "--base-url", mexc_url])
        assert nodes[0].prompts == 0               # refused before a single GPU job was queued
    finally:
        for n in nodes:
            n.close()


# -------------------------------------------------------------------- check
def test_check_flags_missing_method_nodes_and_saves_object_info(tmp_path, capsys):
    node = MockNode()
    try:
        farm = _farm(tmp_path, [node])
        with pytest.raises(SystemExit) as e:
            cli.main(["check", "--farm", str(farm), "--save", str(tmp_path / "nodes")])
        assert e.value.code == 1
        out = capsys.readouterr().out
        assert "MiniMaxH3AddGuide" in out and "0/1 nodes healthy" in out
        saved = list((tmp_path / "nodes").glob("object_info-*.json"))
        assert len(saved) == 1 and "TextEncode" in json.loads(saved[0].read_text())

        # farm.yaml can name the nodes it needs; then a node that has them passes.
        # (no templates, so check still exits 1, but the node itself is healthy)
        farm = _farm(tmp_path, [node], templates={}, required_nodes=["TextEncode"])
        with pytest.raises(SystemExit):
            cli.main(["check", "--farm", str(farm)])
        assert "1/1 nodes healthy" in capsys.readouterr().out
    finally:
        node.close()


def _farm_endpoints(tmp_path: Path, endpoints: list[str], **extra) -> Path:
    """A farm.yaml with an arbitrary endpoint list (dead URLs included)."""
    cfg = {"endpoints": endpoints, "model": "h3", "required_nodes": ["TextEncode"],
           "usd_per_gpu_hour": 0.48, "cold_start_seconds": 240, **extra}
    p = tmp_path / "farm.yaml"
    p.write_text(yaml.safe_dump(cfg))
    return p


def _closed_port_url() -> str:
    """A localhost URL nothing listens on: connection refused, fast."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def test_check_one_healthy_and_one_dead_node_finishes_in_about_one_wait(tmp_path, capsys):
    """A dead URL is one DOWN node, not an N-fold longer wait or a traceback."""
    node = MockNode()
    try:
        farm = _farm_endpoints(tmp_path, [node.url, _closed_port_url()], templates={})
        started = time.monotonic()
        with pytest.raises(SystemExit) as e:
            cli.main(["check", "--farm", str(farm), "--wait-min", "0.05"])
        elapsed = time.monotonic() - started
        out = capsys.readouterr().out
        assert e.value.code == 1
        assert "1/2 nodes healthy" in out
        assert "DOWN http://127.0.0.1:" in out and node.url in out
        assert elapsed < 30, f"check took {elapsed:.1f}s, far past one --wait-min"
    finally:
        node.close()


def test_check_polls_every_pending_node_against_one_shared_deadline(tmp_path, capsys):
    """Two dead nodes: the old per-node deadline waited 2 x wait-min, not 2x the cost."""
    farm = _farm_endpoints(tmp_path, [_closed_port_url(), _closed_port_url()], templates={})
    started = time.monotonic()
    with pytest.raises(SystemExit) as e:
        cli.main(["check", "--farm", str(farm), "--wait-min", "0.1"])
    elapsed = time.monotonic() - started
    assert e.value.code == 1
    assert "0/2 nodes healthy" in capsys.readouterr().out
    assert elapsed < 9.5, f"check took {elapsed:.1f}s for a 6s deadline: deadlines are per node"


def test_check_reports_a_node_that_answers_health_but_not_object_info(tmp_path, capsys):
    """A node whose /object_info fails is DOWN, not a traceback out of check."""
    class Broken:
        def __init__(self):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    body = b'{"broken": "object_info"}'
                    if self.path.startswith("/system_stats"):
                        body = b'{"ok": true}'
                        self.send_response(200)
                    else:
                        self.send_response(500)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
            threading.Thread(target=self.server.serve_forever, daemon=True).start()

        def close(self):
            self.server.shutdown()
            self.server.server_close()

    node = Broken()
    try:
        farm = _farm_endpoints(tmp_path, [node.url], templates={})
        with pytest.raises(SystemExit) as e:
            cli.main(["check", "--farm", str(farm)])
        out = capsys.readouterr().out
        assert e.value.code == 1
        assert "0/1 nodes healthy" in out
        assert "/object_info failed" in out and "Traceback" not in out
    finally:
        node.close()


def test_check_fails_when_a_template_path_is_missing(tmp_path, capsys):
    """render would die on the first job; check must catch it before the GPUs are paid for."""
    node = MockNode()
    try:
        farm = _farm(tmp_path, [node], required_nodes=["TextEncode"],
                     templates={"final": str(tmp_path / "workflows" / "nope.json")})
        with pytest.raises(SystemExit) as e:
            cli.main(["check", "--farm", str(farm)])
        out = capsys.readouterr().out
        assert e.value.code == 1
        assert "missing template 'final'" in out and "nope.json" in out
        assert "1/1 nodes healthy" in out, "the node itself is fine"
        assert "render will fail" in out
    finally:
        node.close()


def test_check_fails_when_no_templates_are_configured(tmp_path, capsys):
    node = MockNode()
    try:
        farm = _farm(tmp_path, [node], required_nodes=["TextEncode"], templates={})
        with pytest.raises(SystemExit) as e:
            cli.main(["check", "--farm", str(farm)])
        assert e.value.code == 1
        out = capsys.readouterr().out
        assert "no templates configured: render will fail" in out
        assert "1/1 nodes healthy" in out
    finally:
        node.close()
