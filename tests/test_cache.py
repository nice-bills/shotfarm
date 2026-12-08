"""Content-addressed shots: keys, stores, cached rendering, and editing one shot.

Everything runs on mock nodes and a temp directory, so no GPUs and no network.
"""
from __future__ import annotations

import itertools
import shutil
import threading
import time
from pathlib import Path

import pytest

from shotfarm import manifest, media
from shotfarm.cache import Cache
from shotfarm.graph import node_key, template_hash
from shotfarm.storyboard import load
from shotfarm.store import LocalStore, NullStore
from shotfarm.strategies import STRATEGIES, Renderer, Templates, finish
from tests.mock_node import MockNode

ROOT = Path(__file__).resolve().parents[1]
T = ROOT / "tests" / "templates"
TEMPLATES = Templates(image=str(T / "image.json"), i2v=str(T / "i2v.json"), fl2v=str(T / "fl2v.json"),
                      draft=str(T / "i2v.json"), final=str(T / "final.json"), draft_pinned=str(T / "fl2v.json"))
RENDER = 0.3
_runs = itertools.count()
quiet = lambda *_: None  # noqa: E731


@pytest.fixture
def nodes():
    ns = [MockNode(render_seconds=RENDER) for _ in range(6)]
    yield ns
    for n in ns:
        n.close()


def jobs_sent(nodes) -> int:
    return sum(n.prompts for n in nodes)


def render(strategy, nodes, workdir, store) -> dict:
    """Render the 6-shot example into `store` and return the film manifest."""
    sb = load(ROOT / "examples" / "storyboard.yaml")
    r = Renderer(sb, TEMPLATES, workdir, store=store)
    res = STRATEGIES[strategy](r, [n.url for n in nodes], log=quiet)
    rep = finish(res, workdir, strategy, usd_per_gpu_hour=0.48, crossfade=0.0)
    return {**manifest.load(workdir / "film.json"), "report": rep}


# ---------------------------------------------------------------- node keys
def test_node_key_is_stable_and_order_independent():
    a = node_key("final", {"x": 1, "y": [1, 2], "z": {"p": 1, "q": 2}}, ["p1", "p2"])
    b = node_key("final", {"z": {"q": 2, "p": 1}, "y": [1, 2], "x": 1}, ["p1", "p2"])
    assert a == b and len(a) == 64
    assert a == node_key("final", {"x": 1, "y": [1, 2], "z": {"p": 1, "q": 2}}, ["p1", "p2"])


@pytest.mark.parametrize("other", [
    ("draft", {"x": 1}, ["p"]),                 # kind
    ("final", {"x": 2}, ["p"]),                 # recipe
    ("final", {"x": 1, "y": 0}, ["p"]),         # extra recipe field
    ("final", {"x": 1}, ["q"]),                 # parent key
    ("final", {"x": 1}, ["p", "p"]),            # parent count
])
def test_node_key_is_sensitive(other):
    assert node_key("final", {"x": 1}, ["p"]) != node_key(*other)


def test_node_key_order_of_parents_matters_and_kinds_are_checked():
    assert node_key("final", {}, ["a", "b"]) != node_key("final", {}, ["b", "a"])
    with pytest.raises(ValueError):
        node_key("nonsense", {}, [])


def test_template_hash_ignores_key_order():
    assert template_hash({"a": 1, "b": {"c": 2, "d": 3}}) == template_hash({"b": {"d": 3, "c": 2}, "a": 1})
    assert template_hash({"a": 1}) != template_hash({"a": 2})


