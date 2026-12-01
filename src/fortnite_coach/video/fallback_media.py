"""Media for analysis by a backup provider: a short video clip of one segment, or still frames from it."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from fortnite_coach.core.errors import VideoError
from fortnite_coach.video.ffmpeg_tools import LOW_PRIORITY, NO_WINDOW

MAX_CLIP_MB = 18.0


def _run(args: list[str], timeout: float = 180) -> None:
    p = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=NO_WINDOW | LOW_PRIORITY)
    if p.returncode != 0:
        raise VideoError(p.stderr.decode("utf-8", "replace")[-300:], i18n_key="video.err_unreadable")


def segment_clip(ffmpeg: str, src: Path, start_s: float, length_s: float) -> bytes | None:
    """The segment as its own small MP4 (stream copy: fast, no quality loss). None if too big to send."""
    with tempfile.TemporaryDirectory(prefix="fac_seg_") as d:
        out = Path(d) / "seg.mp4"
        _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start_s:.2f}", "-i", str(src),
              "-t", f"{length_s:.2f}", "-c", "copy", "-movflags", "+faststart", str(out)])
        if not out.exists() or out.stat().st_size < 1000:
            raise VideoError("empty segment", i18n_key="video.err_unreadable")
        if out.stat().st_size / 1_048_576 > MAX_CLIP_MB:
            return None
        return out.read_bytes()


def fmt(t: float) -> str:
    t = max(0, int(round(t)))
    return f"{t // 60:02d}:{t % 60:02d}"


def segment_frames(ffmpeg: str, src: Path, start_s: float, length_s: float, count: int = 10,
                   width: int = 768) -> list[tuple[str, bytes]]:
    """`count` evenly spaced JPEG frames of the segment, each with its MM:SS time."""
    out = []
    count = max(1, count)
    step = length_s / count
    with tempfile.TemporaryDirectory(prefix="fac_frames_") as d:
        for i in range(count):
            t = start_s + step * (i + 0.5)
            path = Path(d) / f"f{i:02d}.jpg"
            _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src),
                  "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", str(path)], timeout=60)
            if path.exists() and path.stat().st_size > 0:
                out.append((fmt(t), path.read_bytes()))
    if not out:
        raise VideoError("no frames", i18n_key="video.err_unreadable")
    return out
