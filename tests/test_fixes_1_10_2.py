"""Regressions found by reviewing the recording, import, report-image and weekly-plan code. TEST DATA."""

import subprocess
from datetime import date

import cv2
import pytest

from fortnite_coach.coaching import weekly_plan
from fortnite_coach.db.engine import Database
from fortnite_coach.recording.merge import merge_parts, unjoined_recording
from fortnite_coach.video.evidence import evidence_frames
from fortnite_coach.video.frames import extract_frames, frames_at
from tests.fake_gemini import segment_json
from tests.test_live_clips import connect, win  # noqa: F401
from tests.test_ui_analysis import load


def clip(path, seconds=6, src="testsrc2"):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"{src}=size=160x90:rate=5:duration={seconds}", str(path)], check=True)
    return path


def test_failed_recording_load_never_auto_analyzes_the_next_video(win, sample_video, tmp_path):  # noqa: F811
    w, client, qtbot = win
    connect(w, qtbot)
    client._responses = [segment_json("00:02")]
    page = w.pages["gameplay"]
    w.settings.recording.auto_analyze = True
    page._last_recording = [str(tmp_path / "gone_part1.mp4")]
    w._on_recording_finished(page._last_recording)
    qtbot.waitUntil(lambda: page.error_key is not None, timeout=8000)
    load(w, qtbot, sample_video)                                  # the player opens another video
    assert page.job is None and client.generate_calls == []       # nothing was sent without asking


def test_start_point_belongs_to_one_video_and_leaves_something_to_analyze(win, tmp_path):  # noqa: F811
    w, client, qtbot = win
    page = load(w, qtbot, clip(tmp_path / "a.mp4", 300))
    page.start_spin.setValue(99)
    assert page.start_spin.value() == 4                           # not minute 5 of a 5:00 video
    load(w, qtbot, tmp_path / "a.mp4")
    assert page.start_spin.value() == 4                           # same video: the choice stays
    load(w, qtbot, clip(tmp_path / "b.mp4", 290, "testsrc"))
    assert page.start_spin.value() == 0
    assert "finds the fights" in page.coverage_label.text()


def test_loading_a_recording_again_keeps_its_name(tmp_path):
    first = merge_parts([clip(tmp_path / "fortnite_X_part1.mp4")])
    assert first.name == "fortnite_X.mp4" and merge_parts([first]) == first and first.is_file()


def test_recording_left_unjoined_is_found(tmp_path):
    for n in (1, 2, 10):
        clip(tmp_path / f"fortnite_2026_part{n}.mp4", 1)
    assert [p.stem[-6:] for p in unjoined_recording(tmp_path)] == ["_part1", "_part2", "part10"]
    assert unjoined_recording(tmp_path, max_age_s=-1) == [] and unjoined_recording(tmp_path / "none") == []


def test_report_images_belong_to_their_own_moment(tmp_path):
    v = clip(tmp_path / "v.mp4")
    res = evidence_frames(str(v), "f" * 20, [1.0, 99.0, 3.0, 3.0], tmp_path / "frames")
    assert set(res) == {1.0, 3.0}                                 # no picture for the unreadable moment
    real = cv2.imread(str(frames_at(v, [3.0], tmp_path / "x", max_width=384)[0]))
    assert abs(cv2.imread(str(res[3.0])).astype(int) - real.astype(int)).mean() < 1


def test_frames_without_opencv_support_come_from_ffmpeg(tmp_path, monkeypatch):
    class Closed:
        def __init__(self, *_a): ...
        def isOpened(self): return False  # noqa: E704
        def release(self): ...

    monkeypatch.setattr(cv2, "VideoCapture", Closed)
    folder = tmp_path / "תיקייה"                                   # Hebrew folder name
    assert len(extract_frames(clip(tmp_path / "v.mp4"), [1.0, 2.0], folder)) == 2


def test_new_week_clears_ticks_and_rebuild_keeps_them(tmp_path):
    db = Database(tmp_path / "w.db").init()
    sunday, thursday, next_sunday = date(2026, 1, 4), date(2026, 1, 8), date(2026, 1, 11)
    weekly_plan.replace(db, weekly_plan.build_week(db, 3, 45, week_start=6), sunday)
    weekly_plan.set_done(db, 0, True)
    weekly_plan.replace(db, weekly_plan.build_week(db, 5, 30, week_start=6), thursday)
    assert [d["done"] for d in weekly_plan.current(db, thursday)["days"]] == [True] + [False] * 4
    plan = weekly_plan.current(db, next_sunday)
    assert not any(d["done"] for d in plan["days"])
    assert (plan["last_week"]["done"], plan["last_week"]["total"]) == (1, 5)
    assert weekly_plan.current(db, next_sunday)["last_week"]["done"] == 1      # rolls over only once


@pytest.mark.parametrize("day,start,first", [(date(2026, 1, 7), 6, "2026-01-04"), (date(2026, 1, 4), 0, "2025-12-29")])
def test_week_start(day, start, first):
    assert weekly_plan.week_of(day, start) == first
