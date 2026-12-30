"""Frame extraction with OpenCV (thumbnails now, analysis sampling later)."""

from __future__ import annotations

from pathlib import Path

import cv2

from fortnite_coach.core.errors import VideoError


def even_timestamps(duration_s: float, count: int) -> list[float]:
    """`count` timestamps spread evenly, avoiding the very first/last frame."""
    if count <= 0 or duration_s <= 0:
        return []
    step = duration_s / (count + 1)
    return [round(step * (i + 1), 3) for i in range(count)]


def _ffmpeg_frame(video: str | Path, t: float, path: Path, max_width: int) -> bool:
    """For formats OpenCV cannot decode here (e.g. AV1 clips): the bundled ffmpeg can."""
    import subprocess

    from fortnite_coach.video.ffmpeg_tools import find_ffmpeg, run

    try:
        run([find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.3f}", "-i", str(video),
             "-frames:v", "1", "-vf", f"scale='min({max_width},iw)':-2", "-q:v", "4", str(path)], timeout=30,
            low_priority=True)
    except (VideoError, OSError, subprocess.SubprocessError):
        return False
    return path.is_file() and path.stat().st_size > 0


def frames_at(video: str | Path, timestamps: list[float], out_dir: Path, *, max_width: int = 640,
              prefix: str = "frame") -> list[Path | None]:
    """One entry per timestamp, in the same order; None when that moment has no readable frame."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video))
    out: list[Path | None] = []
    try:
        opened = cap.isOpened()
        for i, t in enumerate(timestamps):
            path = out_dir / f"{prefix}_{i:03d}_{int(t * 1000):09d}.jpg"
            frame = None
            if opened:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
                ok, frame = cap.read()
                frame = frame if ok else None
            if frame is not None:
                h, w = frame.shape[:2]
                if w > max_width:
                    frame = cv2.resize(frame, (max_width, int(h * max_width / w)), interpolation=cv2.INTER_AREA)
                # not cv2.imwrite: on Windows it cannot write to folders with Hebrew letters
                ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    path.write_bytes(jpg.tobytes())
                    out.append(path)
                    continue
            out.append(path if _ffmpeg_frame(video, t, path, max_width) else None)
    finally:
        cap.release()
    return out


def extract_frames(
    video: str | Path, timestamps: list[float], out_dir: Path, *, max_width: int = 640, prefix: str = "frame"
) -> list[Path]:
    """The readable frames only (thumbnails)."""
    frames = [p for p in frames_at(video, timestamps, out_dir, max_width=max_width, prefix=prefix) if p]
    if timestamps and not frames:
        raise VideoError("no readable frame", i18n_key="video.err_unreadable")
    return frames
