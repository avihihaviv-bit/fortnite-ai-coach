"""Weekly training schedule built from ALL analyzed videos and the player's own limits (days / minutes / goal).

No AI request: it is computed from evidence already in the database.
- Mistakes seen in several videos weigh most (a habit), then high severity, then low skill scores.
- The player's goal / "what I struggle with" text raises the matching skills.
- Each training day = warm-up + main focus + second focus (+ "apply it in real games" when there is time).
  The top priority comes back every other day; the others rotate so the week covers them.
- The last day of the week ends with "record + analyze", so the next plan measures the progress.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from fortnite_coach.coaching.exercises_catalog import BY_ID, WARMUP_ID, templates_for_mistake, templates_for_skill
from fortnite_coach.db.repositories import report_repo, stats_repo
from fortnite_coach.db.repositories.current import video_count

KEY = "weekly_plan"
SEV = {"high": 3, "medium": 2, "low": 1}

GOAL_WORDS = {
    "building": ("build", "90s", "nineties", "retake", "high ground", "tunnel", "בנייה", "בניה", "ריטייק", "גובה", "טאנל"),
    "editing": ("edit", "אדיט", "עריכ"),
    "piece_control": ("box", "piece", "wall", "בוקס", "פיס", "קיר", "קופס"),
    "aim": ("aim", "shot", "accuracy", "headshot", "tracking", "כיוון", "שוטגאן", "דיוק", "ראש", "יריות", "פוגע"),
    "game_sense": ("zone", "rotat", "ranked", "endgame", "storm", "third", "רוטציה", "סערה", "סוף משחק", "דירוג", "צד שלישי"),
    "mechanics": ("pre fire", "prefire", "swap", "crank", "waterfall", "פרי", "החלפ", "קרנק"),
    "fight_execution": ("fight", "1v1", "realistic", "win", "קרב", "ריאליסטיק", "לנצח", "מנצח"),
    "movement": ("movement", "strafe", "jump", "תנועה", "סטרייף", "קפיצ"),
}
STARTER = ("building", "editing", "aim", "piece_control")   # nothing analyzed yet: a balanced start
# spread of training days over a week (offsets from the first day of the week)
SPREAD = {1: (2,), 2: (1, 4), 3: (0, 2, 4), 4: (0, 1, 3, 5), 5: (0, 1, 2, 4, 5), 6: (0, 1, 2, 3, 4, 5),
          7: (0, 1, 2, 3, 4, 5, 6)}
# where to apply a skill in real games
APPLY = {"building": "zone_wars", "editing": "realistic", "piece_control": "box_fights", "aim": "realistic",
         "game_sense": "zone_wars", "mechanics": "realistic", "fight_execution": "box_fights", "movement": "realistic",
         "positioning": "zone_wars", "decision_making": "zone_wars"}


@dataclass
class Focus:
    skill: str
    code: str | None
    weight: float
    reason: dict = field(default_factory=dict)


def _goal_skills(text: str) -> set[str]:
    low = (text or "").lower()
    return {skill for skill, words in GOAL_WORDS.items() if any(w in low for w in words)}


def focus_items(db, goal: str = "", notes: str = "") -> list[Focus]:
    items: list[Focus] = []
    for g in report_repo.struggles(db, 8):
        if g.code == "OTHER":
            continue
        items.append(Focus(g.skill, g.code, g.sessions * 3 + SEV.get(g.severity, 2),
                           {"kind": "mistake", "code": g.code, "sessions": g.sessions, "total": g.total}))
    stats = stats_repo.dashboard_stats(db)
    for skill, st in stats.skills.items():
        if st.average < 60 and not any(f.skill == skill for f in items):
            items.append(Focus(skill, None, (60 - st.average) / 10, {"kind": "weak", "skill": skill,
                                                                      "score": round(st.average)}))
    wanted = _goal_skills(goal) | _goal_skills(notes)
    for f in items:
        if f.skill in wanted:
            f.weight += 4
            f.reason["goal"] = True
    for skill in wanted - {f.skill for f in items}:
        items.append(Focus(skill, None, 3.5, {"kind": "goal", "skill": skill}))
    if not items:
        items = [Focus(s, None, 1, {"kind": "starter", "skill": s}) for s in STARTER]
    items.sort(key=lambda f: -f.weight)
    return items[:6]


def _templates(f: Focus) -> list:
    t = templates_for_mistake(f.code) if f.code else []
    return t or templates_for_skill(f.skill) or templates_for_skill("building")


def training_days(n: int, weekdays: list[int] | None, week_start: int) -> list[int]:
    """Weekdays (0=Monday..6=Sunday) to train on: the player's chosen days, else spread over the week."""
    n = max(1, min(7, n))
    if weekdays:
        chosen = sorted(set(weekdays), key=lambda d: (d - week_start) % 7)
        return chosen[:n] if len(chosen) >= n else chosen
    return [(week_start + o) % 7 for o in SPREAD[n]]


