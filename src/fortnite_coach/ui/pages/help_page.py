"""How to use the app: step by step + answers to common problems (bilingual, static text)."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from fortnite_coach.i18n.translator import get_translator, tr
from fortnite_coach.ui.pages.base import BasePage
from fortnite_coach.ui.widgets.card import Card

SECTIONS = ("flow", "before", "after", "report", "search", "live", "clips", "levels", "faq")


class HelpPage(BasePage):
    page_key = "help"

    def __init__(self, ctx=None, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self.cards: list[tuple[Card, QLabel, str]] = []
        # "something is wrong?" first: one click gives a report (no keys) to paste to whoever helps
        self.diag_card = Card()
        row = QHBoxLayout()
        self.diag_text = QLabel()
        self.diag_text.setWordWrap(True)
        self.diag_btn = QPushButton(objectName="PrimaryButton")
        self.diag_btn.clicked.connect(self._copy_diag)
        row.addWidget(self.diag_text, 1)
        row.addWidget(self.diag_btn)
        self.diag_card.body.addLayout(row)
        self.content.addWidget(self.diag_card)
        for key in SECTIONS:
            card = Card()
            body = QLabel()
            body.setWordWrap(True)
            body.setTextFormat(Qt.TextFormat.RichText)
            body.setOpenExternalLinks(True)
            card.body.addWidget(body)
            self.content.addWidget(card)
            self.cards.append((card, body, key))
        self.finish()

    def _copy_diag(self) -> None:
        win = self.window()
        sp = getattr(win, "settings_page", None)
        if sp is not None:
            sp.about_card.copy_diagnostics()
            self.diag_text.setText(sp.about_card.result_text)

    def retranslate(self) -> None:
        super().retranslate()
        if hasattr(self, "diag_card"):
            self.diag_card.set_title(tr("help.diag_title"))
            self.diag_text.setText(tr("help.diag_text"))
            self.diag_btn.setText(tr("about.diag"))
        hk = ("Ctrl+Shift+F9", "Ctrl+Shift+F10")
        live_hk, toggle = "F3", "F2"
        if self.ctx is not None:
            r = self.ctx.settings().recording
            hk = (r.hotkey_start, r.hotkey_stop)
            live_hk, toggle = self.ctx.settings().live.hotkey, r.hotkey_toggle or r.hotkey_start
        rtl = get_translator().is_rtl
        for card, body, key in self.cards:
            card.set_title(tr(f"help.{key}.title"))
            html = tr(f"help.{key}.body", start=hk[0], stop=hk[1], live=live_hk, toggle=toggle)
            # one paragraph per line with an explicit base direction, so a line that starts with a
            # Latin word (XP, Gemini) is still laid out right-to-left in Hebrew
            d, a = ("rtl", "right") if rtl else ("ltr", "left")
            paras = "".join(f"<p dir='{d}' align='{a}' style='margin:0 0 4px 0'>{line}</p>" for line in html.split("<br>"))
            body.setText(paras)
            body.setAlignment(Qt.AlignmentFlag.AlignRight if rtl else Qt.AlignmentFlag.AlignLeft)
