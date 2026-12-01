"""AI providers: order (primary + backups), keys, live status, usage and a log of recent requests."""

from __future__ import annotations

from html import escape

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)
from sqlalchemy import select

from fortnite_coach.ai.key_store import KeyStoreError, mask
from fortnite_coach.ai.providers.base import FAST, AIRequest
from fortnite_coach.db.models import ApiUsage
from fortnite_coach.i18n.translator import tr
from fortnite_coach.ui.context import AppContext
from fortnite_coach.ui.pages.base import BasePage
from fortnite_coach.ui.widgets.card import Card
from fortnite_coach.ui.widgets.status_pill import StatusPill
from fortnite_coach.workers.task import run_task

PILL = {"active": "ok", "available": "ok", "cooldown": "warn", "exhausted": "warn", "partial": "warn",
        "invalid": "error", "nokey": "off", "disabled": "off"}


class ProviderRow(QWidget):
    def __init__(self, page: "ProvidersPage", pid: str):
        super().__init__()
        self.page, self.pid = page, pid
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 10)
        head = QHBoxLayout()
        self.name = QLabel(objectName="FindingTitle")
        self.pill = StatusPill()
        self.enabled = QCheckBox()
        self.enabled.toggled.connect(self._toggle)
        self.up = QPushButton("▲")
        self.down = QPushButton("▼")
        self.up.setMinimumWidth(44)
        self.down.setMinimumWidth(44)
        self.up.clicked.connect(lambda: page.move(pid, -1))
        self.down.clicked.connect(lambda: page.move(pid, +1))
        self.test_btn = QPushButton()
        self.test_btn.clicked.connect(lambda: page.test(pid))
        for w in (self.name, self.pill):
            head.addWidget(w)
        head.addStretch(1)
        for w in (self.enabled, self.up, self.down, self.test_btn):
            head.addWidget(w)
        lay.addLayout(head)
        self.info = QLabel(objectName="StatHint")
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.TextFormat.RichText)
        self.info.setOpenExternalLinks(True)
        lay.addWidget(self.info)
        keys = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.add_btn = QPushButton(objectName="PrimaryButton")
        self.add_btn.clicked.connect(self._add)
        self.remove_btn = QPushButton()
        self.remove_btn.clicked.connect(self._remove_last)
        keys.addWidget(self.key_edit, 1)
        keys.addWidget(self.add_btn)
        keys.addWidget(self.remove_btn)
        lay.addLayout(keys)
        self.feedback = QLabel(objectName="StatHint")
        self.feedback.setWordWrap(True)
        lay.addWidget(self.feedback)

    def _toggle(self, on: bool) -> None:
        s = self.page.ctx.settings()
        ai = s.ai.model_copy()
        ai.disabled = [p for p in ai.disabled if p != self.pid] + ([] if on else [self.pid])
        s.ai = ai
        self.page.ctx.save_settings(s)
        self.page.changed()

    def _add(self) -> None:
        text = self.key_edit.text()
        try:
            self.page.ctx.router.keys.add(self.pid, text)
            self.page.ctx.router.reset(self.pid)  # a new key: forget old "invalid" marks
            self.feedback.setText(tr("providers.key_added"))
        except KeyStoreError as e:
            self.feedback.setText("⚠  " + tr(e.i18n_key))
        self.key_edit.clear()  # never keep a key on screen
        self.page.changed()

    def _remove_last(self) -> None:
        refs = [r for r in self.page.ctx.router.keys.refs(self.pid) if r.source != "env"]
        if not refs:
            return
        if not self.page.confirm(tr("providers.remove_key"), tr("providers.remove_confirm", key=refs[-1].label)):
            return
        try:
            self.page.ctx.router.keys.remove(refs[-1])
            self.feedback.setText(tr("providers.key_removed"))
        except KeyStoreError as e:
            self.feedback.setText("⚠  " + tr(e.i18n_key))
        self.page.changed()

    def render(self, st, active: tuple | None, first: bool, last: bool) -> None:
        router = self.page.ctx.router
        prov = router.providers[self.pid]
        self.name.setText(f"{st.position + 1}. {prov.label}")
        if not st.enabled:
            state = "disabled"
        elif not st.keys:
            state = "nokey"
        elif active and active[0] == self.pid and st.available:
            state = "active"
        elif st.available:
            state = "available"
        else:
            state = st.keys[0][1] if st.keys else "nokey"
        until = next((u for _, s, u in st.keys if u), "")
        self.pill.set_state(PILL.get(state, "off"), tr(f"providers.state_{state}", until=until))
        self.enabled.blockSignals(True)
        self.enabled.setChecked(st.enabled)
        self.enabled.blockSignals(False)
        self.enabled.setText(tr("providers.enabled"))
        self.up.setEnabled(not first)
        self.down.setEnabled(not last)
        self.test_btn.setText(tr("providers.test"))
        self.test_btn.setEnabled(bool(st.keys) and st.enabled and not self.page.testing)
        keys_txt = ", ".join(f"{escape(lbl)} ({tr('providers.key_' + s)})" for lbl, s, _ in st.keys) or tr("providers.no_keys")
        lat = f"{st.avg_latency_ms} ms" if st.avg_latency_ms is not None else "—"
        caps = tr(f"providers.caps_{self.pid}") if f"providers.caps_{self.pid}" else ""
        link = f"<a href='https://{prov.key_hint}' style='color:#A78BFA'>{prov.key_hint}</a>"
        self.info.setText(f"{caps}<br>{tr('providers.keys')}: {keys_txt}<br>"
                          f"{tr('providers.today', n=st.requests_today, errors=st.errors_today, latency=lat)}"
                          f"<br>{tr('providers.get_key')} {link}")
        self.key_edit.setPlaceholderText(tr("providers.key_placeholder", name=prov.label))
        self.add_btn.setText(tr("providers.add_key"))
        self.remove_btn.setText(tr("providers.remove_key"))
        self.remove_btn.setEnabled(any(r.source != "env" for r in router.keys.refs(self.pid)))


