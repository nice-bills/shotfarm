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

import importlib.util
import json
import os
import re
import signal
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
FIXTURES = ROOT / "tests" / "fixtures"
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
    """A small stand-in for https://api.nosana.com.

    Optional failures, for the safety-rail tests: ``create_delay`` (reply later
    than the client's timeout), ``create_response="html"`` (the deployment is
    created, the reply is not JSON), ``get_error`` (every GET of one deployment
    fails), ``never_ready`` (stays STARTING), ``price_missing`` (the market list
    has no USD price) and ``stop_error`` (every stop is refused).

    Per-deployment failure, for the partial-failure tests: ``fail_suffixes``
    keeps any deployment whose name ends with one of them STARTING, and its
    ``/events`` returns ``fail_errors`` (default: ``job_errors``).
    ``events_payload`` serves a recorded reply (``tests/fixtures/``) as-is, and
    ``active_jobs`` is what every deployment reports it is running.
    """

    def __init__(self, ready_after: float = 0.03, stop_after: float = 0.03, *,
                 create_delay: float = 0.0, create_response: str = "json",
                 get_error: bool = False, never_ready: bool = False,
                 price_missing: bool = False, stop_error: bool = False,
                 job_errors: list[str] | None = None,
                 fail_suffixes: tuple[str, ...] = (), fail_errors: list[str] | None = None,
                 events_payload: dict | None = None, active_jobs: int = 0):
        self.ready_after = ready_after
        self.stop_after = stop_after
        self.create_delay = create_delay
        self.create_response = create_response
        self.get_error = get_error
        self.never_ready = never_ready
        self.price_missing = price_missing
        self.stop_error = stop_error
        self.job_errors = job_errors or []
        self.fail_suffixes = tuple(fail_suffixes)
        self.fail_errors = fail_errors
        self.events_payload = events_payload
        self.active_jobs = active_jobs
        self.deployments: dict[str, dict] = {}
        self.created: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.stop_calls: list[str] = []
        self.stop_attempts = 0
        self.lock = threading.Lock()
        self._n = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _write(self, code, raw, content_type):
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client timed out and closed the socket

            def _send(self, code, obj):
                self._write(code, json.dumps(obj).encode(), "application/json")

            def _send_raw(self, code, raw, content_type="text/html"):
                self._write(code, raw, content_type)

            def _send_garbage(self):
                try:
                    self.wfile.write(b"this is not an HTTP response\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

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
                if path.startswith("/deployments/") and path.endswith("/events"):
                    if fake.events_payload is not None:
                        return self._send(200, fake.events_payload)
                    did = path.split("/")[2]
                    return self._send(200, {"events": [
                        {"category": "Deployment", "deploymentId": did,
                         "type": "JOB_LIST_ERROR", "message": m,
                         "created_at": "2026-12-09T20:48:00.743Z", "tx": ""}
                        for m in fake.errors_for(did)],
                        "pagination": {"cursor_next": None, "cursor_prev": None,
                                       "total_items": len(fake.errors_for(did))}})
                if path.startswith("/deployments/"):
                    if fake.get_error:
                        return self._send(500, {"error": "internal"})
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
                    dep = fake.create(body)
                    if fake.create_delay:
                        time.sleep(fake.create_delay)
                    if fake.create_response == "html":
                        return self._send_raw(200, b"<html>gateway timeout</html>")
                    if fake.create_response == "garbage":
                        return self._send_garbage()
                    return self._send(200, dep)
                if path.endswith("/stop") and path.startswith("/deployments/"):
                    fake.stop_attempts += 1
                    if fake.stop_error:
                        return self._send(500, {"error": "cannot stop"})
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
        usd = None if self.price_missing else 0.4545
        return [
            {"address": MARKET_5090, "slug": "nvidia-5090", "name": "NVIDIA 5090",
             "type": "PREMIUM", "usd_reward_per_hour": usd, "nodes": []},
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
        elif (dep["status"] == "STARTING" and not self.never_ready
              and not self.failing(dep)
              and time.monotonic() >= (dep["_ready_at"] or 0)):
            dep["status"] = "RUNNING"
            dep["endpoints"][0]["url"] = f"https://{did}.node.test"
            dep["endpoints"][0]["online"] = True
        return self._public(dep)

    def failing(self, dep) -> bool:
        """True when this deployment is meant to stay unhealthy."""
        return any(str(dep.get("name") or "").endswith(s) for s in self.fail_suffixes)

    def errors_for(self, did) -> list[str]:
        dep = self.deployments.get(did)
        if self.fail_errors is not None and dep and self.failing(dep):
            return list(self.fail_errors)
        return list(self.job_errors)

    def _public(self, dep):
        out = {k: v for k, v in dep.items() if not k.startswith("_")}
        out["active_jobs"] = self.active_jobs
        return out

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
def fake():
    """Factory for fake Nosana APIs; every server is closed at the end."""
    servers: list[FakeNosana] = []

    def make(**kw) -> FakeNosana:
        srv = FakeNosana(**kw)
        servers.append(srv)
        return srv

    yield make
    for srv in servers:
        srv.close()


@pytest.fixture
def api(fake):
    return fake()


@pytest.fixture(scope="module")
def farm_module():
    """nosana/farm.py as a module, for the unit tests that do not need a process."""
    spec = importlib.util.spec_from_file_location("shotfarm_farm_under_test", FARM)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def real_events_payload() -> dict:
    return json.loads((FIXTURES / "nosana_events.json").read_text())


def command(args, api, tmp_path, key=KEY):
    """The argv and environment for one farm.py run against the fake API."""
    env = dict(os.environ)
    env.pop("NOSANA_API_KEY", None)
    env.pop("NOSANA_API_BASE", None)
    if key is not None:
        env["NOSANA_API_KEY"] = key
    cmd = [sys.executable, str(FARM), "--api-base", api.base,
           "--state", str(tmp_path / ".deployments.json"),
           "--farm", str(tmp_path / "farm.yaml")] + args
    return cmd, env


def run(args, api, tmp_path, key=KEY, timeout=90):
    cmd, env = command(args, api, tmp_path, key=key)
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


def ids_in(stdout: str) -> list[str]:
    m = re.search(r"deployment ids: (.+)", stdout)
    assert m, f"no deployment ids printed:\n{stdout}"
    return m.group(1).split()


def wait_for(predicate, timeout=10.0, interval=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def all_stopped(api, ids) -> bool:
    return all(api.get(i) and api.get(i)["status"] in ("STOPPED", "ARCHIVED") for i in ids)


# --------------------------------------------------------------------------- #
# dry run
# --------------------------------------------------------------------------- #
def test_dry_run_prints_exact_body_and_calls_nothing(api, tmp_path):
    r = run(["up", "--count", "2", "--timeout-min", "60", "--dry-run"], api, tmp_path)
    assert r.returncode == 0, r.stderr
    assert api.calls == [], f"dry run made calls: {api.calls}"
    assert "POST " + api.base + "/deployments/create" in r.stdout
    bodies = [json.loads(m) for m in re.findall(r"^\{\n.*?^\}", r.stdout, re.S | re.M)]
    assert len(bodies) == 2, r.stdout
    for b in bodies:
        assert b["strategy"] == "SIMPLE"
        assert b["replicas"] == 1
        assert b["timeout"] == 60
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
    r = run(["up", "--count", "2", "--timeout-min", "60", "--wait-min", "1",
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
        assert body["timeout"] == 60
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


# --------------------------------------------------------------------------- #
# farm.yaml is merged, never overwritten (C1)
# --------------------------------------------------------------------------- #
FARM_CONFIG = """# My farm config: every key here must survive up and down.
usd_per_gpu_hour: 0.48
cold_start_seconds: 240
model: minimax-h3
max_usd: 12.5
endpoints:
  - https://old.node.test

# Workflows. Do not lose this comment either.
templates:
  final: workflows/h3_addguide_final.json
"""
KEPT = ("usd_per_gpu_hour", "cold_start_seconds", "model", "max_usd", "templates")


def test_up_then_down_keeps_every_other_farm_key(fake, tmp_path):
    srv = fake()
    farm_path = tmp_path / "farm.yaml"
    farm_path.write_text(FARM_CONFIG)

    r = run(["up", "--count", "2", "--wait-min", "1", "--poll-seconds", "0.05"], srv, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    cfg = yaml.safe_load(farm_path.read_text())
    assert cfg["usd_per_gpu_hour"] == 0.48
    assert cfg["cold_start_seconds"] == 240
    assert cfg["model"] == "minimax-h3"
    assert cfg["max_usd"] == 12.5
    assert cfg["templates"] == {"final": "workflows/h3_addguide_final.json"}
    assert len(cfg["endpoints"]) == 2
    assert "https://old.node.test" not in cfg["endpoints"]
    text = farm_path.read_text()
    assert "# My farm config" in text
    assert "Do not lose this comment either." in text

    d = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], srv, tmp_path)
    assert d.returncode == 0, d.stdout + d.stderr
    cfg2 = yaml.safe_load(farm_path.read_text())
    assert cfg2["endpoints"] == []
    for key in KEPT:
        assert cfg2[key] == cfg[key], key
    assert "# My farm config" in farm_path.read_text()


# --------------------------------------------------------------------------- #
# GPUs are stopped on every failure path (C2, C3)
# --------------------------------------------------------------------------- #
def test_up_api_error_while_polling_keeps_tracking_and_stops(fake, tmp_path):
    """A failing health poll must not drop a billing deployment from tracking."""
    srv = fake(get_error=True, never_ready=True)
    r = run(["up", "--count", "2", "--wait-min", "0.02", "--poll-seconds", "0.05"], srv, tmp_path)

    assert r.returncode == 2, r.stdout + r.stderr
    ids = ids_in(r.stdout)
    assert len(ids) == 2
    assert "did not come online" in r.stdout
    assert "last API error" in r.stdout
    assert "(0)" not in r.stdout, "an API error must not be appended to the status"

    state = json.loads((tmp_path / ".deployments.json").read_text())
    assert sorted(d["id"] for d in state["deployments"]) == sorted(ids)
    assert all(" (" not in d["status"] for d in state["deployments"]), \
        f"an API error was written into a recorded status: {state['deployments']}"
    assert wait_for(lambda: all_stopped(srv, ids)), [srv.get(i) for i in ids]
    assert sorted(srv.stop_calls) == sorted(ids)


def test_up_create_timeout_stops_the_deployment_it_may_have_created(fake, tmp_path):
    """The reply times out, but the deployment exists: it must not keep billing."""
    srv = fake(create_delay=0.6)
    r = run(["up", "--count", "1", "--wait-min", "0.05", "--api-timeout", "0.2",
             "--poll-seconds", "0.02"], srv, tmp_path)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "error creating" in r.stdout
    assert "found unrecorded deployment" in r.stdout
    created = list(srv.deployments)
    assert created, "the fake should have created it before the reply timed out"
    assert wait_for(lambda: all_stopped(srv, created)), [srv.get(i) for i in created]
    assert sorted(srv.stop_calls) == sorted(created)


def test_up_non_json_create_response_stops_the_deployment(fake, tmp_path):
    """A proxy page instead of JSON is an API error, and the GPU still stops."""
    srv = fake(create_response="html")
    r = run(["up", "--count", "1", "--wait-min", "0.05", "--poll-seconds", "0.02"], srv, tmp_path)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "non-JSON response" in r.stdout
    created = list(srv.deployments)
    assert created
    assert wait_for(lambda: all_stopped(srv, created)), [srv.get(i) for i in created]
    assert sorted(srv.stop_calls) == sorted(created)


def test_up_ctrl_c_stops_every_deployment(fake, tmp_path):
    """SIGINT during the health wait must stop what this run created."""
    srv = fake(never_ready=True)
    cmd, env = command(["up", "--count", "2", "--wait-min", "5", "--poll-seconds", "5"],
                       srv, tmp_path)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=env)
    out = ""
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            out += line
            if "deployment ids:" in line:
                break
        assert "deployment ids:" in out, out
        proc.send_signal(signal.SIGINT)
        rest, _ = proc.communicate(timeout=60)
        out += rest or ""
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == 130, out
    ids = ids_in(out)
    assert len(ids) == 2
    assert len(srv.created) == 2
    assert wait_for(lambda: all_stopped(srv, ids)), [srv.get(i) for i in ids]
    assert sorted(srv.stop_calls) == sorted(ids)


# --------------------------------------------------------------------------- #
# the cost guard fails closed (C4)
# --------------------------------------------------------------------------- #
def test_cost_guard_falls_back_to_the_builtin_price(fake, tmp_path):
    srv = fake(price_missing=True)
    r = run(["up", "--count", "8", "--timeout-min", "60", "--max-usd", "1"], srv, tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "built-in price table" in r.stdout
    assert "exceeds --max-usd" in r.stdout
    assert srv.created == []


def test_max_usd_zero_no_longer_disables_the_guard(fake, tmp_path):
    srv = fake()
    r = run(["up", "--count", "1", "--timeout-min", "60", "--max-usd", "0"], srv, tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "exceeds --max-usd 0.00" in r.stdout
    assert srv.created == []


def test_no_cost_guard_is_an_explicit_opt_out(fake, tmp_path):
    srv = fake(price_missing=True)
    r = run(["up", "--count", "1", "--wait-min", "1", "--poll-seconds", "0.05",
             "--max-usd", "0.01", "--no-cost-guard"], srv, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cost guard disabled" in r.stdout
    assert len(srv.created) == 1


# --------------------------------------------------------------------------- #
# a custom --prefix is recorded so `down` finds it (C5)
# --------------------------------------------------------------------------- #
def test_custom_prefix_is_recorded_and_down_finds_unrecorded_ones(fake, tmp_path):
    srv = fake()
    r = run(["up", "--prefix", "foo", "--count", "1", "--wait-min", "1",
             "--poll-seconds", "0.05"], srv, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    ids = ids_in(r.stdout)
    assert srv.created[0]["name"].startswith("foo-")
    state = json.loads((tmp_path / ".deployments.json").read_text())
    assert "foo" in state["prefixes"]

    leaked = srv.make("foo-20261207t1200-crash-9")
    d = run(["down", "--wait-seconds", "10", "--poll-seconds", "0.05"], srv, tmp_path)
    assert d.returncode == 0, d.stdout + d.stderr
    assert sorted(srv.stop_calls) == sorted(ids + [leaked])


def test_failed_stop_is_retried_and_reported(fake, tmp_path):
    """A refused stop is retried, then reported as a failure, never hidden."""
    srv = fake(create_response="html", stop_error=True)
    r = run(["up", "--count", "1", "--wait-min", "0.05", "--poll-seconds", "0.02"],
            srv, tmp_path)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "STOP FAILED after 3 attempts" in r.stdout
    assert "at least one deployment could not be stopped" in r.stdout
    assert srv.stop_attempts == 3, f"stop was attempted {srv.stop_attempts} times"


def test_up_malformed_http_response_stops_the_deployment(fake, tmp_path):
    """Bytes that are not HTTP at all are an API error too, not a traceback."""
    srv = fake(create_response="garbage")
    r = run(["up", "--count", "1", "--wait-min", "0.05", "--poll-seconds", "0.02"],
            srv, tmp_path)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "cannot reach" in r.stdout
    assert "Traceback" not in r.stdout + r.stderr
    created = list(srv.deployments)
    assert created
    assert wait_for(lambda: all_stopped(srv, created)), [srv.get(i) for i in created]
    assert sorted(srv.stop_calls) == sorted(created)


def test_a_market_with_no_price_anywhere_is_refused(fake, tmp_path):
    """No live price and no built-in one: refuse instead of running blind."""
    srv = fake()
    srv.markets = lambda: [{
        "address": "UnknownMarketAddress111111111111111111111111",
        "slug": "mystery-gpu", "name": "Mystery GPU", "type": "PREMIUM",
        "usd_reward_per_hour": None, "nodes": [],
    }]
    r = run(["up", "--count", "1", "--market", "mystery-gpu"], srv, tmp_path)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "no USD price" in r.stdout
    assert srv.created == []


def test_timeout_below_the_credit_minimum_is_refused(api, tmp_path):
    r = run(["up", "--count", "1", "--timeout-min", "30", "--dry-run"], api, tmp_path)
    assert r.returncode == 2
    assert "at least 3000 s" in r.stdout + r.stderr
    assert api.created == []


def test_up_gives_up_fast_on_nosana_job_errors_and_stops(fake, tmp_path):
    msg = "Credit-paid jobs must have a timeout of at least 3000 seconds; 1800 was requested."
    srv = fake(never_ready=True, job_errors=[msg, msg])
    r = run(["up", "--count", "1", "--timeout-min", "60", "--wait-min", "5",
             "--poll-seconds", "0.05"], srv, tmp_path, timeout=30)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "failed on Nosana" in r.stdout and "3000 seconds" in r.stdout
    assert len(srv.stop_calls) == 1


def test_image_override_replaces_only_the_container_image(api, tmp_path):
    img = "ghcr.io/nice-bills/shotfarm-comfyui:0.47.0-1"
    r = run(["up", "--count", "1", "--image", img, "--dry-run"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert img in r.stdout and "nosana/comfyui:2.0.11" not in r.stdout
    assert "minimax_h3_fl2v_turbo_8step" in r.stdout  # models untouched


def test_image_override_accepts_a_digest_reference(api, tmp_path):
    """Deploying by digest is the only reproducible choice: the tag can move."""
    img = ("ghcr.io/nice-bills/shotfarm-comfyui@sha256:"
           "96d51541a6b8ead6803c8a7db93608c011ee6c2b9ac1224b85c17fdf739691db")
    r = run(["up", "--count", "1", "--image", img, "--dry-run"], api, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    bodies = [json.loads(m) for m in re.findall(r"^\{\n.*?^\}", r.stdout, re.S | re.M)]
    assert len(bodies) == 1, r.stdout
    assert bodies[0]["job_definition"]["ops"][0]["args"]["image"] == img
    assert "nosana/comfyui:2.0.11" not in r.stdout


# --------------------------------------------------------------------------- #
# the give-up rule needs the same message twice (round-2 finding 5)
# --------------------------------------------------------------------------- #
def test_api_errors_parses_the_real_reply(fake, farm_module):
    """Parsed against the events a real deployment returned, not a guess."""
    srv = fake(events_payload=real_events_payload())
    did = srv.make("shotfarm-20261209t2048-real0-1")
    messages = farm_module.Api(srv.base, KEY).errors(did)

    assert len(messages) == 4, messages
    assert len(set(messages)) == 1, messages
    assert messages[0].startswith("Error Failed to list job batch")
    assert "3000 seconds" in messages[0]
    # The rule: the same text at least twice, and it is the text that is reported.
    assert farm_module.repeated_error(messages) == messages[0]


def test_repeated_error_ignores_different_messages(farm_module):
    assert farm_module.repeated_error([]) is None
    assert farm_module.repeated_error(["a", "b"]) is None
    assert farm_module.repeated_error(["", ""]) is None
    assert farm_module.repeated_error(["a", "b", "b"]) == "b"
    assert farm_module.repeated_error(["b", "a", "b", "a"]) == "b"  # newest repeat first


def test_two_different_errors_do_not_abandon_the_run(fake, tmp_path):
    srv = fake(never_ready=True, job_errors=["node is joining", "no job slot right now"])
    r = run(["up", "--count", "1", "--timeout-min", "60", "--wait-min", "0.05",
             "--poll-seconds", "0.02"], srv, tmp_path, timeout=30)

    assert r.returncode == 2, r.stdout + r.stderr
    assert "did not come online" in r.stdout
    assert "failed on Nosana" not in r.stdout
    assert len(srv.stop_calls) == 1


def test_error_check_is_skipped_while_a_job_is_active(fake, tmp_path):
    """Active jobs mean the GPU is working: old errors are not a reason to stop."""
    msg = "Credit-paid jobs must have a timeout of at least 3000 seconds; 1800 was requested."
    srv = fake(never_ready=True, job_errors=[msg, msg], active_jobs=1)
    r = run(["up", "--count", "1", "--timeout-min", "60", "--wait-min", "0.05",
             "--poll-seconds", "0.02"], srv, tmp_path, timeout=30)

    assert r.returncode == 2, r.stdout + r.stderr
    assert "did not come online" in r.stdout
    assert "failed on Nosana" not in r.stdout and "giving up" not in r.stdout
    assert len(srv.stop_calls) == 1


# --------------------------------------------------------------------------- #
# a partially failed run stops everything unless --keep-partial (finding 4)
# --------------------------------------------------------------------------- #
PARTIAL_MSG = "Error Failed to list job batch: no node has a free GPU slot."


def test_partial_failure_stops_every_deployment_from_the_run(fake, tmp_path):
    """One healthy, one broken: the default loses the run rather than bill for it."""
    srv = fake(fail_suffixes=("-2",), fail_errors=[PARTIAL_MSG, PARTIAL_MSG])
    r = run(["up", "--count", "2", "--wait-min", "1", "--poll-seconds", "0.02"],
            srv, tmp_path)

    assert r.returncode == 2, r.stdout + r.stderr
    ids = ids_in(r.stdout)
    assert len(ids) == 2
    assert "still billing" not in r.stdout
    assert "pass --keep-partial" in r.stdout
    assert wait_for(lambda: all_stopped(srv, ids)), [srv.get(i) for i in ids]
    assert sorted(srv.stop_calls) == sorted(ids)
    # No dead endpoint is left in farm.yaml either.
    assert yaml.safe_load((tmp_path / "farm.yaml").read_text())["endpoints"] == []


def test_one_failed_deployment_ends_the_wait_early(fake, tmp_path):
    """Without --keep-partial everything is stopped anyway, so waiting only bills the others."""
    srv = fake(never_ready=True, fail_suffixes=("-2",), fail_errors=[PARTIAL_MSG, PARTIAL_MSG])
    t0 = time.monotonic()
    r = run(["up", "--count", "2", "--wait-min", "5", "--poll-seconds", "0.02"], srv, tmp_path,
            timeout=60)
    assert r.returncode == 2, r.stdout + r.stderr
    assert time.monotonic() - t0 < 30, "waited out --wait-min after a failure"
    assert sorted(srv.stop_calls) == sorted(ids_in(r.stdout))
    assert "1 other deployment(s)" in r.stdout and "pass --keep-partial" in r.stdout


def test_keep_partial_leaves_the_healthy_deployment_billing_and_says_so(fake, tmp_path):
    srv = fake(fail_suffixes=("-2",), fail_errors=[PARTIAL_MSG, PARTIAL_MSG])
    r = run(["up", "--count", "2", "--wait-min", "1", "--poll-seconds", "0.02",
             "--keep-partial"], srv, tmp_path)

    assert r.returncode == 2, r.stdout + r.stderr
    ids = ids_in(r.stdout)
    assert len(ids) == 2
    assert "1 healthy deployment(s) are still billing; run `down` when done" in r.stdout
    assert len(srv.stop_calls) == 1, srv.stop_calls
    kept = [i for i in ids if i not in srv.stop_calls]
    assert len(kept) == 1 and srv.get(kept[0])["status"] == "RUNNING"
    farm = yaml.safe_load((tmp_path / "farm.yaml").read_text())
    assert farm["endpoints"] == [f"https://{kept[0]}.node.test"]
