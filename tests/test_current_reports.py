"""One video analyzed twice must not look like a habit; cache pruning; daily limit with 'precise'. TEST DATA."""

import os
import time

import pytest

from fortnite_coach.coaching import weekly_plan
from fortnite_coach.coaching.fight_windows import MAX_WINDOWS, parse_scan
from fortnite_coach.coaching.pipeline import run_analysis
from fortnite_coach.core.game_modes import AnalysisDepth
from fortnite_coach.db.engine import Database
from fortnite_coach.db.models import Mistake, Report
from fortnite_coach.db.repositories import data_repo, progress_repo, report_repo, stats_repo
from tests.fake_gemini import FakeClient, segment_json
from tests.helpers import add_test_report
from tests.test_pipeline import env, long_video, svc  # noqa: F401  (fixtures)
from tests.test_precise import m, scan


def build(tmp_path, videos, coverages=None):
    """One report per entry of `videos` (fingerprints), each with one EDIT_SLOW mistake."""
    db = Database(tmp_path / "c.db").init()
    for i, fp in enumerate(videos):
        add_test_report(db, fp, {"editing": (40 + 20 * i, 2)})
    with db.session() as s:
        for i, r in enumerate(s.query(Report).order_by(Report.id)):
            if coverages:
                a, b = coverages[i]
                r.coverage = [{"index": 0, "start_s": a, "end_s": b, "analyzed": True, "note": ""}]
            s.add(Mistake(report_id=r.id, skill="editing", code="EDIT_SLOW", severity="low", timestamp_s=5,
                          what_happened="TEST DATA"))
    return db


def test_same_video_twice_is_not_a_habit(tmp_path):
    db = build(tmp_path, ["A", "A"])
    assert report_repo.repeated_mistakes(db) == []
    assert report_repo.struggles(db)[0].sessions == 1 and report_repo.struggles(db)[0].total == 1
    st = stats_repo.dashboard_stats(db)
    assert st.analyzed_sessions == 1 and st.skills["editing"].average == 60       # the newer analysis counts
    assert len(progress_repo.timeline(db)) == 1 and len(progress_repo.mistake_statuses(db)) == 1
    assert weekly_plan.build_week(db, 3, 45)["videos"] == 1
    assert len(report_repo.findings_for_skill(db, "editing")) == 1
    assert len(report_repo.list_reports(db)) == 2                                 # History still shows both


def test_two_videos_are_a_habit(tmp_path):
    db = build(tmp_path, ["A", "B"])
    assert report_repo.repeated_mistakes(db)[0].sessions == 2


def test_different_parts_of_one_video_both_count_as_one_video(tmp_path):
    db = build(tmp_path, ["A", "A"], [(0, 600), (900, 1500)])
    g = report_repo.struggles(db)[0]
    assert g.sessions == 1 and g.total == 2 and report_repo.repeated_mistakes(db) == []


def test_old_analysis_copies_are_pruned(tmp_path):
    for name, age_days in (("new.mp4", 0), ("mid.mp4", 1), ("old.mp4", 30)):
        f = tmp_path / name
        f.write_bytes(b"x" * 1000)
        os.utime(f, (time.time() - age_days * 86400,) * 2)
    (tmp_path / "keep.txt").write_text("x")
    assert data_repo.prune_clips(tmp_path) == 1000
    assert data_repo.prune_clips(tmp_path, max_bytes=1500) == 1000
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt", "new.mp4"]


def test_low_daily_limit_analyzes_the_most_intense_fights(env):  # noqa: F811
    db, paths, s, req = env
    req.depth = AnalysisDepth.PRECISE
    s.limits.max_requests_per_day = 3                      # scan + 2 fights (the old rule needed 7 and refused)
    c = FakeClient(responses=[scan(m("00:05", "00:08", 1), m("00:28", "00:31", 5), m("00:55", "00:58", 4)),
                              segment_json("00:02"), segment_json("00:02")])
    out = run_analysis(db, paths, s, svc(c), req)
    assert out.analyzed_segments == 2 and len(c.generate_calls) == 3
    cov = report_repo.report_detail(db, out.report_id).report.coverage
    assert [round(x["start_s"]) for x in cov if x["analyzed"]] == [24, 52]        # not the weak one at 0:05
    assert MAX_WINDOWS == 5


def test_scan_answer_in_a_code_block_is_accepted():
    assert len(parse_scan("```json\n" + scan(m("00:01", "00:09")) + "\n```")) == 1
    assert parse_scan('{"moments":[{"start":"0:01","end":"0:05","kind":"fight"}]}')[0].intensity == 3
    with pytest.raises(ValueError):
        parse_scan("no fights")