def test_render_key_follows_template_content_not_path(tmp_path):
    sb = load(ROOT / "examples" / "storyboard.yaml")
    moved = tmp_path / "moved.json"
    shutil.copy(T / "image.json", moved)
    edited = tmp_path / "edited.json"
    edited.write_text((T / "image.json").read_text().replace("CLIPTextEncode", "Other"))

    def key(tpl: str, model: str = "") -> str:
        r = Renderer(sb, Templates(image=tpl), tmp_path / "w", model=model)
        node = MockNode(render_seconds=0)
        try:
            return r.keyframe_node(node.url, 0)[0]
        finally:
            node.close()

    base = key(str(T / "image.json"))
    assert key(str(moved)) == base                    # same content, other path
    assert key(str(edited)) != base                   # other content
    assert key(str(T / "image.json"), model="h3-v2") != base
    sb.keyframes[0] += " at night"
    assert key(str(T / "image.json")) != base         # prompt


# ------------------------------------------------------------------- stores
def _file(tmp_path: Path, name: str, data: bytes) -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_local_store_roundtrip_and_copy_semantics(tmp_path):
    s = LocalStore(tmp_path / "store")
    src = _file(tmp_path, "a.mp4", b"clip")
    k = "ab" + "0" * 62
    assert s.get(k, tmp_path / "d") is None and s.ref(k) is None
    ref = s.put(k, src, {"kind": "final"})
    assert ref == f"objects/ab/{k}.mp4" and s.ref(k) == ref
    got = s.get(k, tmp_path / "d")
    assert got.read_bytes() == b"clip" and got.suffix == ".mp4"
    got.write_bytes(b"edited in place")               # trim_head does this to real clips
    assert s.get(k, tmp_path / "d2").read_bytes() == b"clip"


def test_local_store_put_is_atomic(tmp_path):
    s = LocalStore(tmp_path / "store")
    with pytest.raises(FileNotFoundError):
        s.put("cd" + "1" * 62, tmp_path / "missing.mp4", {})
    assert s.ref("cd" + "1" * 62) is None
    assert not list((tmp_path / "store").rglob("*.tmp")) and not list((tmp_path / "store" / "objects").rglob("*.*"))
    s.put("cd" + "2" * 62, _file(tmp_path, "b.png", b"x"), {})
    assert not list((tmp_path / "store").rglob("*.tmp"))
    assert {p.name for p in (tmp_path / "store" / "objects" / "cd").iterdir()} == {"cd" + "2" * 62 + ".png"}


def test_local_store_survives_missing_object_file(tmp_path):
    s = LocalStore(tmp_path / "store")
    k = "ef" + "3" * 62
    s.put(k, _file(tmp_path, "c.mp4", b"x"), {})
    (tmp_path / "store" / s.ref(k)).unlink()
    assert s.get(k, tmp_path / "d") is None           # a dangling index entry is a miss, not a crash


def test_local_store_is_thread_safe(tmp_path):
    s = LocalStore(tmp_path / "store")
    keys = [f"{i:02x}" + f"{i:062x}" for i in range(40)]
    errors = []

    def work(i: int):
        try:
            s.put(keys[i], _file(tmp_path, f"f{i}.bin", str(i).encode()), {"i": i})
            assert s.get(keys[i], tmp_path / f"d{i % 4}").read_bytes() == str(i).encode()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=work, args=(i,)) for i in range(len(keys))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    again = LocalStore(tmp_path / "store")             # nothing lost from index.json
    assert all(again.ref(k) for k in keys)


def test_local_store_index_persists_across_instances(tmp_path):
    k = "12" + "4" * 62
    LocalStore(tmp_path / "store").put(k, _file(tmp_path, "d.mp4", b"persist"), {"kind": "draft"})
    s2 = LocalStore(tmp_path / "store")
    assert s2.ref(k) and s2.get(k, tmp_path / "d").read_bytes() == b"persist"
    # an instance created earlier sees what a later one wrote
    s3 = LocalStore(tmp_path / "store")
    k2 = "34" + "5" * 62
    s2.put(k2, _file(tmp_path, "e.mp4", b"two"), {})
    assert s3.ref(k2) and s3.ref(k)


