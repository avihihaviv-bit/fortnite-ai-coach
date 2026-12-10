"""Application settings (non-secret).

The Gemini API key is NOT part of these settings: it is stored only in the
OS credential store (Windows Credential Manager) - see ai/key_store.py.
Settings are persisted in the SQLite `settings` table (see db/).
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class Language(str, Enum):
    HEBREW = "he"
    ENGLISH = "en"


class UsageLimits(BaseModel):
    """Hard limits checked BEFORE any Gemini request is sent."""

    max_requests_per_day: int = Field(default=20, ge=0, le=1000)
    max_video_seconds: int = Field(default=600, ge=10, le=3600)  # 10 minutes = about 5 requests
    max_frames_per_analysis: int = Field(default=24, ge=1, le=200)
    max_upload_mb: int = Field(default=100, ge=1, le=2000)


class GeminiSettings(BaseModel):
    # Free-tier-first: a Flash-class model. The connection test checks that the
    # model actually exists for the user's key; we never switch models silently.
    model: str = "gemini-2.5-flash"
    request_timeout_s: int = Field(default=180, ge=10, le=900)
    max_retries: int = Field(default=3, ge=0, le=5)
    # The user must explicitly acknowledge that their account may be billed
    # before the app sends requests to a model they marked as paid.
    paid_usage_acknowledged: bool = False
    # Result of the last connection test (facts only; None = never tested).
    last_test_ok: bool | None = None
    last_test_at: str | None = None
    last_test_error: str | None = None
    last_test_detail: str = ""
    available_models: list[str] = Field(default_factory=list)
    model_user_chosen: bool = False  # True once the user picks a model; then it is never auto-replaced


class RecordingSettings(BaseModel):
    """User-controlled recording. Nothing is ever recorded automatically."""

    output_dir: str | None = None          # None -> ~/Videos/Fortnite AI Coach
    resolution: str = Field(default="native", pattern="^(native|1440p|1080p|720p)$")
    fps: int = Field(default=60, ge=24, le=144)
    quality: str = Field(default="medium", pattern="^(low|medium|high)$")
    encoder: str = "auto"                  # auto or a detected encoder name
    audio_device: str | None = None        # DirectShow device name; None = video only
    monitor_index: int = Field(default=0, ge=0, le=8)
    start_mode: str = Field(default="record", pattern="^(record|record_live|live)$")
    hotkey_toggle: str = "F2"              # one key: start / stop a regular recording
    auto_load: bool = True                 # after stopping, load the video into Gameplay Analysis automatically
    auto_analyze: bool = False             # opt-in: also analyze it right away (no confirmation; uses requests)
    hotkey_start: str = "Ctrl+Shift+F9"
    hotkey_stop: str = "Ctrl+Shift+F10"
    hotkeys_enabled: bool = True


class LiveSettings(BaseModel):
    """Experimental Live Coach: short tips from a few screenshots, shown top-left. Off until the user enables it."""

    acknowledged: bool = False             # user accepted: practice only, uses requests, small FPS cost
    interval_s: int = Field(default=40, ge=15, le=120)   # one tip request every N seconds
    frames: int = Field(default=5, ge=2, le=10)          # screenshots per request (one every 2 s)
    max_tips_per_day: int = Field(default=40, ge=1, le=500)
    show_seconds: int = Field(default=12, ge=4, le=60)
    hotkey: str = "F3"
    model: str = ""                        # "" = automatic (a flash-lite model: separate free quota)


class VideoSettings(BaseModel):
    segment_seconds: int = Field(default=120, ge=30, le=600)


class AISettings(BaseModel):
    """Multi-provider routing. Keys are NOT here (Credential Manager / environment variables only)."""

    order: list[str] = Field(default_factory=lambda: ["gemini", "openrouter", "groq"])  # primary first
    disabled: list[str] = Field(default_factory=list)
    key_ids: dict[str, list[str]] = Field(default_factory=dict)  # provider -> non-secret labels of saved keys
    models: dict[str, str] = Field(default_factory=dict)         # "provider:tier" -> model chosen by the user
    analysis_fallback: bool = True   # if Gemini cannot analyze a video part, try the next provider


class WeeklyPrefs(BaseModel):
    """The player's limits for the weekly plan."""

    days_per_week: int = Field(default=4, ge=1, le=7)
    minutes_per_day: int = Field(default=45, ge=15, le=240)
    weekdays: list[int] = Field(default_factory=list)   # 0=Monday .. 6=Sunday; empty = spread automatically
    goal: str = Field(default="", max_length=300)


class AppSettings(BaseModel):
    settings_version: int = 1  # missing in old saved settings -> upgraded on load
    language: Language = Language.HEBREW
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    confirm_before_each_request: bool = True
    hardware_checked: bool = False  # onboarding: the user ran "Check hardware" successfully at least once
    player_struggles: str = Field(default="", max_length=600)  # in the player's own words; used in every analysis
    focus_reminder: bool = True  # when recording / Live starts: show your #1 thing to work on (from past reports)
    check_updates: bool = True  # look for a newer version once at startup (only tells you; never installs by itself)
    close_to_tray: bool = True  # keep running in the tray so recording hotkeys keep working
    gemini: GeminiSettings = Field(default_factory=GeminiSettings)
    limits: UsageLimits = Field(default_factory=UsageLimits)
    recording: RecordingSettings = Field(default_factory=RecordingSettings)
    video: VideoSettings = Field(default_factory=VideoSettings)
    live: LiveSettings = Field(default_factory=LiveSettings)
    ai: AISettings = Field(default_factory=AISettings)
    weekly: WeeklyPrefs = Field(default_factory=WeeklyPrefs)
    clip_folders: list[str] = Field(default_factory=list)
