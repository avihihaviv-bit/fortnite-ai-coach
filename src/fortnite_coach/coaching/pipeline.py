"""The analysis pipeline. Runs on a worker thread, only after the user confirmed.

plan segments -> usage check -> cached results? -> analysis copy -> upload (or reuse)
-> one request per uncached segment -> validate -> merge -> save report + mistakes + XP.

Honesty rules enforced here:
- Segments that fail are recorded as "not analyzed" in the coverage, never filled in.
- If no segment succeeds, no report is saved.
- Cancel stops between steps; a cancelled session has no report.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from fortnite_coach.ai import request_cache, usage_tracker
from fortnite_coach.ai.gemini_config import DEPTH_PROFILES, PROMPT_VERSION
from fortnite_coach.ai.gemini_response_parser import ParsedSegment, load_segment_result, shift_segment, validate_segment
from fortnite_coach.ai.gemini_service import GeminiService, UploadedFile
from fortnite_coach.ai.schemas import SegmentResult
from fortnite_coach.coaching.aggregate import aggregate
from fortnite_coach.coaching.fight_windows import (
    MAX_WINDOWS, SCAN_SYSTEM, SHORT_VIDEO_S, ScanResult, build_windows, gaps, parse_scan,
    scan_prompt,
)
from fortnite_coach.coaching.levels import level_from_xp
from fortnite_coach.coaching.prompt_builder import segment_prompt, system_instruction
from fortnite_coach.config.paths import AppPaths
from fortnite_coach.config.settings import AppSettings
from fortnite_coach.core.errors import CoachError, GeminiError, OperationCancelledError, VideoError
from fortnite_coach.core.game_modes import AnalysisDepth, GameMode
from fortnite_coach.db.engine import Database
from fortnite_coach.db.models import GeminiFile, SessionStatus
from fortnite_coach.db.repositories import knowledge_repo, report_repo, session_repo
from fortnite_coach.video.ffmpeg_tools import find_ffmpeg
from fortnite_coach.video.proxy import make_proxy, proxy_path
from fortnite_coach.video.segments import Segment, plan_segments

log = logging.getLogger(__name__)
# Videos up to this size are sent inside the request (no Files API upload). Requests are limited to
# about 20 MB including base64 overhead, so 14 MB of video is the safe maximum.
INLINE_MAX_MB = 12.0  # base64 adds ~1/3: stays well under Google's 20 MB request limit

FATAL_KEYS = {"gemini.err_key", "gemini.err_quota_daily", "gemini.err_model", "gemini.not_configured",
              "gemini.err_no_free_quota", "gemini.err_region", "gemini.err_file"}

ProgressFn = Callable[[str, int, int], None]  # (i18n step key, current, total)


@dataclass
class AnalysisRequest:
    video_id: int
    video_path: str
    fingerprint: str
    duration_s: float
    mode: GameMode
    depth: AnalysisDepth
    focus: list[str]
    language: str
    start_s: float = 0.0  # analyze from this point (e.g. skip landing/looting in a long match)


@dataclass
class AnalysisPlan:
    segments: list[Segment]
    to_send: int            # requests that will actually be sent (not cached)
    cached: int
    proxy_needed: bool
    minimum: int | None = None  # set when to_send is only an upper bound: the least that makes sense to start with


@dataclass
class AnalysisOutcome:
    session_id: int
    report_id: int | None
    analyzed_segments: int
    failed_segments: int
    xp_gained: int = 0
    xp_skipped_duplicate: bool = False
    levels_gained: int = 0
    errors: list[str] = field(default_factory=list)
    reused_report: bool = False
    fallback_segments: int = 0   # parts analyzed by a backup provider (Gemini could not)


def _cache_key(req: AnalysisRequest, seg: Segment, model: str) -> str:
    # segments are relative to the analysis copy; the cache key uses absolute video times
    return request_cache.make_key(fp=req.fingerprint, start=req.start_s + seg.start_s, end=req.start_s + seg.end_s,
                                  depth=req.depth.value,
                                  focus=sorted(req.focus), mode=req.mode.value, model=model, lang=req.language,
                                  prompt=PROMPT_VERSION)


def _scan_key(req: AnalysisRequest, covered_s: float, model: str) -> str:
    return _cache_key(req, Segment(-1, 0.0, covered_s, True), model + ":scan")


def _cached_windows(db: Database, req: AnalysisRequest, covered_s: float, model: str,
                    limit: int = MAX_WINDOWS) -> list[Segment] | None:
    """Windows of the 'precise' depth when they are already known without a request, else None."""
    if covered_s <= SHORT_VIDEO_S:
        return [Segment(0, 0.0, covered_s, True)]
    text = request_cache.get(db, _scan_key(req, covered_s, model))
    if text is None:
        return None
    try:
        return build_windows(parse_scan(text), covered_s, limit)
    except ValueError:
        return None


def plan(db: Database, settings: AppSettings, req: AnalysisRequest) -> AnalysisPlan:
    remaining = max(0.0, req.duration_s - req.start_s)
    segs = plan_segments(remaining, settings.video.segment_seconds, settings.limits.max_video_seconds)
    analyzed = [s for s in segs if s.analyzed]
    if req.depth is AnalysisDepth.PRECISE and analyzed:
        windows = _cached_windows(db, req, analyzed[-1].end_s, settings.gemini.model)
        if windows is None:  # not scanned yet: the scan + at most MAX_WINDOWS fights
            return AnalysisPlan(segs, 1 + MAX_WINDOWS, 0, proxy_needed=True, minimum=2)
        analyzed = windows or analyzed
    cached = sum(1 for s in analyzed if request_cache.get(db, _cache_key(req, s, settings.gemini.model)))
    to_send = len(analyzed) - cached
    return AnalysisPlan(segs, to_send, cached, proxy_needed=to_send > 0)


def _upload(db: Database, service: GeminiService, proxy: Path, key: str, cancel) -> UploadedFile:
    with db.session() as s:
        row = s.query(GeminiFile).filter_by(proxy_key=key).first()
        known = UploadedFile(row.name, row.uri, row.mime_type) if row else None
    if known and service.file_is_active(known.name):
        return known  # Google still has it (files live ~48 h): no second upload
    f = service.upload_video(proxy, "video/mp4", cancel)
    usage_tracker.record(db, model=service.model, kind="upload", success=True)
    with db.session() as s:
        row = s.query(GeminiFile).filter_by(proxy_key=key).first()
        if row is None:
            s.add(GeminiFile(proxy_key=key, name=f.name, uri=f.uri, mime_type=f.mime_type))
        else:
            row.name, row.uri, row.mime_type = f.name, f.uri, f.mime_type
    return f


# Gemini errors after which a video part is sent to the next provider (when the player has one)
FALLBACK_KEYS = {"gemini.err_quota_daily", "gemini.err_no_free_quota", "gemini.err_rate_limit", "gemini.err_server",
                 "gemini.err_model", "gemini.err_network", "gemini.err_key", "gemini.err_region",
                 "gemini.not_configured", "gemini.err_processing", "gemini.err_unknown"}

FRAMES_NOTE = ("IMPORTANT: you are given {n} STILL FRAMES (not a video) taken from {start} to {end}, each labelled "
               "with its time. Judge only what the frames show; timestamps are approximate (use the nearest frame). "
               "There is no audio and motion between frames is unknown: set every stats count to null.")


def _fallback_segment(router, ffmpeg: str, proxy: Path, seg: Segment, system: str, prompt: str,
                      cancel: threading.Event) -> tuple[str, str, str]:
    """One video part on the next provider: real video (e.g. OpenRouter's free video models) if possible,
    otherwise still frames for an image model (e.g. Groq). Returns (json text, "provider:model", mode)."""
    from fortnite_coach.ai.providers.base import COMPLEX, AIRequest, Media
    from fortnite_coach.ai.router import RouterError
    from fortnite_coach.video.fallback_media import fmt, segment_clip, segment_frames

    length = seg.end_s - seg.start_s
    clip = segment_clip(ffmpeg, proxy, seg.start_s, length)
    if cancel.is_set():
        raise OperationCancelledError()
    if clip is not None:
        req = AIRequest(task="analysis", system=system, prompt=prompt, tier=COMPLEX, temperature=0.2,
                        media=[Media("video", clip, "video/mp4")], json_schema=SegmentResult)
        try:
            r = router.run(req, timeout_s=240, deadline_s=420, exclude={"gemini"})
            return r.text, f"{r.provider}:{r.model}", "video"
        except RouterError as e:
            if e.i18n_key != "providers.err_none_available" and not e.attempts:
                raise
            log.info("No backup provider could take the video part (%s); trying still frames", e.i18n_key)
    frames = segment_frames(ffmpeg, proxy, seg.start_s, length, count=10)
    if cancel.is_set():
        raise OperationCancelledError()
    note = FRAMES_NOTE.format(n=len(frames), start=fmt(seg.start_s), end=fmt(seg.end_s))
    req = AIRequest(task="analysis", system=system + "\n" + note, prompt=prompt, tier=COMPLEX, temperature=0.2,
                    media=[Media("image", data, "image/jpeg", label) for label, data in frames],
                    json_schema=SegmentResult)
    r = router.run(req, timeout_s=180, deadline_s=360, exclude={"gemini"})
    return r.text, f"{r.provider}:{r.model}", "frames"


def _window_clip(settings: AppSettings, paths: AppPaths, req: AnalysisRequest, seg: Segment, cancel) -> UploadedFile:
    start = req.start_s + seg.start_s
    out = proxy_path(paths.clips_dir, req.fingerprint, 720, seg.length_s, start)
    clip = make_proxy(find_ffmpeg(settings.ffmpeg_path), Path(req.video_path), out, height=720,
                      max_seconds=seg.length_s, start_s=start, cancel=cancel)
    return UploadedFile("", "", "video/mp4", inline_path=clip)


def _find_windows(db: Database, service: GeminiService, settings: AppSettings, req: AnalysisRequest, uploaded,
                  covered_s: float, model: str, progress: ProgressFn, cancel) -> list[Segment]:
    """Quick low-resolution pass over the whole copy -> the fights. [] = analyze the video the regular way."""
    known = _cached_windows(db, req, covered_s, model)
    if known is not None or uploaded is None:
        return known or []
    progress("job.scan", 0, 0)
    try:
        res = service.generate_segment(uploaded, 0.0, covered_s, 1.0, True, SCAN_SYSTEM, scan_prompt(covered_s),
                                       ScanResult, cancel, whole_video=True)
        usage_tracker.record(db, model=model, kind="analysis", success=True, prompt_tokens=res.prompt_tokens,
                             output_tokens=res.output_tokens)
        windows = build_windows(parse_scan(res.text), covered_s)
    except (GeminiError, ValueError) as e:
        # the regular path reports the real reason (or switches provider) if Gemini is really unavailable
        log.warning("Fight scan failed, analyzing the whole video instead: %s", str(e)[:200])
        return []
    request_cache.put(db, _scan_key(req, covered_s, model), res.text)
    log.info("Fight scan: %d windows in %.0f s", len(windows), covered_s)
    return windows


def run_analysis(
    db: Database, paths: AppPaths, settings: AppSettings, service: GeminiService, req: AnalysisRequest,
    progress: ProgressFn = lambda *_: None, cancel: threading.Event | None = None, router=None,
) -> AnalysisOutcome:
    cancel = cancel or threading.Event()
    model = settings.gemini.model
    profile = DEPTH_PROFILES[req.depth]

    def check_cancel():
        if cancel.is_set():
            raise OperationCancelledError()

    progress("job.checking", 0, 0)
    p = plan(db, settings, req)
    analyzed_segs = [s for s in p.segments if s.analyzed]
    if not analyzed_segs:
        raise VideoError("nothing to analyze", i18n_key="video.err_unreadable")
    if p.to_send == 0:
        existing = report_repo.find_report(db, req.fingerprint, req.mode.value, req.depth.value, req.focus)
        if existing is not None:  # identical analysis already in history: show it, send nothing
            return AnalysisOutcome(session_id=0, report_id=existing, analyzed_segments=0, failed_segments=0,
                                   reused_report=True)
    usage_tracker.check_budget(db, settings.limits, (p.minimum or p.to_send) + (1 if p.proxy_needed else 0))

    def _gemini_has_key() -> bool:
        try:
            return bool(service is not None and service._key())
        except Exception:
            return False

    can_fallback = bool(router is not None and settings.ai.analysis_fallback and any(
        router.keys.refs(pid) for pid in router.order() if pid != "gemini"))
    gemini_down = "gemini" in settings.ai.disabled or not _gemini_has_key()
    if not gemini_down and can_fallback and router.is_blocked("gemini", model) in ("exhausted", "invalid"):
        gemini_down = True  # known to be out of quota / key invalid: don't waste a request, go to the backup
    if gemini_down and not can_fallback:
        raise GeminiError("no provider", i18n_key="gemini.not_configured")

    session_id = session_repo.create_session(db, req.video_id, req.mode, req.depth, req.focus)
    session_repo.set_status(db, session_id, SessionStatus.ANALYZING)
    outcome = AnalysisOutcome(session_id, None, 0, 0)
    try:
        uploaded: UploadedFile | None = None
        proxy: Path | None = None
        if p.proxy_needed:
            check_cancel()
            progress("job.preparing", 0, 0)
            covered_s = analyzed_segs[-1].end_s
            out = proxy_path(paths.clips_dir, req.fingerprint, profile.proxy_height, covered_s, req.start_s)
            proxy = make_proxy(find_ffmpeg(settings.ffmpeg_path), Path(req.video_path), out,
                               height=profile.proxy_height, max_seconds=covered_s, start_s=req.start_s, cancel=cancel)
            size_mb = proxy.stat().st_size / 1_048_576
            if size_mb > settings.limits.max_upload_mb:
                raise VideoError(f"{size_mb:.0f} MB", i18n_key="video.err_too_big")
            check_cancel()
            progress("job.uploading", 0, 0)
            if size_mb <= INLINE_MAX_MB:
                uploaded = UploadedFile("", "", "video/mp4", inline_path=proxy)  # short video: no upload step
            elif not gemini_down:
                try:
                    uploaded = _upload(db, service, proxy, out.name, cancel)
                except GeminiError as e:
                    if not (can_fallback and e.i18n_key in FALLBACK_KEYS):
                        raise
                    gemini_down = True  # Gemini cannot take the video: every part goes to the backup provider

        knowledge = [(e.title, e.content) for e in knowledge_repo.current_entries(db) if e.kind == "fundamental"]
        season = [(e.title, e.content, f"{e.retrieved_at:%Y-%m-%d}", e.source_name or "")
                  for e in knowledge_repo.season_facts(db)]
        system = system_instruction(req.mode, req.focus, req.language, knowledge, season,
                                    getattr(settings, "player_struggles", ""))
        parsed: list[ParsedSegment] = []
        raw: list[dict] = []
        coverage: list[dict] = []
        fatal: str | None = None
        first_detail = ""
        whole = len(analyzed_segs) == 1 and len(p.segments) == 1  # one segment = the whole copy: no cut points
        ffmpeg_bin = find_ffmpeg(settings.ffmpeg_path) if can_fallback else ""

        def do_fallback(entry: dict, seg: Segment, i: int) -> bool:
            """Analyze this part on the next provider. True when it worked."""
            nonlocal fatal
            from fortnite_coach.ai.router import RouterError
            from fortnite_coach.core.errors import UsageLimitExceededError

            if proxy is None:
                return False
            try:
                usage_tracker.check_budget(db, settings.limits, 1)
                progress("job.fallback", i + 1, len(analyzed_segs))
                text, by, mode = _fallback_segment(router, ffmpeg_bin, proxy, seg, system,
                                                   segment_prompt(seg.start_s, seg.end_s, i, len(analyzed_segs)),
                                                   cancel)
                result = load_segment_result(text)
                if mode == "frames":
                    result.stats = None  # shots/edits cannot be counted from still frames
            except OperationCancelledError:
                raise
            except UsageLimitExceededError:
                entry["note"] = fatal = "error.usage_limit"
                return False
            except (RouterError, GeminiError, VideoError) as fe:
                key = getattr(fe, "i18n_key", "error.gemini")
                log.warning("Backup analysis of part %d failed: %s", seg.index, key)
                entry["note"] = key
                if gemini_down and key in ("providers.err_all_limited", "providers.err_all_auth",
                                           "providers.err_none_available"):
                    fatal = key  # nothing left that could analyze the remaining parts
                return False
            parsed.append(shift_segment(validate_segment(result, seg.index, seg.start_s, seg.end_s), off))
            raw.append(json.loads(result.model_dump_json()))
            request_cache.put(db, _cache_key(req, seg, by), text)
            # also under the regular key: re-analyzing the same video reuses this answer instead of resending
            if not windowed:  # window answers use clip time, this one uses the time of the whole copy
                request_cache.put(db, _cache_key(req, seg, model), text)
            entry.update(analyzed=True, note="", by=by, mode=mode)
            outcome.analyzed_segments += 1
            outcome.fallback_segments += 1
            return True

        off = req.start_s
        seg_list, windowed = p.segments, False
        if req.depth is AnalysisDepth.PRECISE:
            covered_s = analyzed_segs[-1].end_s
            windows = None if gemini_down else _find_windows(db, service, settings, req, uploaded, covered_s, model,
                                                             progress, cancel)
            left = settings.limits.max_requests_per_day - usage_tracker.requests_today(db)
            if windows and p.minimum and 0 < left < len(windows):
                # today's limit does not cover every fight: take the most intense ones it does cover
                windows = _cached_windows(db, req, covered_s, model, limit=left)
            if windows:
                seg_list, analyzed_segs, windowed, whole = windows, windows, True, False
            else:  # nothing found (or Gemini is not available): the whole video at the standard frame rate
                profile = DEPTH_PROFILES[AnalysisDepth.STANDARD]
                if p.proxy_needed:  # a long video can need more requests than the fights would have
                    usage_tracker.check_budget(db, settings.limits, len(analyzed_segs))
        if off > 0:
            coverage.append({"index": -1, "start_s": 0.0, "end_s": round(off, 3), "analyzed": False, "note": "before_start"})
        if windowed:
            for a, b in gaps(seg_list, covered_s):
                coverage.append({"index": -1, "start_s": round(a + off, 3), "end_s": round(b + off, 3),
                                 "analyzed": False, "note": "report.no_fight"})
            coverage += [{"index": s.index, "start_s": round(s.start_s + off, 3), "end_s": round(s.end_s + off, 3),
                          "analyzed": False, "note": "over_limit"} for s in p.segments if not s.analyzed]
        for i, seg in enumerate(seg_list):
            entry = {"index": seg.index, "start_s": round(seg.start_s + off, 3), "end_s": round(seg.end_s + off, 3),
                     "analyzed": False, "note": ""}
            coverage.append(entry)
            if not seg.analyzed:
                entry["note"] = "over_limit"
                continue
            if fatal:
                entry["note"] = fatal
                outcome.failed_segments += 1
                continue
            check_cancel()
            progress("job.segment", i + 1, len(analyzed_segs))
            key = _cache_key(req, seg, model)
            text = request_cache.get(db, key)
            from_cache = text is not None
            if gemini_down and not from_cache:  # Gemini unusable (no key / quota / down): use the backup provider
                if not do_fallback(entry, seg, i):
                    entry["note"] = entry["note"] or "gemini.not_configured"
                    outcome.failed_segments += 1
                    outcome.errors.append(entry["note"])
                continue
            # a fight window is sent as its own exact clip, so its timestamps cannot be misread
            t0, t1, shift = (0.0, seg.length_s, off + seg.start_s) if windowed else (seg.start_s, seg.end_s, off)
            try:
                def ask():
                    source = _window_clip(settings, paths, req, seg, cancel) if windowed else uploaded
                    res = service.generate_segment(source, t0, t1, profile.fps, profile.low_resolution,
                                                   system, segment_prompt(t0, t1, i, len(analyzed_segs)),
                                                   SegmentResult, cancel, whole_video=whole or windowed)
                    usage_tracker.record(db, model=model, kind="analysis", success=True,
                                         prompt_tokens=res.prompt_tokens, output_tokens=res.output_tokens)
                    return res.text

                if not from_cache:
                    text = ask()
                try:
                    result = load_segment_result(text)
                except GeminiError:
                    if from_cache:
                        raise
                    # One retry when the answer is not valid JSON (rare, but happens with long answers).
                    usage_tracker.check_budget(db, settings.limits, 1)
                    text = ask()
                    result = load_segment_result(text)
                if not from_cache:
                    request_cache.put(db, key, text)
                else:
                    usage_tracker.record(db, model=model, kind="analysis", success=True, cache_hit=True)
                parsed.append(shift_segment(validate_segment(result, seg.index, t0, t1), shift))
                raw.append(json.loads(text))
                entry["analyzed"] = True
                outcome.analyzed_segments += 1
            except OperationCancelledError:
                raise
            except GeminiError as e:
                if (not windowed and e.i18n_key in ("gemini.err_file", "gemini.err_model") and uploaded is not None
                        and uploaded.inline_path is None and p.proxy_needed
                        and proxy.stat().st_size / 1_048_576 <= INLINE_MAX_MB):
                    # The uploaded file could not be found: send the video inside the request instead.
                    uploaded = UploadedFile("", "", "video/mp4", inline_path=proxy)
                    try:
                        text = service.generate_segment(uploaded, seg.start_s, seg.end_s, profile.fps,
                                                        profile.low_resolution, system,
                                                        segment_prompt(seg.start_s, seg.end_s, i, len(analyzed_segs)),
                                                        SegmentResult, cancel, whole_video=whole).text
                        result = load_segment_result(text)
                        request_cache.put(db, key, text)
                        usage_tracker.record(db, model=model, kind="analysis", success=True)
                        parsed.append(shift_segment(validate_segment(result, seg.index, seg.start_s, seg.end_s), off))
                        raw.append(json.loads(text))
                        entry["analyzed"] = True
                        outcome.analyzed_segments += 1
                        continue
                    except GeminiError as e2:
                        e = e2
                first_detail = first_detail or str(e)
                usage_tracker.record(db, model=model, kind="analysis", success=False, error_code=e.i18n_key)
                if router is not None:
                    from fortnite_coach.ai.providers.gemini import _KIND
                    from fortnite_coach.ai.providers.base import ProviderError as _PE

                    router.observe("gemini", "main", model, _PE(_KIND.get(e.i18n_key, "unavailable"), str(e)[:200]))
                if can_fallback and e.i18n_key in FALLBACK_KEYS:
                    if e.i18n_key in FATAL_KEYS:
                        gemini_down = True  # skip Gemini for the remaining parts of this video
                    if do_fallback(entry, seg, i):
                        continue
                entry["note"] = e.i18n_key
                outcome.failed_segments += 1
                outcome.errors.append(e.i18n_key)
                if e.i18n_key in FATAL_KEYS:
                    fatal = e.i18n_key

        if not parsed:
            session_repo.set_status(db, session_id, SessionStatus.FAILED)
            # Keep Google's own words for the user (the first real error), not a generic message.
            raise GeminiError(first_detail or "no segment analyzed",
                              i18n_key=outcome.errors[0] if outcome.errors else "error.gemini")

        progress("job.saving", 0, 0)
        agg = aggregate(parsed)
        before = sum(report_repo.xp_totals(db).values())
        award = not report_repo.xp_already_awarded(db, req.fingerprint)
        outcome.report_id = report_repo.save_report(db, session_id, model=model, prompt_version=PROMPT_VERSION,
                                                    agg=agg, coverage=coverage, raw=raw, award_xp=award)
        outcome.xp_skipped_duplicate = not award and bool(agg.xp)
        outcome.xp_gained = sum(x.amount for x in agg.xp) if award else 0
        outcome.levels_gained = level_from_xp(before + outcome.xp_gained).level - level_from_xp(before).level
        from fortnite_coach.coaching.training_plan import generate_plan

        generate_plan(db)  # the plan always follows the latest evidence
        return outcome
    except OperationCancelledError:
        session_repo.set_status(db, session_id, SessionStatus.CANCELLED)
        raise
    except CoachError:
        if outcome.report_id is None:
            session_repo.set_status(db, session_id, SessionStatus.FAILED)
        raise