def test_null_store_never_caches(tmp_path):
    n = NullStore()
    assert n.put("k", _file(tmp_path, "x", b"x"), {}) == "" and n.get("k", tmp_path) is None and n.ref("k") is None


def test_cache_counts_hits_and_misses(tmp_path):
    c = Cache(LocalStore(tmp_path / "s"), tmp_path)
    made = []

    def produce():
        made.append(1)
        return _file(tmp_path, "o.png", b"img")

    k1, p1 = c.node("frame", {"op": "x"}, ["a"], produce)
    k2, p2 = c.node("frame", {"op": "x"}, ["a"], produce)
    assert k1 == k2 and len(made) == 1 and p2.read_bytes() == b"img"
    assert (c.hits, c.misses) == (1, 1) and c.events == [(k1, "frame", False), (k1, "frame", True)]
    assert c.summary()["by_kind"] == {"frame": {"hits": 1, "misses": 1}}


class _Remote:
    """A store as slow and unreliable as a remote gateway on a bad day."""

    def __init__(self, delay: float = 0.0, fail: bool = False):
        self.delay, self.fail = delay, fail
        self.puts: list[str] = []       # every attempted upload
        self.refs: dict[str, str] = {}  # key -> ref for the ones that worked

    def get(self, key: str, dest_dir: Path) -> Path | None:
        return None

    def ref(self, key: str) -> str | None:
        return self.refs.get(key)

    def put(self, key: str, path: Path, meta: dict) -> str:
        time.sleep(self.delay)
        self.puts.append(key)
        if self.fail:
            raise OSError("gateway said no")
        self.refs[key] = f"ref/{key[:8]}"
        return self.refs[key]


def test_cache_uploads_without_blocking_the_caller(tmp_path):
    store = _Remote(delay=0.3)
    c = Cache(store, tmp_path)
    t0 = time.time()
    for i in range(4):
        c.node("frame", {"op": "i", "n": i}, [], lambda i=i: _file(tmp_path, f"o{i}.png", b"x"))
    # Four 0.3 s uploads; a GPU would have sat idle for 1.2 s if put ran on this thread.
    assert time.time() - t0 < 0.3
    assert c.flush() == {} and len(c.uploaded) == 4 and len(store.puts) == 4
    assert c.summary()["uploads"] == 4 and c.summary()["upload_failures"] == {}


def test_a_failed_upload_never_re_renders_a_shot(nodes, tmp_path):
    store = _Remote(fail=True)
    sb = load(ROOT / "examples" / "storyboard.yaml")
    r = Renderer(sb, TEMPLATES, tmp_path / "w", store=store)
    result = STRATEGIES["parallel"](r, [n.url for n in nodes[:2]], log=quiet)
    rep = finish(result, tmp_path / "w", "parallel", usd_per_gpu_hour=0.48, crossfade=0.0)
    # 7 keyframes + 6 segments, each rendered once: a failed put is a missing ref, not a failed render.
    assert jobs_sent(nodes) == 13
    assert rep["cache"]["misses"] == 13 and rep["cache"]["hits"] == 0
    assert len(rep["cache"]["upload_failures"]) == 13 and len(store.puts) == 14  # 13 nodes + film.json
    m = manifest.load(tmp_path / "w" / "film.json")
    assert all(n["ref"] is None for n in m["nodes"].values())
    assert all(s["ref"] is None for s in m["shots"])   # reported as missing, not hidden
    assert rep["film_store_error"]                     # the film itself could not be stored either


