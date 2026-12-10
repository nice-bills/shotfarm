"""ffmpeg helpers: probing, frame/audio extraction, stitching, and seam metrics."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np

SR = 32000  # MiniMax H3 generates 32 kHz stereo audio


def _run(args: list[str]) -> bytes:
    p = subprocess.run(args, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:6])}... failed:\n{p.stderr.decode()[-2000:]}")
    return p.stdout


def duration(path: str | Path) -> float:
    out = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)])
    return float(json.loads(out)["format"]["duration"])


def extract_frame(clip: str | Path, dest: str | Path, which: str = "last") -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if which == "first":
        _run(["ffmpeg", "-y", "-v", "error", "-i", str(clip), "-frames:v", "1", str(dest)])
    else:
        _run(["ffmpeg", "-y", "-v", "error", "-sseof", "-0.1", "-i", str(clip), "-update", "1", "-frames:v", "1", str(dest)])
    return dest


def frame_count(clip: str | Path, fps: int = 24) -> int:
    """Frames the file really holds: the container's count, else duration x fps."""
    out = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                "stream=nb_frames", "-of", "json", str(clip)])
    try:
        n = int(json.loads(out)["streams"][0]["nb_frames"])
    except (KeyError, IndexError, TypeError, ValueError):
        n = 0
    return n or max(round(duration(clip) * fps), 0)


def has_audio(clip: str | Path) -> bool:
    out = _run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                "stream=index", "-of", "json", str(clip)])
    return bool(json.loads(out).get("streams"))


def extract_frame_at(clip: str | Path, frame: int, dest: str | Path) -> Path:
    """Frame ``frame`` (0-based) by index: a timestamp would land on the frame after it."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-v", "error", "-i", str(clip), "-vf", f"select=eq(n\\,{int(frame)})",
          "-frames:v", "1", str(dest)])
    return dest


def cut_frames(clip: str | Path, dest: str | Path, start_frame: int,
               frames: int | None = None, fps: int = 24,
               size: tuple[int, int] | None = None) -> Path:
    """Cut whole frames out of video and audio.

    By frame index, not by seconds: 22/24 s rounded to milliseconds is cut as 23
    frames, so a 22-frame guide leaves every guided shot one frame short. Audio is
    trimmed by sample instead, at the same 32 kHz the model generates, so sound
    stays in sync. ``size`` rescales the frames (a draft guide fed to a full-size final).
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    start_frame = max(int(start_frame), 0)
    args = ["ffmpeg", "-y", "-v", "error", "-i", str(clip),
            "-vf", f"select=gte(n\\,{start_frame}),setpts=N/FRAME_RATE/TB"
                   + (f",scale={size[0]}:{size[1]}:flags=lanczos" if size else "")]
    if has_audio(clip):
        af = f"aresample={SR},atrim=start_sample={round(start_frame / fps * SR)}"
        if frames:
            af += f":end_sample={round((start_frame + int(frames)) / fps * SR)}"
        args += ["-af", af + ",asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "192k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if frames:
        args += ["-frames:v", str(int(frames))]
    _run(args + [str(dest)])
    return dest


def cut(clip: str | Path, dest: str | Path, start: float, length: float | None = None,
        fps: int = 24) -> Path:
    """Cut by seconds, snapped to the nearest frame boundary (see cut_frames)."""
    return cut_frames(clip, dest, round(max(start, 0.0) * fps),
                      None if length is None else max(round(length * fps), 1), fps)


def trim_frames(clip: str | Path, frames: int, fps: int = 24) -> Path:
    """Drop the generated guide frames, in place."""
    clip = Path(clip)
    return cut_frames(clip, clip.with_suffix(".trim.mp4"), frames, None, fps).replace(clip)


def trim_head(clip: str | Path, seconds: float, fps: int = 24) -> Path:
    return trim_frames(clip, round(seconds * fps), fps)


# ----------------------------------------------------------------------------
# Stitching
# ----------------------------------------------------------------------------
def stitch(clips: list[str | Path], dest: str | Path, crossfade: float = 0.0) -> Path:
    """Join clips. crossfade=0 is a hard cut; >0 dissolves video and audio at each join."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    clips = [str(c) for c in clips]
    if len(clips) == 1:
        _run(["ffmpeg", "-y", "-v", "error", "-i", clips[0], "-c", "copy", str(dest)])
        return dest
    inputs: list[str] = []
    for c in clips:
        inputs += ["-i", c]
    n = len(clips)
    if crossfade <= 0:
        streams = "".join(f"[{i}:v][{i}:a]" for i in range(n))
        fc = f"{streams}concat=n={n}:v=1:a=1[v][a]"
    else:
        durs = [duration(c) for c in clips]
        parts, v_prev, a_prev, offset = [], "[0:v]", "[0:a]", 0.0
        for i in range(1, n):
            offset += durs[i - 1] - crossfade
            v_out, a_out = f"[v{i}]", f"[a{i}]"
            parts.append(f"{v_prev}[{i}:v]xfade=transition=fade:duration={crossfade}:offset={offset:.3f}{v_out}")
            parts.append(f"{a_prev}[{i}:a]acrossfade=d={crossfade}{a_out}")
            v_prev, a_prev = v_out, a_out
        fc = ";".join(parts)
        fc = fc.replace(f"[v{n-1}]", "[v]").replace(f"[a{n-1}]", "[a]")
    _run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac", "-b:a", "192k", str(dest)])
    return dest


# ----------------------------------------------------------------------------
# Seam metrics: how visible / audible are the joins?
# ----------------------------------------------------------------------------
def _gray_frames(clip: str | Path, w: int = 64, h: int = 36) -> np.ndarray:
    raw = _run(["ffmpeg", "-v", "error", "-i", str(clip), "-vf", f"scale={w}:{h},format=gray",
                "-f", "rawvideo", "-"])
    return np.frombuffer(raw, np.uint8).reshape(-1, h, w).astype(np.float32)


def _pcm(clip: str | Path) -> np.ndarray:
    raw = _run(["ffmpeg", "-v", "error", "-i", str(clip), "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"])
    return np.frombuffer(raw, np.float32)


def _rms_db(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9))


def seam_report(clips: list[str | Path], window: float = 0.25) -> list[dict]:
    """For each join between clip i and i+1 (as hard-cut), measure:

    video_jump: mean abs pixel change across the join divided by the median
        frame-to-frame change inside the two clips. ~1 means the cut is as smooth
        as normal motion; >>1 means a visible jump; <<1 suggests a freeze.
    audio_jump_db: RMS level after the join minus before (same metric as the
        vLLM-Omni H3 long-video work, issue #6737).
    """
    out = []
    for i in range(len(clips) - 1):
        a, b = _gray_frames(clips[i]), _gray_frames(clips[i + 1])
        inner = np.concatenate([np.abs(np.diff(a, axis=0)).mean(axis=(1, 2)),
                                np.abs(np.diff(b, axis=0)).mean(axis=(1, 2))])
        jump = float(np.abs(b[0] - a[-1]).mean())
        base = float(np.median(inner)) or 1e-6
        pa, pb = _pcm(clips[i]), _pcm(clips[i + 1])
        n = int(window * SR)
        out.append({
            "join": f"{i}->{i+1}",
            "video_jump": round(jump / base, 2),
            "audio_jump_db": round(_rms_db(pb[:n]) - _rms_db(pa[-n:]), 2),
        })
    return out
