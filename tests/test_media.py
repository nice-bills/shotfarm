"""Frame-exact media helpers.

The guide clip must be exactly GUIDE_FRAMES long: a time-based cut rounded to
milliseconds took 23 frames for 22/24 s, which left every guided shot one frame
short and shifted every anchor after it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest

from shotfarm import media


@pytest.fixture()
def clip(tmp_path) -> Path:
    """A 1 s, 24 fps clip at 32 kHz, the way an H3 render comes out."""
    p = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=s=320x192:r=24:d=1",
         "-f", "lavfi", "-i", "sine=f=440:d=1:sample_rate=32000",
         "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-ac", "2", str(p)], check=True)
    return p


def test_frame_count_reads_the_real_length(clip):
    assert media.frame_count(clip) == 24


def test_cut_frames_is_exact(clip, tmp_path):
    out = media.cut_frames(clip, tmp_path / "c.mp4", 2, 22)
    assert media.frame_count(out) == 22
    # 22 frames of video, and audio to match rather than 22.008 s worth of samples
    assert abs(media.duration(out) - 22 / 24) < 0.02
    assert media.has_audio(out)


def test_cut_frames_can_rescale(clip, tmp_path):
    out = media.cut_frames(clip, tmp_path / "big.mp4", 0, 22, size=(640, 384))
    wh = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height", "-of", "csv=p=0", str(out)],
                        capture_output=True, text=True, check=True).stdout.strip()
    assert wh == "640,384" and media.frame_count(out) == 22 and media.has_audio(out)


def test_cut_by_seconds_snaps_to_a_whole_frame(clip, tmp_path):
    # 22/24 s is 0.917 s once rounded to milliseconds; a time cut used to emit 23 frames.
    out = media.cut(clip, tmp_path / "c.mp4", 0.0, 22 / 24)
    assert media.frame_count(out) == 22


def test_trim_frames_drops_exactly_the_guide(clip, tmp_path):
    got = tmp_path / "seg.mp4"
    got.write_bytes(clip.read_bytes())
    assert media.frame_count(got) == 24
    media.trim_frames(got, 22)
    # 24 in, 22 guide frames out: whatever follows keeps the 2 frames it was told it would keep.
    assert media.frame_count(got) == 2


def test_extract_frame_at_is_by_index(clip, tmp_path):
    one = media.cut_frames(clip, tmp_path / "one.mp4", 5, 1)
    assert media.frame_count(one) == 1
    ref = media._gray_frames(media.extract_frame(one, tmp_path / "ref.png", "first"))
    got = media.extract_frame_at(clip, 5, tmp_path / "f5.png")
    next_one = media.extract_frame_at(clip, 6, tmp_path / "f6.png")
    # frame 5, not the one after it: a timestamp at 5/24 lands on frame 6 about half the time
    assert np.abs(media._gray_frames(got) - ref).mean() < 1
    assert np.abs(media._gray_frames(got) - media._gray_frames(next_one)).mean() > 2
