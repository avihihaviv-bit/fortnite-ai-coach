"""Common contract for every AI provider (Gemini, Groq, OpenRouter, and any added later).

A provider turns an AIRequest into an AIResponse, or raises ProviderError with a `kind` the router
understands. Providers never retry and never switch keys/models themselves: the router decides.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field

# capabilities
TEXT, IMAGES, VIDEO, JSON, STREAM, SEARCH = "text", "images", "video", "json", "stream", "search"
# request tiers (model choice by complexity)
FAST, STANDARD, COMPLEX = "fast", "standard", "complex"


class Kind:
    AUTH = "auth"                    # key invalid / revoked / no permission -> this key is unusable
    RATE_LIMIT = "rate_limit"        # too many requests right now -> wait (cool down) this provider
    QUOTA = "quota"                  # daily / free quota used up -> provider unusable until reset
    UNAVAILABLE = "unavailable"      # 5xx / overloaded -> retry with backoff, then next provider
    MODEL = "model"                  # model not found / retired / not allowed for this key -> next model
    BAD_REQUEST = "bad_request"      # the request itself is wrong -> do not resend it elsewhere
    BLOCKED = "blocked"              # safety block -> do not resend it elsewhere
    NETWORK = "network"              # could not connect -> retry with backoff
    TIMEOUT = "timeout"              # no answer in time -> retry with backoff
    UNSUPPORTED = "unsupported"      # this provider cannot do this kind of request


RETRYABLE = {Kind.UNAVAILABLE, Kind.NETWORK, Kind.TIMEOUT}
FAILOVER = {Kind.AUTH, Kind.RATE_LIMIT, Kind.QUOTA, Kind.UNAVAILABLE, Kind.MODEL, Kind.NETWORK, Kind.TIMEOUT,
            Kind.UNSUPPORTED}


class ProviderError(Exception):
    def __init__(self, kind: str, detail: str = "", *, status: int | None = None, retry_after: float | None = None):
        super().__init__(detail or kind)
        self.kind, self.detail, self.status, self.retry_after = kind, detail, status, retry_after


@dataclass
class Media:
    kind: str          # "image" | "video"
    data: bytes
    mime: str
    label: str = ""    # e.g. the timestamp of a frame ("01:24")


@dataclass
class AIRequest:
    task: str                          # "coach", "live", "analysis", ... (for logs and usage)
    system: str
    prompt: str
    media: list[Media] = field(default_factory=list)
    json_schema: type | None = None    # pydantic model: the answer must be JSON of this shape
    tier: str = STANDARD
    max_tokens: int | None = None
    temperature: float = 0.3

    def needs(self) -> set[str]:
        n = {TEXT}
        if any(m.kind == "image" for m in self.media):
            n.add(IMAGES)
        if any(m.kind == "video" for m in self.media):
            n.add(VIDEO)
        if self.json_schema is not None:
            n.add(JSON)
        return n


@dataclass
class AIResponse:
    text: str
    provider: str = ""
    model: str = ""
    key_id: str = ""
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int = 0


class Provider(ABC):
    id: str = ""
    label: str = ""
    max_images: int = 10
    key_hint: str = ""          # where to get a key (shown in the providers screen)

    @abstractmethod
    def capabilities(self, model: str) -> set[str]: ...

    @abstractmethod
    def models_for(self, tier: str, needs: set[str], available: list[str] | None = None) -> list[str]:
        """Models to try for this request, best first (only free-tier models)."""

    @abstractmethod
    def generate(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> AIResponse: ...

    def stream(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> Iterator[str]:
        """Yield text chunks. Default: no real streaming, one chunk."""
        yield self.generate(req, api_key, model, timeout_s).text

    def list_models(self, api_key: str, timeout_s: float = 20) -> list[str]:
        return []


_KEY_LIKE = re.compile(r"(AIza[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z]{20,}|sk-or-[0-9A-Za-z\-_]{20,}|Bearer\s+\S+)")


def scrub(text: str) -> str:
    """Remove anything that looks like a key before text goes to logs or the screen."""
    return _KEY_LIKE.sub("[REDACTED]", text or "")
