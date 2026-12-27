"""'Precise' depth: scan -> fight windows at 4 fps, and low-confidence filtering. Model answers are TEST DATA."""

import json
import subprocess

import pytest

from fortnite_coach.coaching.fight_windows import MAX_WINDOW_S, MAX_WINDOWS, MomentOut, build_windows, gaps
from fortnite_coach.coaching.pipeline import plan, run_analysis
from fortnite_coach.core.errors import UsageLimitExceededError
from fortnite_coach.core.game_modes import AnalysisDepth
from fortnite_coach.db.repositories import report_repo
from tests.fake_gemini import FakeAPIError, FakeClient, segment_json
from tests.test_pipeline import env, long_video, svc  # noqa: F401  (fixtures)


def m(a, b, intensity=3):
    return MomentOut(start=a, end=b, kind="fight", intensity=intensity)


def scan(*moments):
    return json.dumps({"moments": [x.model_dump() for x in moments]})


def test_windows_are_padded_merged_and_in_order():
    w = build_windows([m("01:30", "01:40"), m("00:20", "00:30"), m("00:33", "00:40")], 120)
    assert [(s.start_s, s.end_s) for s in w] == [(17, 43), (87, 103)]
    assert gaps(w, 120) == [(0.0, 17), (43, 87), (103, 120)]


def test_windows_are_limited_and_the_most_intense_win():
    many = [m(f"{i:02d}:00", f"{i:02d}:12", 5 if i in (3, 8) else 2) for i in range(1, 10)]
    w = build_windows(many, 600)
    assert len(w) == MAX_WINDOWS and all(s.length_s <= MAX_WINDOW_S for s in w)
    assert {177.0, 477.0} <= {s.start_s for s in w}                     # the two intense fights are kept
    assert [s.start_s for s in w] == sorted(s.start_s for s in w)


def test_long_fight_is_split_and_bad_moments_ignored():
    w = build_windows([m("00:10", "01:50"), m("abc", "01:00"), m("09:00", "09:10")], 120)
    assert len(w) == 3 and all(s.length_s <= MAX_WINDOW_S for s in w)
    assert build_windows([], 120) == []


def test_scan_then_fights_with_exact_clip_times(env):  # noqa: F811
    db, paths, s, req = env
    req.depth = AnalysisDepth.PRECISE
    c = FakeClient(responses=[scan(m("00:20", "00:30", 5)), segment_json("00:04")])
    assert plan(db, s, req).to_send == 1 + MAX_WINDOWS                  # honest upper bound before the scan
    out = run_analysis(db, paths, s, svc(c), req)
    assert out.analyzed_segments == 1 and len(c.generate_calls) == 2
    _, contents, _ = c.generate_calls[1]
    part = contents[0].parts[0]
    assert part.video_metadata.fps == 4.0 and part.video_metadata.start_offset is None
    clip = next(p for p in paths.clips_dir.glob("*_from17000_*"))
    assert part.inline_data.data == clip.read_bytes()                   # the fight itself, not the whole video
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                str(clip)], capture_output=True, text=True, check=True).stdout)
    assert dur == pytest.approx(16, abs=0.3)
    d = report_repo.report_detail(db, out.report_id)
    assert d.mistakes[0].timestamp_s == pytest.approx(21)               # 00:04 in the clip = 00:21 in the video
    assert [c["note"] for c in d.report.coverage if not c["analyzed"]] == ["report.no_fight"] * 2
    # same video again: everything is cached, nothing is sent
    assert plan(db, s, req).to_send == 0
    assert run_analysis(db, paths, s, svc(c), req).reused_report and len(c.generate_calls) == 2


@pytest.mark.parametrize("first", [scan(), FakeAPIError(400, "bad request")])
def test_no_fights_or_failed_scan_analyzes_the_whole_video(env, first):  # noqa: F811
    db, paths, s, req = env
    req.depth = AnalysisDepth.PRECISE
    fails = [first] * (3 if isinstance(first, Exception) else 1)        # a 400 is retried twice in simpler forms
    c = FakeClient(responses=[*fails, segment_json("00:05"), segment_json("00:40"), segment_json("01:05")])
    out = run_analysis(db, paths, s, svc(c), req)
    assert out.analyzed_segments == 3 and out.failed_segments == 0
    assert c.generate_calls[-1][1][0].parts[0].video_metadata.fps == 1.0


def test_whole_video_after_empty_scan_respects_the_daily_limit(env, monkeypatch):  # noqa: F811
    db, paths, s, req = env
    req.depth = AnalysisDepth.PRECISE
    from fortnite_coach.ai import usage_tracker

    planned = []

    def spy(db_, limits, n):
        planned.append(n)
        if len(planned) > 1:
            raise UsageLimitExceededError("TEST DATA", used=1, planned=n, limit=2)

    monkeypatch.setattr(usage_tracker, "check_budget", spy)
    c = FakeClient(responses=[scan()])
    with pytest.raises(UsageLimitExceededError):
        run_analysis(db, paths, s, svc(c), req)
    assert planned[1] == 3 and len(c.generate_calls) == 1               # checked again; only the scan was sent


def test_low_confidence_findings_are_shown_but_not_counted(env):  # noqa: F811
    db, paths, s, req = env
    guess = json.loads(segment_json("00:05"))
    guess["mistakes"][0]["confidence"] = 0.3
    guess["good_plays"][0]["confidence"] = 0.2
    c = FakeClient(responses=[json.dumps(guess), segment_json("00:40"), segment_json("01:05", mistake=False)])
    out = run_analysis(db, paths, s, svc(c), req)
    d = report_repo.report_detail(db, out.report_id)
    assert len(d.mistakes) == 1 and d.mistakes[0].timestamp_s == pytest.approx(40)
    assert len(d.uncertain) == 2 and d.uncertain[0]["t"] == pytest.approx(5)
    assert len(d.good_plays) == 2                                       # XP only for what was clearly seen


def test_resolution_and_temperature_fit_the_model_family(tmp_path):
    from google.genai import types

    from fortnite_coach.ai.gemini_service import GeminiService, UploadedFile
    from fortnite_coach.ai.schemas import SegmentResult

    v = tmp_path / "v.mp4"
    v.write_bytes(b"\0" * 10)
    res = types.MediaResolution
    for model, media, temp in (("gemini-2.5-flash", res.MEDIA_RESOLUTION_MEDIUM, 0.2),
                               ("gemini-3-flash", res.MEDIA_RESOLUTION_HIGH, None)):
        c = FakeClient(responses=[segment_json()])
        GeminiService(lambda: "k", model, client_factory=lambda k, t: c).generate_segment(  # noqa: B023
            UploadedFile("", "", "video/mp4", inline_path=v), 0, 10, 4.0, False, "s", "p", SegmentResult)
        cfg = c.generate_calls[0][2]
        assert cfg.media_resolution == media and cfg.temperature == temp


def test_prompt_asks_to_read_the_hud_and_check_itself():
    from fortnite_coach.coaching.prompt_builder import system_instruction
    from fortnite_coach.core.game_modes import GameMode

    text = system_instruction(GameMode.BOX_FIGHTS, [], "he", [])
    assert "HOW TO LOOK" in text and "SCORE SCALE" in text and "CHECK every item" in text