def _split(total: int, parts: list[float]) -> list[int]:
    raw = [total * p for p in parts]
    out = [int(r) for r in raw]
    for i in sorted(range(len(raw)), key=lambda i: raw[i] - out[i], reverse=True)[: total - sum(out)]:
        out[i] += 1
    return out


def build_week(db, days_per_week: int, minutes_per_day: int, weekdays: list[int] | None = None, goal: str = "",
               notes: str = "", week_start: int = 6) -> dict:
    minutes = max(15, min(240, int(minutes_per_day)))
    items = focus_items(db, goal, notes)
    days = training_days(days_per_week, weekdays, week_start)
    videos = video_count(db)
    plan_days = []
    for i, wd in enumerate(days):
        if len(items) == 1 or i % 2 == 0:
            main = items[0]
        else:
            main = items[1 + (i // 2) % (len(items) - 1)]
        second = next((f for f in items[1:] if f is not main and f.skill != main.skill),
                      next((f for f in items if f is not main), None))
        if i % 2 == 1 and second is items[0] and len(items) > 2:
            second = items[2] if items[2] is not main else second
        warm = 10 if minutes >= 40 else 5
        rest = minutes - warm
        apply_min = max(10, round(rest * 0.2)) if minutes >= 45 else 0
        rest -= apply_min
        main_min, second_min = (_split(rest, [0.62, 0.38]) if second and rest >= 20 else (rest, 0))
        blocks = [{"kind": "warmup", "template": WARMUP_ID, "minutes": warm}]
        for f, m, slot in ((main, main_min, "main"), (second, second_min, "second")):
            if f is None or m <= 0:
                continue
            opts = _templates(f)
            t = opts[(i // 2 if slot == "main" else i) % len(opts)]
            blocks.append({"kind": slot, "template": t.id, "minutes": m, "skill": f.skill, "reason": f.reason})
        last = i == len(days) - 1
        if apply_min:
            blocks.append({"kind": "review" if last and len(days) > 1 else "apply", "minutes": apply_min,
                           "skill": main.skill, "where": APPLY.get(main.skill, "realistic")})
        elif last and len(days) > 1:
            blocks.append({"kind": "review_note", "minutes": 0})
        plan_days.append({"weekday": wd, "minutes": sum(b["minutes"] for b in blocks), "blocks": blocks, "done": False})
    return {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "videos": videos, "week_start": week_start,
            "prefs": {"days": days_per_week, "minutes": minutes, "weekdays": weekdays or [], "goal": goal},
            "focus": [{"skill": f.skill, "code": f.code, "reason": f.reason} for f in items], "days": plan_days}


# ---- weeks -----------------------------------------------------------------------------------------------------
def week_of(day: date, week_start: int) -> str:
    """ISO date of the first day of the week `day` is in."""
    return (day - timedelta(days=(day.weekday() - week_start) % 7)).isoformat()


def current(db, today: date | None = None) -> dict | None:
    """The saved plan for THIS week: when a new week starts, the ticks are cleared and last week is remembered."""
    plan = load(db)
    if not plan:
        return None
    today = today or date.today()
    start = plan.get("week_start", 6)
    if "week" not in plan:  # saved by an older version
        plan["week_start"], plan["week"] = start, week_of(datetime.fromisoformat(plan["created"]).astimezone().date(), start)
        save(db, plan)
    now = week_of(today, start)
    if now > plan["week"]:
        plan["last_week"] = {"week": plan["week"], "done": sum(1 for d in plan["days"] if d.get("done")),
                             "total": len(plan["days"])}
        for d in plan["days"]:
            d["done"] = False
        plan["week"] = now
        save(db, plan)
    return plan


def replace(db, plan: dict, today: date | None = None) -> None:
    """Save a rebuilt plan; days already done this week stay done."""
    old = current(db, today)
    plan["week"] = week_of(today or date.today(), plan["week_start"])
    if old:
        if old.get("last_week"):
            plan["last_week"] = old["last_week"]
        done = {d["weekday"] for d in old["days"] if d.get("done")}
        for d in plan["days"]:
            d["done"] = d["weekday"] in done
    save(db, plan)


# ---- storage (one settings row; no personal data beyond the goal text the player typed) ---------------------
def save(db, plan: dict) -> None:
    from fortnite_coach.db.models import Setting

    with db.session() as s:
        row = s.get(Setting, KEY)
        if row is None:
            s.add(Setting(key=KEY, value=plan))
        else:
            row.value = json.loads(json.dumps(plan))


def load(db) -> dict | None:
    from fortnite_coach.db.models import Setting

    with db.session() as s:
        row = s.get(Setting, KEY)
        return dict(row.value) if row and row.value else None


def set_done(db, day_index: int, done: bool) -> None:
    plan = load(db)
    if plan and 0 <= day_index < len(plan["days"]):
        plan["days"][day_index]["done"] = bool(done)
        save(db, plan)


def template(tid: str):
    return BY_ID.get(tid)
