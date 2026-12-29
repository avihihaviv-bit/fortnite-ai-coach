"""User data deletion."""

from __future__ import annotations

import shutil
from pathlib import Path

from sqlalchemy import delete

from fortnite_coach.db.engine import Database
from fortnite_coach.db.models import (
    AnalysisCache,
    ApiUsage,
    GeminiFile,
    XpEvent,
    Exercise,
    ExerciseCompletion,
    Mistake,
    Report,
    Session,
    SkillScore,
    TrainingPlan,
    Video,
)


def delete_all_analysis_data(db: Database) -> None:
    """Remove sessions, reports, scores, mistakes, plans and usage history.
    Keeps settings, the player profile and the knowledge base. Never touches the
    user's video files (only their database references)."""
    with db.session() as s:
        for model in (ExerciseCompletion, Exercise, TrainingPlan, XpEvent, Mistake, SkillScore, Report, Session, Video,
                      ApiUsage, AnalysisCache, GeminiFile):
            s.execute(delete(model))
        from fortnite_coach.db.models import Setting

        s.execute(delete(Setting).where(Setting.key.in_(("coach_chat", "weekly_plan"))))  # derived from analyses


def prune_clips(clips_dir: Path, max_bytes: int = 2 * 1024**3, max_age_days: float = 14) -> int:
    """Delete old analysis copies (never the player's own videos): too old, or beyond the size limit.
    They are only a cache: analyzing the video again creates them again. Returns bytes freed."""
    import time

    if not clips_dir.is_dir():
        return 0
    files = []
    for f in clips_dir.glob("*.mp4"):
        try:
            st = f.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, f))
    freed = total = 0
    for mtime, size, f in sorted(files, key=lambda x: x[0], reverse=True):  # newest first
        total += size
        if total > max_bytes or time.time() - mtime > max_age_days * 86400:
            try:
                f.unlink()
                freed += size
            except OSError:
                pass  # in use
    return freed


def clear_cache(cache_dir: Path) -> int:
    """Delete derived frames/clips. Returns bytes freed."""
    freed = 0
    if not cache_dir.exists():
        return 0
    for p in cache_dir.rglob("*"):
        if p.is_file():
            freed += p.stat().st_size
    for child in cache_dir.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
    return freed


def uploaded_file_names(db: Database) -> list[str]:
    from sqlalchemy import select

    with db.session() as s:
        return [n for (n,) in s.execute(select(GeminiFile.name))]


def delete_uploaded_files(db: Database, service) -> tuple[int, int]:
    """Ask Google to delete videos this app uploaded (they expire after ~48 h anyway). Returns (deleted, failed)."""
    from sqlalchemy import delete

    ok = failed = 0
    for name in uploaded_file_names(db):
        if service.delete_file(name):
            ok += 1
            with db.session() as s:
                s.execute(delete(GeminiFile).where(GeminiFile.name == name))
        else:
            failed += 1
    return ok, failed