# ------------------------------------------------- cached rendering end to end
@pytest.mark.parametrize("strategy", list(STRATEGIES))
def test_unchanged_rerender_is_all_hits_and_sends_no_jobs(strategy, nodes, tmp_path):
    store = LocalStore(tmp_path / "store")
    first = render(strategy, nodes, tmp_path / "a", store)
    assert first["report"]["cache"]["hits"] == 0 and first["report"]["cache"]["misses"] > 0
    sent = jobs_sent(nodes)
    assert sent > 0
    second = render(strategy, nodes, tmp_path / "b", store)
    assert jobs_sent(nodes) == sent                     # zero GPU jobs
    assert second["report"]["cache"]["misses"] == 0 and second["report"]["cache"]["hits"] > 0
    assert second["id"] == first["id"] and second["shots"] == first["shots"]
    assert abs(second["report"]["film_seconds"] - first["report"]["film_seconds"]) < 0.2


def test_null_store_keeps_rendering_every_time(nodes, tmp_path):
    render("parallel", nodes, tmp_path / "a", NullStore())
    sent = jobs_sent(nodes)
    rep = render("parallel", nodes, tmp_path / "b", NullStore())["report"]
    assert jobs_sent(nodes) == 2 * sent and rep["cache"]["hits"] == 0


def test_manifest_lists_every_node_the_film_depends_on(film):
    _, store, m, _ = film
    kinds = [n["kind"] for n in m["nodes"].values()]
    assert kinds.count("draft") == 6 and kinds.count("final") == 6 and kinds.count("keyframe") == 1
    assert {"anchor_guide", "anchor_last", "frame"} <= set(kinds)
    assert m["drafts"] and len(m["shots"]) == 6 and all(s["ref"] for s in m["shots"])
    assert all(n["ref"] and set(n["parents"]) <= set(m["nodes"]) for n in m["nodes"].values())
    assert store.ref(m["id"])                           # the manifest is itself in the store


def test_anchor_windows_are_cut_from_the_drafts_they_overlap(film):
    m = film[2]
    d = m["drafts"]
    guides = {k: n for k, n in m["nodes"].items() if n["kind"] == "anchor_guide"}
    assert len(guides) == 5
    for n in guides.values():
        assert 1 <= len(n["parents"]) <= 2 and set(n["parents"]) <= set(d)
    assert [n["parents"] for n in guides.values()][2] == [d[2]]   # guide for shot 3 sits inside draft 2


# ------------------------------------------------------------------- editing
@pytest.fixture(scope="module")
def film(tmp_path_factory):
    """One full draft-parallel render shared by the tests below (a render costs ~40 s of ffmpeg)."""
    tmp = tmp_path_factory.mktemp("film")
    ns = [MockNode(render_seconds=RENDER) for _ in range(6)]
    store = LocalStore(tmp / "store")
    yield ns, store, render("draft-parallel", ns, tmp / "full", store), tmp
    for n in ns:
        n.close()


def _edit(old, shot, nodes, tmp_path, store, **kw):
    return manifest.edit(old, shot, "A brand new shot prompt.", store=store, templates=TEMPLATES,
                         endpoints=[n.url for n in nodes], workdir=tmp_path / f"edit{shot}_{next(_runs)}", log=quiet, **kw)


def _miss_report(new: dict) -> dict:
    kind = {m["key"]: m["kind"] for m in new["edit"]["misses"]}
    idx = {s["key"]: s["index"] for s in new["shots"]}
    count = lambda k: sorted(x for x, v in kind.items() if v == k)  # noqa: E731
    return {"draft": len(count("draft")), "draft_pinned": len(count("draft_pinned")),
            "final": {idx[x] for x in count("final")}, "anchor_guide": len(count("anchor_guide")),
            "anchor_last": len(count("anchor_last")), "frame": len(count("frame"))}


