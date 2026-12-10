"""Weekly plan from all analyzed videos + the player's days / minutes / goal. Rows are TEST DATA."""

from fortnite_coach.coaching import weekly_plan
from fortnite_coach.db.engine import Database
from fortnite_coach.db.models import Mistake, Report
from tests.helpers import add_test_report


def db_with(tmp_path, mistakes):
    """mistakes: list of (report_no, code, skill, severity)."""
    db = Database(tmp_path / "w.db").init()
    ids = {}
    for no in sorted({m[0] for m in mistakes}):
        add_test_report(db, f"fp{no}", {"editing": (40, 3), "aim": (80, 3)})
    with db.session() as s:
        reps = list(s.query(Report).order_by(Report.id))
        for no, code, skill, sev in mistakes:
            s.add(Mistake(report_id=reps[no].id, skill=skill, code=code, severity=sev, timestamp_s=5,
                          what_happened="TEST DATA"))
    return db


def test_no_videos_gives_a_balanced_start(tmp_path):
    db = Database(tmp_path / "e.db").init()
    plan = weekly_plan.build_week(db, 3, 45, week_start=6)
    assert len(plan["days"]) == 3 and plan["videos"] == 0
    assert [d["weekday"] for d in plan["days"]] == [6, 1, 3]          # Sun, Tue, Thu
    for d in plan["days"]:
        assert d["minutes"] == 45 and d["blocks"][0]["kind"] == "warmup"
    assert {f["reason"]["kind"] for f in plan["focus"]} == {"starter"}


def test_repeated_mistake_leads_and_minutes_add_up(tmp_path):
    db = db_with(tmp_path, [(0, "PC_LOST_WALL", "piece_control", "high"), (1, "PC_LOST_WALL", "piece_control", "high"),
                            (2, "PC_LOST_WALL", "piece_control", "medium"), (2, "AIM_EARLY_SHOT", "aim", "low")])
    plan = weekly_plan.build_week(db, 5, 60)
    assert plan["focus"][0]["code"] == "PC_LOST_WALL" and plan["focus"][0]["reason"]["sessions"] == 3
    mains = [next(b for b in d["blocks"] if b["kind"] == "main") for d in plan["days"]]
    assert all(m["reason"].get("code") == "PC_LOST_WALL" for m in mains[::2])   # the habit comes back every other day
    assert all(sum(b["minutes"] for b in d["blocks"]) == 60 for d in plan["days"])
    assert plan["days"][-1]["blocks"][-1]["kind"] == "review"                    # measure progress at week end
    skills = {b.get("skill") for d in plan["days"] for b in d["blocks"]}
    assert "editing" in skills                                                    # weak score (4/10) also trained


def test_goal_and_chosen_days(tmp_path):
    db = db_with(tmp_path, [(0, "AIM_EARLY_SHOT", "aim", "high")])
    plan = weekly_plan.build_week(db, 2, 30, weekdays=[5, 2], goal="I want to win more box fights")
    assert [d["weekday"] for d in plan["days"]] == [2, 5]
    assert any(f["reason"].get("goal") or f["reason"]["kind"] == "goal" for f in plan["focus"])
    assert all(d["minutes"] == 30 and all(b["kind"] != "apply" for b in d["blocks"]) for d in plan["days"])


def test_short_days_still_valid(tmp_path):
    db = Database(tmp_path / "s.db").init()
    plan = weekly_plan.build_week(db, 7, 15)
    assert len(plan["days"]) == 7 and all(d["minutes"] == 15 for d in plan["days"])
    assert plan["days"][0]["blocks"][0]["minutes"] == 5


def test_weekly_card_builds_saves_and_tracks_done(qtbot, tmp_path):
    from fortnite_coach.app import create_app
    from fortnite_coach.config.paths import AppPaths
    from fortnite_coach.i18n.translator import get_translator
    from fortnite_coach.ui.main_window import MainWindow

    create_app([])
    paths = AppPaths(tmp_path / "h").ensure()
    db = Database(paths.database).init()
    w = MainWindow(db, paths, recording_source="test")
    qtbot.addWidget(w)
    w.set_language("en")
    card = w.pages["training_plan"].weekly_card
    card.days.setValue(3)
    card.minutes.setValue(50)
    assert w.settings.weekly.days_per_week == 3 and w.settings.weekly.minutes_per_day == 50   # saved by itself
    assert "Analyze more clips" == card.more_btn.text() and card.more_btn.isVisibleTo(card)
    card.build_btn.click()
    plan = weekly_plan.load(db)
    assert len(plan["days"]) == 3 and plan["prefs"]["minutes"] == 50
    texts = "\n".join(l.text() for l in card.week_box.findChildren(type(card.status)))
    assert "Warm-up" in texts and "Main focus" in texts and "Monday" in texts
    weekly_plan.set_done(db, 0, True)
    assert weekly_plan.load(db)["days"][0]["done"]
    card.more_btn.click()
    assert w.current_key == "clips"
    w._quitting = True
    db.close()
    get_translator().set_language("he")
