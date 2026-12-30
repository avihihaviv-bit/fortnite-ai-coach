"""Weekly plan card: the player's days / minutes / goal -> a day-by-day schedule from all analyzed videos."""

from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from fortnite_coach.coaching import weekly_plan
from fortnite_coach.coaching.resources import links_html
from fortnite_coach.i18n.translator import get_translator, tr
from fortnite_coach.ui.widgets.card import Card

MIN_VIDEOS = 3


class WeeklyCard(Card):
    def __init__(self, ctx, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        p = ctx.settings().weekly
        form = QFormLayout()
        form.setHorizontalSpacing(16)
        self.days_label, self.min_label, self.which_label, self.goal_label = QLabel(), QLabel(), QLabel(), QLabel()
        self.days = QSpinBox()
        self.days.setRange(1, 7)
        self.days.setValue(p.days_per_week)
        self.minutes = QSpinBox()
        self.minutes.setRange(15, 240)
        self.minutes.setSingleStep(5)
        self.minutes.setValue(p.minutes_per_day)
        week = QHBoxLayout()
        self.day_boxes: list[QCheckBox] = []
        for wd in self._order():
            cb = QCheckBox()
            cb.setProperty("wd", wd)
            cb.setChecked(wd in p.weekdays)
            cb.toggled.connect(lambda _on: self._save_prefs())
            week.addWidget(cb)
            self.day_boxes.append(cb)
        week.addStretch(1)
        self.goal = QLineEdit(p.goal)
        self.goal.setMaxLength(300)
        for w in (self.days, self.minutes):
            w.valueChanged.connect(lambda _v: self._save_prefs())
        self.goal.editingFinished.connect(self._save_prefs)
        form.addRow(self.days_label, self.days)
        form.addRow(self.min_label, self.minutes)
        form.addRow(self.which_label, week)
        form.addRow(self.goal_label, self.goal)
        self.body.addLayout(form)
        row = QHBoxLayout()
        self.build_btn = QPushButton(objectName="PrimaryButton")
        self.build_btn.clicked.connect(self.build)
        self.more_btn = QPushButton()
        self.more_btn.clicked.connect(self._more_videos)
        self.status = QLabel(objectName="StatHint")
        self.status.setWordWrap(True)
        row.addWidget(self.build_btn)
        row.addWidget(self.more_btn)
        row.addWidget(self.status, 1)
        self.body.addLayout(row)
        self.week_box = QWidget()
        self.week_layout = QVBoxLayout(self.week_box)
        self.week_layout.setContentsMargins(0, 8, 0, 0)
        self.body.addWidget(self.week_box)

    @staticmethod
    def _week_start() -> int:
        return 6 if get_translator().language == "he" else 0   # Sunday in Israel, Monday otherwise

    def _order(self) -> list[int]:
        s = self._week_start()
        return [(s + i) % 7 for i in range(7)]

    def _save_prefs(self) -> None:
        s = self.ctx.settings()
        w = s.weekly.model_copy()
        w.days_per_week, w.minutes_per_day = self.days.value(), self.minutes.value()
        w.weekdays = [cb.property("wd") for cb in self.day_boxes if cb.isChecked()]
        w.goal = self.goal.text().strip()[:300]
        s.weekly = w
        self.ctx.save_settings(s)
        self._render_status()

    def build(self) -> None:
        self._save_prefs()
        s = self.ctx.settings()
        w = s.weekly
        plan = weekly_plan.build_week(self.ctx.db, w.days_per_week, w.minutes_per_day, w.weekdays, w.goal,
                                      s.player_struggles, self._week_start())
        weekly_plan.replace(self.ctx.db, plan)
        self.render()

    def _more_videos(self) -> None:
        win = self.window()
        if hasattr(win, "navigate"):
            win.navigate("clips")

    def _render_status(self) -> None:
        from fortnite_coach.db.repositories.current import video_count

        n = video_count(self.ctx.db)
        w = self.ctx.settings().weekly
        chosen = [cb for cb in self.day_boxes if cb.isChecked()]
        lines = [tr("weekly.based_on", n=n)]
        if n < MIN_VIDEOS:
            lines.append(tr("weekly.need_more", min=MIN_VIDEOS))
        if chosen and len(chosen) < w.days_per_week:
            lines.append(tr("weekly.fewer_days", n=len(chosen)))
        lines.append(tr("weekly.total", minutes=w.days_per_week * w.minutes_per_day if not chosen
                        else min(len(chosen), w.days_per_week) * w.minutes_per_day))
        self.status.setText("\n".join(lines))
        self.more_btn.setVisible(n < MIN_VIDEOS)

    def _reason(self, r: dict) -> str:
        from fortnite_coach.ui.pages.history_page import code_label

        kind = r.get("kind")
        if kind == "mistake":
            txt = tr("weekly.why_mistake", name=code_label(r["code"], False), n=r.get("sessions", 1))
        elif kind == "weak":
            from fortnite_coach.coaching.stats_view import score10

            txt = tr("weekly.why_weak", skill=tr(f"skill.{r['skill']}"), score=score10(r.get("score")))
        elif kind == "goal":
            txt = tr("weekly.why_goal", skill=tr(f"skill.{r['skill']}"))
        else:
            txt = tr("weekly.why_starter")
        if r.get("goal") and kind != "goal":
            txt += " " + tr("weekly.and_goal")
        return txt

    def _day_widget(self, i: int, day: dict) -> QWidget:
        lang = get_translator().language
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 4, 0, 10)
        head = QHBoxLayout()
        day_name = tr("weekday." + str(day["weekday"]))
        title = QLabel(f"<b>{escape(day_name)}</b> · {day['minutes']} {escape(tr('plan.min'))}", objectName="FindingTitle")
        done = QCheckBox(tr("weekly.done"))
        done.setChecked(day.get("done", False))
        done.toggled.connect(lambda on, i=i: weekly_plan.set_done(self.ctx.db, i, on))
        head.addWidget(title, 1)
        head.addWidget(done)
        lay.addLayout(head)
        lines = []
        for b in day["blocks"]:
            k = b["kind"]
            if k in ("warmup", "main", "second"):
                t = weekly_plan.template(b["template"])
                if t is None:
                    continue
                label = {"warmup": tr("weekly.warmup"), "main": tr("weekly.main"), "second": tr("weekly.second")}[k]
                line = (f"<b>{b['minutes']} {escape(tr('plan.min'))} · {escape(label)}: {escape(t.name.get(lang))}</b>"
                        f"<br>{escape(t.instructions.get(lang))}<br><i style='color:#9CA3AF'>"
                        f"{escape(t.map_type.get(lang))}</i>")
                if k != "warmup":
                    line += f"<br><span style='color:#A78BFA'>{escape(self._reason(b.get('reason', {})))}</span>"
                    line += "<br>" + links_html(b.get("reason", {}).get("code"), b.get("skill"), tr("learn.search"))
                lines.append(line)
            elif k in ("apply", "review"):
                where = tr(f"weekly.where_{b['where']}")
                key = "weekly.review" if k == "review" else "weekly.apply"
                lines.append(f"<b>{b['minutes']} {escape(tr('plan.min'))} · "
                             f"{escape(tr(key, where=where, skill=tr('skill.' + b['skill'])))}</b>")
            elif k == "review_note":
                lines.append(f"<i>{escape(tr('weekly.review_note'))}</i>")
        body = QLabel("<br><br>".join(lines))
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setOpenExternalLinks(True)
        lay.addWidget(body)
        return box

    def render(self) -> None:
        self.set_title(tr("weekly.title"), tr("weekly.subtitle"))
        self.days_label.setText(tr("weekly.days"))
        self.min_label.setText(tr("weekly.minutes"))
        self.which_label.setText(tr("weekly.which"))
        self.goal_label.setText(tr("weekly.goal"))
        self.minutes.setSuffix(" " + tr("plan.min"))
        self.goal.setPlaceholderText(tr("weekly.goal_placeholder"))
        for cb in self.day_boxes:
            cb.setText(tr(f"weekday.{cb.property('wd')}.short"))
        self.build_btn.setText(tr("weekly.build"))
        self.more_btn.setText(tr("weekly.more"))
        self._render_status()
        while self.week_layout.count():
            w = self.week_layout.takeAt(0).widget()
            if w:
                w.hide()  # gone at once (deleteLater alone leaves it drawn until the next event loop pass)
                w.setParent(None)
                w.deleteLater()
        plan = weekly_plan.current(self.ctx.db)
        if not plan:
            self.week_layout.addWidget(QLabel(tr("weekly.none")))
            return
        done = sum(1 for d in plan["days"] if d.get("done"))
        head = QLabel(tr("weekly.header", date=plan["created"][:10], n=plan.get("videos", 0), done=done,
                         total=len(plan["days"]))
                      + (" " + tr("weekly.last_week", done=plan["last_week"]["done"], total=plan["last_week"]["total"])
                         if plan.get("last_week") else ""), objectName="StatHint")
        head.setWordWrap(True)
        self.week_layout.addWidget(head)
        for i, day in enumerate(plan["days"]):
            self.week_layout.addWidget(self._day_widget(i, day))
