"""End-to-end tests against mock GPU nodes (no real GPUs needed).

    pytest -q
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from shotfarm import media
from shotfarm.comfy import ComfyClient, ComfyError, ComfyFatal
from shotfarm.quote import NOSANA_NETWORK_FEE
from shotfarm.scheduler import Job, run_pool
from shotfarm.storyboard import frames_for, load
from shotfarm.strategies import GUIDE_FRAMES, STRATEGIES, Renderer, Templates, check_guide_clip, finish
from shotfarm.workflow import fill, placeholders
from tests.mock_node import MockNode

ROOT = Path(__file__).resolve().parents[1]
T = ROOT / "tests" / "templates"
TEMPLATES = Templates(image=str(T / "image.json"), i2v=str(T / "i2v.json"), fl2v=str(T / "fl2v.json"),
                      draft=str(T / "i2v.json"), final=str(T / "final.json"))
RENDER = 0.6  # seconds per mock job


@pytest.fixture
def nodes():
    ns = [MockNode(render_seconds=RENDER) for _ in range(6)]
    yield ns
    for n in ns:
        n.close()


def test_fill_keeps_types():
    wf = fill({"a": "{{SEED}}", "b": "x {{PROMPT}} y", "c": ["{{SECONDS}}"]},
              {"SEED": 7, "PROMPT": "hi", "SECONDS": 5.0})
    assert wf == {"a": 7, "b": "x hi y", "c": [5.0]}
    assert placeholders({"a": "{{SEED}} {{X}}"}) == {"SEED", "X"}


def test_storyboard_validates():
    sb = load(ROOT / "examples" / "storyboard.yaml")
    assert len(sb.keyframes) == len(sb.segments) + 1
    assert sb.total_seconds == 30


def test_frames_snap_to_h3_grid():
    assert [frames_for(s) for s in (5, 10, 15)] == [124, 243, 362]


def test_storyboard_rejects_size_h3_cannot_render():
    sb = load(ROOT / "examples" / "storyboard.yaml")
    sb.height = 720
    with pytest.raises(ValueError):
        sb.validate()


def test_missing_nodes_reported():
    node = MockNode()
    try:
        assert ComfyClient(node.url).missing_nodes({"TextEncode", "MiniMaxH3AddGuide"}) == {"MiniMaxH3AddGuide"}
    finally:
        node.close()


def test_rejected_workflow_explains_why():
    node = MockNode(fail_first=1)
    try:
        with pytest.raises(ComfyError, match="simulated node failure"):
            ComfyClient(node.url).queue({"meta": {}})
    finally:
        node.close()


def test_wait_survives_network_blip(monkeypatch):
    c, calls = ComfyClient("http://unused"), []

    def flaky(path):
        calls.append(path)
        if len(calls) < 3:
            raise OSError("connection reset")
        return b'{"p": {"status": {}, "outputs": {"9": {}}}}'

    monkeypatch.setattr(c, "_get", flaky)
    assert c.wait("p", poll=0) == {"9": {}}


def test_keyframe_from_video_only_node(tmp_path):
    t = tmp_path / "t2va.json"
    t.write_text('{"meta": {"kind": "video", "seed": "{{SEED}}", "seconds": 1}}')
    sb = load(ROOT / "examples" / "storyboard.yaml")
    node = MockNode(render_seconds=0)
    try:
        out = Renderer(sb, Templates(image=str(t)), tmp_path).keyframe(node.url, 0)
    finally:
        node.close()
    assert out.read_bytes()[:4] == b"\x89PNG"


def test_draft_parallel_guides_segments_and_cuts_the_guide(nodes, tmp_path):
    sb = load(ROOT / "examples" / "storyboard.yaml")
    res = STRATEGIES["draft-parallel"](Renderer(sb, TEMPLATES, tmp_path), [n.url for n in nodes], log=lambda *_: None)
    assert sb.segments[0].guide_clip is None and sb.segments[0].frames == 124
    assert sb.segments[1].frames == 141 and (141 - 5) % 17 == 0
    # Exactly GUIDE_FRAMES of guide, and base - 5 kept once it is cut: a time-based cut
    # rounded 22/24 s up and left base - 6, which shifted every anchor after it.
    assert media.frame_count(sb.segments[1].guide_clip) == 22
    assert media.frame_count(res["clips"][1]) == 119
    # The guide is at the final's size, not the draft's (run 4: a draft-size guide was ignored).
    wh = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height", "-of", "csv=p=0", sb.segments[1].guide_clip],
                        capture_output=True, text=True, check=True).stdout.strip()
    assert wh == f"{sb.width},{sb.height}"
    # The untrimmed render is kept next to the trimmed one, to see what the guide frames became.
    assert Path(res["clips"][1]).with_suffix(".raw.mp4").exists()


def test_draft_parallel_warns_when_a_draft_is_not_the_nominal_length(nodes, tmp_path):
    """Timings come from nominal frames, so a draft of another length must be named, not papered over."""
    sb = load(ROOT / "examples" / "storyboard.yaml")
    msgs = []
    STRATEGIES["draft-parallel"](Renderer(sb, TEMPLATES, tmp_path), [n.url for n in nodes[:2]], log=msgs.append)
    assert any("[warn] draft 0 is 120 frames" in m for m in msgs)  # the mock renders 5 s, not 124 frames


def test_pool_retries_on_another_node():
    bad, good = MockNode(fail_first=99), MockNode()
    try:
        jobs = [Job(f"j{i}", lambda ep: ComfyClient(ep).queue({"meta": {"kind": "image"}})) for i in range(4)]
        res = run_pool(jobs, [bad.url, good.url], log=lambda *_: None)
        assert not res.failed and len(res.results) == 4
        assert any(not e.ok for e in res.timeline)  # the bad node really failed
    finally:
        bad.close()
        good.close()


@pytest.mark.parametrize("strategy", list(STRATEGIES))
def test_strategies_end_to_end(strategy, nodes, tmp_path):
    sb = load(ROOT / "examples" / "storyboard.yaml")
    r = Renderer(sb, TEMPLATES, tmp_path)
    result = STRATEGIES[strategy](r, [n.url for n in nodes], log=lambda *_: None)
    rep = finish(result, tmp_path, strategy, usd_per_gpu_hour=0.40, crossfade=0.0)
    assert abs(rep["film_seconds"] - 30) < 0.5
    assert len(rep["seams"]) == len(sb.segments) - 1
    assert json.loads((tmp_path / f"{strategy}.report.json").read_text())["strategy"] == strategy


def test_finish_prices_in_the_nosana_network_fee(tmp_path):
    """Every report is a budget, so it must be the bill: the 10% network fee included."""
    work = tmp_path / "w"
    work.mkdir()
    clip = work / "one.mp4"
    # One short clip is enough: finish() only needs a file to stitch and report on.
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x36:r=24:d=1",
                    "-f", "lavfi", "-i", "sine=f=440:d=1", "-shortest", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)
    res = {"clips": [clip], "stages": {"total": 1000.0}, "gpus": 2}
    rep = finish(res, work, "fee", usd_per_gpu_hour=1.0, crossfade=0.0, cold_start_seconds=0)
    assert NOSANA_NETWORK_FEE > 0
    raw = 1000.0 / 3600 * 2 * 1.0
    assert rep["est_cost_usd"] == pytest.approx(raw * (1 + NOSANA_NETWORK_FEE), rel=1e-3)


# --------------------------------------------------- fatal ComfyUI errors (no retry)
def test_rejected_workflow_fails_the_job_without_a_retry():
    """A 400 with node_errors is the graph, not the node: another node would spend another pass."""
    node = MockNode(reject_first=99)
    try:
        jobs = [Job(f"j{i}", lambda ep: ComfyClient(ep).queue({"meta": {}})) for i in range(2)]
        msgs = []
        res = run_pool(jobs, [node.url], log=msgs.append)
        assert node.rejected == 1, "the job was retried, which a rejected graph must never be"
        assert res.failed and "rejected the workflow" in res.failed["j0"]
        assert "simulated: value not in the list" in res.failed["j0"]
        assert res.failed["j1"].startswith("ComfyUI rejected or failed the workflow")
        assert any(m.startswith("[fatal]") for m in msgs) and not any(m.startswith("[retry]") for m in msgs)
    finally:
        node.close()


def _render_job(ep: str):
    c = ComfyClient(ep)
    return c.wait(c.queue({"meta": {"kind": "image"}}), poll=0)


def test_execution_error_is_fatal_and_carries_the_node_message():
    """A failure reported in /history after the prompt was accepted is the same on every node."""
    node = MockNode(exec_error_first=99)
    try:
        c = ComfyClient(node.url)
        with pytest.raises(ComfyFatal, match="simulated shape mismatch in KSampler"):
            c.wait(c.queue({"meta": {}}), poll=0)
        msgs = []
        res = run_pool([Job(f"j{i}", _render_job) for i in range(2)], [node.url], log=msgs.append)
        assert node.prompts == 2, "the fatal job was retried instead of failing once"
        assert "simulated shape mismatch in KSampler" in res.failed["j0"]
        assert not any(m.startswith("[retry]") for m in msgs)
    finally:
        node.close()


def test_out_of_memory_is_node_trouble_and_retried_elsewhere():
    """OOM, CUDA faults and interrupts belong to one machine: another node may finish the job."""
    bad = MockNode(exec_error_first=99, exec_error_text="CUDA out of memory. Tried to allocate 2 GiB")
    good = MockNode()
    try:
        c = ComfyClient(bad.url)
        with pytest.raises(ComfyError) as e:
            c.wait(c.queue({"meta": {}}), poll=0)
        assert not isinstance(e.value, ComfyFatal)
        msgs = []
        res = run_pool([Job("j0", _render_job)], [bad.url, good.url], log=msgs.append)
        assert not res.failed, res.failed
        assert good.prompts >= 1
    finally:
        bad.close()
        good.close()


def test_one_broken_workflow_does_not_knock_out_the_pool():
    """No endpoint is dropped and no retry is queued: the run stops with the ComfyUI text instead."""
    bad, good = MockNode(reject_first=99), MockNode(render_seconds=0.1)
    try:
        jobs = [Job(f"j{i}", lambda ep: ComfyClient(ep).queue({"meta": {"kind": "image"}})) for i in range(6)]
        res = run_pool(jobs, [bad.url, good.url], log=lambda *_: None)
        assert bad.rejected == 1
        assert res.stop_reason.startswith("ComfyUI rejected or failed the workflow")
        assert set(res.failed) | set(res.results) == {j.key for j in jobs}
    finally:
        bad.close()
        good.close()


# ------------------------------------------------------------ the 22-frame guard
def _clip(path: Path, frames: int, audio: bool = True) -> Path:
    args = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x36:r=24:d=3"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=f=440:d=3"]
    args += ["-frames:v", str(frames), "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        args += ["-c:a", "aac", "-shortest"]
    subprocess.run(args + [str(path)], check=True)
    return path


def test_a_good_guide_clip_passes_the_guard(tmp_path):
    clip = _clip(tmp_path / "guide.mp4", GUIDE_FRAMES)
    assert media.frame_count(clip) == GUIDE_FRAMES and media.has_audio(clip)
    check_guide_clip(clip)  # does not raise


def test_a_guide_clip_of_the_wrong_length_is_refused(tmp_path):
    short = _clip(tmp_path / "short.mp4", GUIDE_FRAMES - 2)
    with pytest.raises(ComfyFatal, match=f"has {GUIDE_FRAMES - 2} video frames, not {GUIDE_FRAMES}"):
        check_guide_clip(short)


def test_a_guide_clip_without_sound_is_refused(tmp_path):
    silent = _clip(tmp_path / "silent.mp4", GUIDE_FRAMES, audio=False)
    assert not media.has_audio(silent)
    with pytest.raises(ComfyFatal, match="no audio stream"):
        check_guide_clip(silent)


def test_the_final_pass_checks_the_guide_before_uploading_or_sampling(tmp_path):
    node = MockNode(render_seconds=0)
    try:
        sb = load(ROOT / "examples" / "storyboard.yaml")
        seg = sb.segments[1]
        seg.guide_clip = str(_clip(tmp_path / "bad.mp4", GUIDE_FRAMES - 1))
        seg.frames = 141
        with pytest.raises(ComfyFatal, match="not 22"):
            Renderer(sb, TEMPLATES, tmp_path).segment_node(node.url, seg, "final", "final")
        assert node.prompts == 0, "the guide was uploaded and sampled before it was checked"
    finally:
        node.close()



def test_parallel_is_faster_than_sequential(nodes, tmp_path):
    sb = load(ROOT / "examples" / "storyboard.yaml")
    urls = [n.url for n in nodes]
    seq = STRATEGIES["sequential"](Renderer(sb, TEMPLATES, tmp_path / "s"), urls, log=lambda *_: None)
    sb = load(ROOT / "examples" / "storyboard.yaml")
    par = STRATEGIES["parallel"](Renderer(sb, TEMPLATES, tmp_path / "p"), urls, log=lambda *_: None)
    # 6 segments + 1 keyframe serial vs ~2 parallel waves (7 keyframes on 6 nodes) + 1 wave.
    assert par["stages"]["total"] < seq["stages"]["total"] / 1.8


def test_crossfade_stitch(nodes, tmp_path):
    sb = load(ROOT / "examples" / "storyboard.yaml")
    res = STRATEGIES["parallel"](Renderer(sb, TEMPLATES, tmp_path), [n.url for n in nodes], log=lambda *_: None)
    film = media.stitch(res["clips"], tmp_path / "xf.mp4", crossfade=0.5)
    assert abs(media.duration(film) - (30 - 5 * 0.5)) < 0.5
