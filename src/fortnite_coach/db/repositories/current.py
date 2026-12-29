"""Which reports count for habits, scores and progress.

Analyzing the same video again (another depth, a newer version) replaces the older report for statistics:
otherwise one moment would be counted as "seen in 2 of your videos". Different parts of one long video both
count, but still as ONE video. History keeps showing every report.
"""

from __future__ import annotations

from sqlalchemy import select

from fortnite_coach.db.engine import Database
from fortnite_coach.db.models import Report, Session


def _span(coverage: list | None) -> tuple[float, float]:
    parts = [c for c in coverage or [] if c.get("note") not in ("before_start", "over_limit")]
    if not parts:
        return 0.0, float("inf")
    return min(c["start_s"] for c in parts), max(c["end_s"] for c in parts)


def current_reports(db: Database) -> dict[int, int]:
    """{report id: video id} without reports that a newer analysis of the same part replaced."""
    with db.session() as s:
        rows = s.execute(select(Report.id, Session.video_id, Report.coverage).join(Session, Report.session_id == Session.id)
                         .order_by(Report.created_at.desc(), Report.id.desc())).all()
    kept: dict[int, int] = {}
    spans: dict[int, list[tuple[float, float]]] = {}
    for rid, vid, cov in rows:
        a, b = _span(cov)
        same_part = any(min(b, y) - max(a, x) > 0.5 * min(b - a, y - x)
                        or (a, b) == (x, y) for x, y in spans.get(vid, []))
        if same_part:
            continue
        spans.setdefault(vid, []).append((a, b))
        kept[rid] = vid
    return kept


def video_count(db: Database) -> int:
    return len(set(current_reports(db).values()))
