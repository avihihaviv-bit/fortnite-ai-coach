"""A plain-text report of the app's state, for the player to paste when something does not work.

Contains NO keys (only whether one is saved), no video content and no personal text; everything passes
through the log redaction before it is shown or copied.
"""

from __future__ import annotations

import platform
import sys
from collections import deque
from datetime import datetime
from pathlib import Path

from fortnite_coach import __version__


def _tail_warnings(path: Path, n: int = 40) -> list[str]:
    if not path.exists():
        return []
    keep: deque[str] = deque(maxlen=n)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if any(w in line for w in (" WARNING ", " ERROR ", " CRITICAL ", "Traceback", "Error:")):
                    keep.append(line.rstrip()[:300])
    except OSError:
        return []
    return list(keep)


def build_report(win) -> str:
    from sqlalchemy import select

    from fortnite_coach.ai.providers.base import scrub
    from fortnite_coach.db.models import ApiUsage
    from fortnite_coach.logging_setup import redact

    s = win.settings
    g = s.gemini
    out = [f"Fortnite AI Coach {__version__} - diagnostic report {datetime.now():%Y-%m-%d %H:%M}",
           f"System: {platform.platform()} | Python {sys.version.split()[0]} | installed app: {bool(getattr(sys, 'frozen', False))}",
           ""]
    # ---- AI ----
    out.append("== Gemini ==")
    out.append(f"key saved: {'yes' if win.key_store.has_key() else 'NO'} | status: {win.gemini_status().name} | "
               f"model: {g.model} | chosen by user: {g.model_user_chosen}")
    out.append(f"last test: {g.last_test_at or 'never'} ok={g.last_test_ok} error={g.last_test_error or '-'}")
    if g.last_test_detail:
        out.append(f"Google said: {g.last_test_detail}")
    out.append(f"models listed for this key: {', '.join(g.available_models[:12]) or '-'}")
    out.append("")
    out.append("== AI providers (order) ==")
    try:
        for st in win.router.status():
            keys = ", ".join(f"{k} [{state}{' until ' + until if until else ''}]" for k, state, until in st.keys) or "no key"
            out.append(f"{st.position + 1}. {st.label}: {'on' if st.enabled else 'OFF'} | available: {st.available} | "
                       f"today {st.requests_today} req, {st.errors_today} errors, avg {st.avg_latency_ms} ms | keys: {keys}")
        out.append(f"active: {win.router.active} | analysis fallback: {s.ai.analysis_fallback}")
    except Exception as e:
        out.append(f"(router status unavailable: {type(e).__name__})")
    out.append("")
    out.append("== Last 25 AI requests ==")
    with win.db.session() as ses:
        rows = list(ses.scalars(select(ApiUsage).order_by(ApiUsage.id.desc()).limit(25)))
    for u in rows:
        out.append(f"{u.timestamp:%m-%d %H:%M:%S} {u.kind:<15} {u.provider or 'gemini':<10} {u.model:<40} "
                   f"{'ok' if u.success else 'FAIL ' + (u.error_code or '')}{' cache' if u.cache_hit else ''}"
                   f"{f' {u.latency_ms}ms' if u.latency_ms is not None else ''}")
    if not rows:
        out.append("(none yet)")
    out.append("")
    # ---- recording / live ----
    rc = win.recording
    out.append("== Recording ==")
    if rc.caps is not None:
        out.append(f"capture: {rc.caps.capture_backend} | encoders that work: {', '.join(rc.caps.working_encoders) or '-'}"
                   f" | can record: {rc.caps.can_record}")
    else:
        out.append(f"hardware not checked yet (error: {rc.caps_error or '-'})")
    r = s.recording
    out.append(f"mode: {r.start_mode} | {r.resolution} {r.fps}fps {r.quality} | encoder setting: {r.encoder} | "
               f"audio: {'yes' if r.audio_device else 'no'} | hotkeys: {r.hotkeys_enabled} toggle={r.hotkey_toggle} "
               f"start={r.hotkey_start} stop={r.hotkey_stop} live={s.live.hotkey} | taken: {rc.hotkey_errors or '-'}")
    out.append(f"auto load: {r.auto_load} | auto analyze: {r.auto_analyze} | recording now: {rc.is_recording}")
    out.append("")
    out.append("== Live Coach ==")
    lv = win.live
    out.append(f"enabled: {s.live.acknowledged} | running: {lv.active} | every {s.live.interval_s}s, {s.live.frames} frames,"
               f" max {s.live.max_tips_per_day}/day | tips shown: {lv.tips_shown} | last error: {lv.last_error or '-'}"
               f" | last model: {getattr(lv, 'model', '') or '-'}")
    out.append("")
    out.append("== Limits ==")
    out.append(f"max requests/day: {s.limits.max_requests_per_day} | max video: {s.limits.max_video_seconds // 60} min | "
               f"language: {s.language.value}")
    out.append(f"startup problems: {getattr(win, 'startup_errors', []) or '-'}")
    out.append("")
    out.append("== Recent warnings / errors (app.log) ==")
    out.extend(_tail_warnings(win.paths.logs_dir / "app.log") or ["(none)"])
    rec_log = _tail_warnings(win.paths.logs_dir / "recorder.log", 15)
    if rec_log:
        out.append("")
        out.append("== Recorder log ==")
        out.extend(rec_log)
    text = "\n".join(out)
    return scrub(redact(text))   # belt and braces: nothing key-like ever leaves