@pytest.mark.parametrize("shot,finals,drafts", [
    (2, {2, 3}, {"draft": 0, "draft_pinned": 1}),     # needed by shot 2's last frame and shot 3's guide
    (0, {0, 1}, {"draft": 0, "draft_pinned": 1}),     # start is keyframe 0; only the end is a real pin
    (5, {5}, {"draft": 1, "draft_pinned": 0}),        # nothing after it to pin to: a plain draft
])
def test_edit_rerenders_one_draft_and_a_few_finals(shot, finals, drafts, film):
    nodes, store, old, tmp_path = film
    old_film = old["report"]["film"]
    sent = jobs_sent(nodes)

    new = _edit(old, shot, nodes, tmp_path, store)
    miss = _miss_report(new)
    print(f"edit shot {shot}: {miss}")

    assert {k: miss[k] for k in drafts} == drafts      # exactly one draft re-rendered, of the right kind
    assert miss["final"] == finals and len(finals) <= 3
    assert jobs_sent(nodes) - sent == 1 + len(finals)  # 1 cheap draft + the missed finals, nothing else
    old_idx = {s["key"] for s in old["shots"]}
    assert {s["index"] for s in new["shots"] if s["key"] not in old_idx} == finals   # every other shot is a hit
    assert new["drafts"][:shot] == old["drafts"][:shot] and new["drafts"][shot + 1:] == old["drafts"][shot + 1:]
    assert new["drafts"][shot] != old["drafts"][shot] and new["id"] != old["id"]
    assert new["storyboard"]["segments"][shot]["prompt"].startswith("A brand new shot prompt.")
    assert new["storyboard"]["segments"][1 if shot != 1 else 2] == old["storyboard"]["segments"][1 if shot != 1 else 2]

    # the new film stitches and plays
    assert media.duration(new["edit"]["film"]) > 25
    assert abs(media.duration(new["edit"]["film"]) - media.duration(old_film)) < 0.3
    # the old manifest still resolves: every ref is still in the store
    for key, node in old["nodes"].items():
        assert store.ref(key) == node["ref"] and store.get(key, tmp_path / "chk")
    assert all(store.get(s["key"], tmp_path / "chk") for s in old["shots"])


def test_edit_twice_in_a_row_chains_from_the_new_manifest(film):
    nodes, store, old, tmp_path = film
    once = _edit(old, 2, nodes, tmp_path, store)
    twice = manifest.edit(once, 4, "Another prompt.", store=store, templates=TEMPLATES, endpoints=[n.url for n in nodes],
                          workdir=tmp_path / "edit_again", log=quiet)
    assert twice["drafts"][2] == once["drafts"][2] and twice["drafts"][4] != once["drafts"][4]
    assert _miss_report(twice)["final"] <= {3, 4, 5}


def test_edit_keeps_only_the_nodes_the_new_film_uses(film):
    nodes, store, old, tmp_path = film
    new = _edit(old, 2, nodes, tmp_path, store)
    replaced = old["drafts"][2]
    assert new["drafts"][2] != replaced
    # The replaced draft's own anchors and final are dead weight now: the new film has its own.
    assert old["shots"][2]["key"] not in new["nodes"]
    stale = {k for k, n in old["nodes"].items()
             if n["kind"] in ("final", "anchor_guide", "anchor_last") and replaced in n["parents"]}
    assert stale and not stale & set(new["nodes"])
    # Exactly what the film still needs: reachable from the new shots and drafts, nothing else.
    keep, stack = set(), [s["key"] for s in new["shots"]] + new["drafts"]
    while stack:
        k = stack.pop()
        if k in keep or k not in new["nodes"]:
            continue
        keep.add(k)
        stack.extend(new["nodes"][k]["parents"])
    assert set(new["nodes"]) == keep
    # the edit report pays for the re-draft, which it used to leave out of stages
    stages = new["edit"]["stages"]
    assert set(stages) == {"draft", "final", "total"} and stages["total"] >= stages["final"] >= 0


def test_edit_rejects_other_strategies_and_bad_shots(film):
    nodes, store, dp, tmp_path = film
    with pytest.raises(ValueError, match="draft-parallel"):
        _edit({**dp, "strategy": "parallel"}, 1, nodes, tmp_path, store)
    with pytest.raises(ValueError, match="outside"):
        _edit(dp, 9, nodes, tmp_path, store)
