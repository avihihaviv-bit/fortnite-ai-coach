"""'Precise' depth: a quick scan finds the action moments, then only those are analyzed at a high frame rate.

Pure functions (no I/O) so the selection can be tested without a model.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from fortnite_coach.ai.gemini_response_parser import parse_timestamp
from fortnite_coach.video.segments import Segment

SHORT_VIDEO_S = 60.0     # up to this length no scan is needed: the whole clip is one window
MAX_WINDOWS = 5          # one request each
MAX_WINDOW_S = 45.0
MIN_WINDOW_S = 10.0
PAD_S = 3.0              # context before / after the action
MERGE_GAP_S = 4.0


class MomentOut(BaseModel):
    start: str = Field(description="MM:SS where the action starts")
    end: str = Field(description="MM:SS where it ends")
    kind: str = Field(description="fight, box_fight, retake, build_battle, edit_play, rotation or other")
    intensity: int = Field(default=3, description="1-5: how much there is to learn about the player's skill")


class ScanResult(BaseModel):
    moments: list[MomentOut] = Field(default_factory=list)


def parse_scan(text: str) -> list[MomentOut]:
    """Accepts plain JSON and JSON inside a ``` block. ValueError when there is no usable answer."""
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError("no JSON in the scan answer")
    return ScanResult.model_validate_json(text[a:b + 1]).moments


SCAN_SYSTEM = (
    "You scan a Fortnite gameplay recording to find the moments worth a detailed coaching review: fights, box "
    "fights, retakes, build battles, edit plays, and risky rotations under fire. In free-build or edit practice, "
    "pick the densest building/editing stretches. Ignore looting, menus, lobby, loading screens, spectating and "
    "quiet running. Listen for gunshots and building sounds, they mark fights. Only list moments you really see.")


def scan_prompt(length_s: float) -> str:
    m, s = divmod(int(length_s), 60)
    return (f"The video is {m:02d}:{s:02d} long. List the action moments with start and end as MM:SS from the start "
            "of the video. Return JSON matching the schema.")


def build_windows(moments: list[MomentOut], covered_s: float, limit: int = MAX_WINDOWS) -> list[Segment]:
    """Best action moments -> padded, merged, non-overlapping windows in time order."""
    spans: list[tuple[float, float, int]] = []
    for m in moments:
        a, b = parse_timestamp(m.start), parse_timestamp(m.end)
        if a is None or b is None or a >= covered_s:
            continue
        a, b = max(0.0, min(a, b) - PAD_S), min(covered_s, max(a, b) + PAD_S)
        if b - a < MIN_WINDOW_S:
            mid = (a + b) / 2
            a, b = max(0.0, mid - MIN_WINDOW_S / 2), min(covered_s, mid + MIN_WINDOW_S / 2)
        spans.append((a, b, max(1, min(5, m.intensity))))
    spans.sort()
    merged: list[list] = []
    for a, b, w in spans:
        if merged and a - merged[-1][1] <= MERGE_GAP_S:
            merged[-1][1], merged[-1][2] = max(merged[-1][1], b), max(merged[-1][2], w)
        else:
            merged.append([a, b, w])
    pieces: list[tuple[float, float, int]] = []
    for a, b, w in merged:  # long fights become several windows, so the frame rate stays high
        n = max(1, int(-(-(b - a) // MAX_WINDOW_S)))
        step = (b - a) / n
        pieces += [(a + i * step, a + (i + 1) * step, w) for i in range(n)]
    best = sorted(pieces, key=lambda p: (-p[2], -(p[1] - p[0]), p[0]))[:max(0, min(limit, MAX_WINDOWS))]
    return [Segment(i, round(a, 3), round(b, 3), True) for i, (a, b, _w) in enumerate(sorted(best))]


def gaps(windows: list[Segment], covered_s: float) -> list[tuple[float, float]]:
    """The parts that were only scanned, for an honest coverage list."""
    out, pos = [], 0.0
    for w in windows:
        if w.start_s - pos > 1:
            out.append((pos, w.start_s))
        pos = w.end_s
    if covered_s - pos > 1:
        out.append((pos, covered_s))
    return out
