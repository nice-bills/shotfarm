"""Tests for nosana/farm.py against a fake Nosana API (no real GPUs, no credits).

    python3 -m pytest -q tests/test_nosana_tool.py

The fake server speaks the endpoints the tool uses — ``/markets/``,
``/templates/{id}``, ``/deployments/create``, ``/deployments``,
``/deployments/{id}`` and ``/deployments/{id}/stop`` — with the shapes recorded
in ``nosana/API_NOTES.md``. Deployments become RUNNING (and their endpoint
``online``) after a few milliseconds, and STOPPING becomes STOPPED, so the real
polling loops are exercised without real waiting.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FARM = ROOT / "nosana" / "farm.py"
KEY = "nosana_test_key_do_not_print"
MARKET_5090 = "6Xt8hgVLLL2PSHC9NtJP8E8oTdA5ZJc95hZEnHcdqKqb"
JOB = {
    "version": "0.1",
    "type": "container",
    "meta": {"trigger": "api", "system_requirements": {"vram_total_mb": 30720}},
    "ops": [{
        "type": "container/run",
        "id": "MiniMaxH3-i2v-comfy",
        "args": {"gpu": True, "image": "docker.io/nosana/comfyui:2.0.11", "expose": 8188},
    }],
}
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class FakeNosana:
    """A small stand-in for https://api.nosana.com."""

    def __init__(self, ready_after: float = 0.03, stop_after: float = 0.03):
        self.ready_after = ready_after
        self.stop_after = stop_after
        self.deployments: dict[str, dict] = {}
        self.created: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.stop_calls: list[str] = []
        self.lock = threading.Lock()
        self._n = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}")

            def _auth_ok(self, public: bool):
                if public:
                    return True
                return self.headers.get("Authorization") == f"Bearer {KEY}"

            def do_GET(self):
                path = self.path.split("?")[0]
                fake.calls.append(("GET", path))
                if path == "/markets/":
                    return self._send(200, fake.markets())
                if path.startswith("/templates/"):
                    return self._send(200, {"id": path.rsplit("/", 1)[-1],
                                            "jobDefinition": json.loads(json.dumps(JOB))})
                if not self._auth_ok(public=False):
                    return self._send(401, {"message": "Unauthorized"})
                if path == "/deployments":
                    return self._send(200, fake.listing(self.path))
                if path.startswith("/deployments/"):
                    dep = fake.get(path.rsplit("/", 1)[-1])
                    return self._send(200, dep) if dep else self._send(404, {"error": "not found"})
                return self._send(404, {"error": "no such route"})

            def do_POST(self):
                path = self.path.split("?")[0]
                fake.calls.append(("POST", path))
                if not self._auth_ok(public=False):
                    return self._send(401, {"message": "Unauthorized"})
                if path == "/deployments/create":
                    body = self._body()
                    err = fake.validate(body)
                    if err:
                        return self._send(400, {"error": err})
                    return self._send(200, fake.create(body))
                if path.endswith("/stop") and path.startswith("/deployments/"):
                    dep = fake.get(path.split("/")[-2])
                    if not dep:
                        return self._send(404, {"error": "not found"})
                    return self._send(200, fake.stop(dep["id"]))
                return self._send(404, {"error": "no such route"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    # -- data -------------------------------------------------------------- #
    def markets(self):
        return [
            {"address": MARKET_5090, "slug": "nvidia-5090", "name": "NVIDIA 5090",
             "type": "PREMIUM", "usd_reward_per_hour": 0.4545, "nodes": []},
            {"address": "Ekro9NTNqLbnMkN7x7y2rY9AeTkazcHj2PPaTxT1Cogz",
             "slug": "nvidia-pro6000", "name": "NVIDIA Pro 6000 SE",
             "type": "PREMIUM", "usd_reward_per_hour": 2.0391, "nodes": []},
        ]

    def new_id(self):
        with self.lock:
            self._n += 1
            n = self._n
        filler = "".join(ALPHABET[(n * 7 + i) % len(ALPHABET)] for i in range(42))
        return "Ke" + filler

    def validate(self, body):
        for field in ("name", "replicas", "timeout", "strategy", "job_definition"):
            if field not in body:
                return f"missing {field}"
        if body["strategy"] != "SIMPLE":
            return f"strategy must be SIMPLE, got {body['strategy']}"
        if body["replicas"] != 1:
            return f"replicas must be 1, got {body['replicas']}"
        if not isinstance(body["timeout"], int) or body["timeout"] < 1:
            return f"timeout must be a whole number of minutes, got {body['timeout']}"
        if body.get("market") != MARKET_5090:
            return f"unexpected market {body.get('market')}"
        ops = body["job_definition"].get("ops") or []
        if not ops:
            return "job_definition has no ops"
        return None

    def create(self, body):
        did = self.new_id()
        self.created.append(body)
        dep = {
            "id": did,
            "name": body["name"],
            "market": body.get("market"),
            "replicas": body["replicas"],
            "timeout": body["timeout"],
            "strategy": body["strategy"],
            "status": "STARTING",
            "endpoints": [{"opId": "MiniMaxH3-i2v-comfy", "port": 8188, "url": "", "online": False}],
            "created_at": "2026-12-07T00:00:00Z",
            "updated_at": "2026-12-07T00:00:00Z",
            "_ready_at": time.monotonic() + self.ready_after,
            "_stop_at": None,
        }
        self.deployments[did] = dep
        return self._public(dep)

    def stop(self, did):
        dep = self.deployments[did]
        self.stop_calls.append(did)
        if dep["status"] not in ("STOPPED", "STOPPING"):
            dep["status"] = "STOPPING"
            dep["_stop_at"] = time.monotonic() + self.stop_after
        return {"status": "STOPPING", "updated_at": "2026-12-07T00:01:00Z"}

    def get(self, did):
        dep = self.deployments.get(did)
        if not dep:
            return None
        if dep["status"] == "STOPPING" and time.monotonic() >= (dep["_stop_at"] or 0):
            dep["status"] = "STOPPED"
            dep["endpoints"][0]["online"] = False
        elif dep["status"] == "STARTING" and time.monotonic() >= (dep["_ready_at"] or 0):
            dep["status"] = "RUNNING"
            dep["endpoints"][0]["url"] = f"https://{did}.node.test"
            dep["endpoints"][0]["online"] = True
        return self._public(dep)

    def _public(self, dep):
        return {k: v for k, v in dep.items() if not k.startswith("_")}

    def listing(self, raw_path):
        want = re.search(r"search=([^&]*)", raw_path)
        items = [self.get(d) for d in list(self.deployments)]
        items = [i for i in items if i]
        if want:
            needle = urllib.parse.unquote(want.group(1)).lower()
            items = [i for i in items if needle in (i["name"] + i["id"]).lower()]
        return items

    def make(self, name: str) -> str:
        """Create a deployment directly, as a crashed `up` would have done."""
        body = {"name": name, "market": MARKET_5090, "replicas": 1, "timeout": 30,
                "strategy": "SIMPLE", "job_definition": JOB}
        dep = self.create(body)
        for _ in range(100):  # let it go RUNNING so stopping is meaningful
            if self.get(dep["id"])["status"] == "RUNNING":
                break
            time.sleep(0.01)
        return dep["id"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def api():
    srv = FakeNosana()
    yield srv
    srv.close()


def run(args, api, tmp_path, key=KEY, timeout=90):
    env = dict(os.environ)
    env.pop("NOSANA_API_KEY", None)
    env.pop("NOSANA_API_BASE", None)
    if key is not None:
        env["NOSANA_API_KEY"] = key
    cmd = [sys.executable, str(FARM), "--api-base", api.base,
           "--state", str(tmp_path / ".deployments.json"),
           "--farm", str(tmp_path / "farm.yaml")] + args
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


def ids_in(stdout: str) -> list[str]:
    m = re.search(r"deployment ids: (.+)", stdout)
    assert m, f"no deployment ids printed:\n{stdout}"
    return m.group(1).split()


# --------------------------------------------------------------------------- #
# dry run
# --------------------------------------------------------------------------- #
def test_dry_run_prints_exact_body_and_calls_nothing(api, tmp_path):
    r = run(["up", "--count", "2", "--timeout-min", "45", "--dry-run"], api, tmp_path)
    assert r.returncode == 0, r.stderr
    assert api.calls == [], f"dry run made calls: {api.calls}"
    assert "POST " + api.base + "/deployments/create" in r.stdout
    bodies = [json.loads(m) for m in re.findall(r"^\{\n.*?^\}", r.stdout, re.S | re.M)]
    assert len(bodies) == 2, r.stdout
    for b in bodies:
        assert b["strategy"] == "SIMPLE"
        assert b["replicas"] == 1
        assert b["timeout"] == 45
        assert b["market"] == MARKET_5090
        assert b["autostart"] is True
        assert b["job_definition"]["ops"][0]["args"]["image"] == "docker.io/nosana/comfyui:2.0.11"
    assert [b["name"] for b in bodies][0] != [b["name"] for b in bodies][1]
    assert not (tmp_path / ".deployments.json").exists()
    assert not (tmp_path / "farm.yaml").exists()


def test_dry_run_down_lists_stops_without_stopping(api, tmp_path):
    did = api.make("shotfarm-20261207t1200-abc123-1")
    (tmp_path / ".deployments.json").write_text(json.dumps({
        "name_prefix": "shotfarm",
        "deployments": [{"id": did, "name": "shotfarm-20261207t1200-abc123-1",
                         "status": "RUNNING", "url": ""}],
    }))
    r = run(["down", "--dry-run"], api, tmp_path)
    assert r.returncode == 0, r.stderr
    assert f"POST {api.base}/deployments/{did}/stop" in r.stdout
    assert api.stop_calls == []


# --------------------------------------------------------------------------- #
# up -> status -> down
# --------------------------------------------------------------------------- #
def test_up_status_down(api, tmp_path):
    r = run(["up", "--count", "2", "--timeout-min", "45", "--wait-min", "1",
             "--poll-seconds", "0.05"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    ids = ids_in(r.stdout)
    assert len(ids) == 2 and len(set(ids)) == 2
    assert "healthy" in r.stdout

    # What actually went to the API.
    assert len(api.created) == 2
    for body in api.created:
        assert body["strategy"] == "SIMPLE"
        assert body["replicas"] == 1
        assert body["timeout"] == 45
        assert body["market"] == MARKET_5090
        assert body["name"].startswith("shotfarm-")

    state = json.loads((tmp_path / ".deployments.json").read_text())
    assert sorted(d["id"] for d in state["deployments"]) == sorted(ids)

    farm = yaml.safe_load((tmp_path / "farm.yaml").read_text())
    assert len(farm["endpoints"]) == 2
    assert all(e.startswith("https://") and e.endswith(".node.test") for e in farm["endpoints"])
    assert {d["id"] for d in farm["deployments"]} == set(ids)

    s = run(["status"], api, tmp_path)
    assert s.returncode == 0, s.stderr
    for did in ids:
        assert did in s.stdout
    assert "online" in s.stdout

    d = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert d.returncode == 0, d.stdout + d.stderr
    assert "all stopped" in d.stdout
    assert sorted(api.stop_calls) == sorted(ids)
    assert all(api.get(i)["status"] == "STOPPED" for i in ids)
    assert yaml.safe_load((tmp_path / "farm.yaml").read_text())["endpoints"] == []


def test_down_is_idempotent(api, tmp_path):
    r = run(["up", "--count", "1", "--wait-min", "1", "--poll-seconds", "0.05"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    ids = ids_in(r.stdout)

    first = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert first.returncode == 0, first.stderr
    stops_after_first = len(api.stop_calls)

    second = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert second.returncode == 0, second.stderr
    assert "all stopped" in second.stdout
    assert len(api.stop_calls) == stops_after_first, "second down must not re-stop"

    third = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert third.returncode == 0
    assert all(api.get(i)["status"] == "STOPPED" for i in ids)


def test_down_after_crash_mid_up(api, tmp_path):
    """A crash after create but before the id was saved must not leak a GPU."""
    leaked = [api.make(f"shotfarm-20261207t1200-crash0-{i}") for i in (1, 2, 3)]
    # Only the first one made it into the record, as if the process died after it.
    (tmp_path / ".deployments.json").write_text(json.dumps({
        "name_prefix": "shotfarm",
        "deployments": [{"id": leaked[0], "name": "shotfarm-20261207t1200-crash0-1",
                         "status": "RUNNING", "url": ""}],
    }))

    r = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sorted(api.stop_calls) == sorted(leaked), r.stdout
    assert all(api.get(i)["status"] == "STOPPED" for i in leaked)
    for did in leaked:
        assert did in r.stdout  # printed as proof of work


def test_down_ignores_other_peoples_deployments(api, tmp_path):
    other = api.make("my-other-project-1")
    mine = api.make("shotfarm-20261207t1200-mine-1")
    r = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert api.stop_calls == [mine]
    assert api.get(other)["status"] == "RUNNING"


# --------------------------------------------------------------------------- #
# safety rails
# --------------------------------------------------------------------------- #
def test_missing_key_is_refused(api, tmp_path):
    r = run(["up", "--count", "1"], api, tmp_path, key=None)
    assert r.returncode != 0
    assert "NOSANA_API_KEY" in (r.stdout + r.stderr)
    assert api.calls == []


def test_key_is_never_printed(api, tmp_path):
    r = run(["up", "--count", "1", "--wait-min", "1", "--poll-seconds", "0.05"], api, tmp_path)
    d = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], api, tmp_path)
    out = r.stdout + r.stderr + d.stdout + d.stderr
    assert KEY not in out
    assert KEY not in (tmp_path / ".deployments.json").read_text()
    assert KEY not in (tmp_path / "farm.yaml").read_text()


def test_budget_guard_refuses_expensive_run(api, tmp_path):
    # 8 GPUs for 60 min on the 5090 market is ~$3.6; the guard is set just below.
    r = run(["up", "--count", "8", "--timeout-min", "60", "--max-usd", "1"], api, tmp_path)
    assert r.returncode == 2
    assert "exceeds --max-usd" in r.stdout
    assert api.created == []
    assert all(path == "/markets/" for _, path in api.calls), api.calls


def test_unknown_market_is_rejected(api, tmp_path):
    r = run(["up", "--count", "1", "--market", "nvidia-h9999"], api, tmp_path)
    assert r.returncode != 0
    assert "unknown market" in (r.stdout + r.stderr)
    assert api.created == []
