"""The CLI: store specs, the quote subcommand, and what a render report records."""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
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
        farm = _farm(tmp_path, [node], templates={}, required_nodes=["TextEncode"])
        cli.main(["check", "--farm", str(farm)])
        assert "1/1 nodes healthy" in capsys.readouterr().out
    finally:
        node.close()