class ProvidersPage(BasePage):
    page_key = "providers"

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self.testing = False
        self.summary_card = Card()
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary_card.body.addWidget(self.summary)
        row = QHBoxLayout()
        self.fallback = QCheckBox()
        self.fallback.toggled.connect(self._toggle_fallback)
        self.reset_btn = QPushButton()
        self.reset_btn.clicked.connect(self._reset)
        row.addWidget(self.fallback, 1)
        row.addWidget(self.reset_btn)
        self.summary_card.body.addLayout(row)
        self.content.addWidget(self.summary_card)

        self.list_card = Card()
        self.rows: dict[str, ProviderRow] = {}
        self.grid = QGridLayout()
        self.list_card.body.addLayout(self.grid)
        self.content.addWidget(self.list_card)

        self.log_card = Card()
        self.log = QLabel(objectName="StatHint")
        self.log.setWordWrap(True)
        self.log.setTextFormat(Qt.TextFormat.RichText)
        self.log_card.body.addWidget(self.log)
        self.privacy = QLabel(objectName="StatHint")
        self.privacy.setWordWrap(True)
        self.log_card.body.addWidget(self.privacy)
        self.content.addWidget(self.log_card)
        self._clock = QTimer(self)  # cooldowns end by themselves: refresh while the page is open
        self._clock.setInterval(15000)
        self._clock.timeout.connect(self.render)
        self.finish()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._clock.start()
        self.render()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self._clock.stop()

    def confirm(self, title: str, text: str) -> bool:
        from PySide6.QtWidgets import QMessageBox

        return QMessageBox.question(self, title, text) == QMessageBox.StandardButton.Yes

    def changed(self) -> None:
        self.render()
        win = self.window()
        if hasattr(win, "refresh_gemini_status"):
            win.refresh_gemini_status()  # Live / analysis / coach re-check what they can use

    def move(self, pid: str, delta: int) -> None:
        s = self.ctx.settings()
        order = self.ctx.router.order() + [p for p in s.ai.disabled if p in self.ctx.router.providers]
        order = list(dict.fromkeys([p for p in s.ai.order if p in self.ctx.router.providers] + order))
        i = order.index(pid)
        j = max(0, min(len(order) - 1, i + delta))
        order[i], order[j] = order[j], order[i]
        ai = s.ai.model_copy()
        ai.order = order
        s.ai = ai
        self.ctx.save_settings(s)
        self.changed()

    def _toggle_fallback(self, on: bool) -> None:
        s = self.ctx.settings()
        if s.ai.analysis_fallback != on:
            ai = s.ai.model_copy()
            ai.analysis_fallback = on
            s.ai = ai
            self.ctx.save_settings(s)

    def _reset(self) -> None:
        self.ctx.router.reset()
        self.changed()

    def test(self, pid: str) -> None:
        if self.testing:
            return
        self.testing = True
        row = self.rows[pid]
        row.feedback.setText(tr("providers.testing"))
        self.render()
        router = self.ctx.router
        router.reset(pid)
        req = AIRequest(task="connection_test", system="You are a test.", prompt="Reply with the single word OK.",
                        tier=FAST, max_tokens=16, temperature=0)

        def done(res):
            self.testing = False
            row.feedback.setText(tr("providers.test_ok", model=res.model, ms=res.latency_ms))
            self.changed()

        def failed(err):
            from fortnite_coach.ai.providers.base import scrub

            self.testing = False
            detail = scrub(getattr(err, "detail", "") or "")[:200]
            row.feedback.setText("⚠  " + tr(getattr(err, "i18n_key", "error.generic")) + (f"\n{detail}" if detail else ""))
            self.changed()

        run_task(lambda: router.run(req, timeout_s=25, deadline_s=60, only={pid}), done, failed)

    def render(self) -> None:
        router = self.ctx.router
        if router is None:
            return
        statuses = router.status()
        for st in statuses:
            if st.id not in self.rows:
                self.rows[st.id] = ProviderRow(self, st.id)
        for i, st in enumerate(statuses):  # rows follow the chosen order
            self.grid.addWidget(self.rows[st.id], i, 0)
            self.rows[st.id].render(st, router.active, i == 0, i == len(statuses) - 1)
        s = self.ctx.settings()
        usable = [st.label for st in statuses if st.available]
        active = router.active
        act = f"{router.providers[active[0]].label} ({active[1]})" if active and active[0] in router.providers else "—"
        self.summary.setText(tr("providers.summary", active=act, available=", ".join(usable) or "—",
                                order=" → ".join(st.label for st in statuses if st.enabled)))
        self.fallback.blockSignals(True)
        self.fallback.setChecked(s.ai.analysis_fallback)
        self.fallback.blockSignals(False)
        self.fallback.setText(tr("providers.fallback"))
        self.reset_btn.setText(tr("providers.reset"))
        self.summary_card.set_title(tr("providers.summary_title"), tr("providers.summary_sub"))
        self.list_card.set_title(tr("providers.list_title"), tr("providers.list_sub"))
        self.log_card.set_title(tr("providers.log_title"), tr("providers.log_sub"))
        with self.ctx.db.session() as ses:
            rows = list(ses.scalars(select(ApiUsage).where(ApiUsage.cache_hit.is_(False))
                                    .order_by(ApiUsage.id.desc()).limit(15)))
        lines = [f"{u.timestamp:%H:%M:%S} · {escape(u.kind)} · {escape(u.provider or 'gemini')} · {escape(u.model)} · "
                 + ("✓" if u.success else "✗ " + escape(u.error_code or "")) +
                 (f" · {u.latency_ms} ms" if u.latency_ms is not None else "") for u in rows]
        self.log.setText("<br>".join(lines) or tr("providers.log_empty"))
        self.privacy.setText(tr("providers.privacy"))

    def retranslate(self) -> None:
        super().retranslate()
        if hasattr(self, "rows"):
            self.render()
