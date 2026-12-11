"""Google Gemini as a router provider (text, images, video, JSON, streaming, Google Search grounding).

Video analysis keeps its specialised path in coaching/pipeline.py (upload, fps, cut points); this adapter
serves the general requests (coach, live tips, fallback analysis of a video segment) through the router.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

from fortnite_coach.ai.providers.base import (
    COMPLEX, FAST, IMAGES, JSON, SEARCH, STREAM, TEXT, VIDEO, AIRequest, AIResponse, Kind, Provider, ProviderError,
    scrub,
)

_KIND = {
    "gemini.err_key": Kind.AUTH, "gemini.err_region": Kind.AUTH, "gemini.err_rate_limit": Kind.RATE_LIMIT,
    "gemini.err_quota_daily": Kind.QUOTA, "gemini.err_no_free_quota": Kind.MODEL, "gemini.err_model": Kind.MODEL,
    "gemini.err_server": Kind.UNAVAILABLE, "gemini.err_network": Kind.NETWORK, "gemini.err_blocked": Kind.BLOCKED,
    "gemini.err_bad_request": Kind.BAD_REQUEST, "gemini.err_file": Kind.BAD_REQUEST,
}


def to_provider_error(exc: Exception) -> ProviderError:
    from fortnite_coach.ai.gemini_service import classify

    c = classify(exc)
    kind = _KIND.get(c.i18n_key, Kind.UNAVAILABLE)
    text = f"{exc}"
    if kind == Kind.NETWORK and ("timeout" in text.lower() or "timed out" in text.lower()):
        kind = Kind.TIMEOUT
    from fortnite_coach.logging_setup import google_message

    return ProviderError(kind, scrub(google_message(text))[:300], status=getattr(exc, "code", None),
                         retry_after=c.delay_s)


class GeminiProvider(Provider):
    id, label = "gemini", "Google Gemini"
    max_images = 16
    key_hint = "aistudio.google.com/apikey"

    def __init__(self, settings_provider, client_factory=None):
        self._settings = settings_provider
        self._client_factory = client_factory

    def capabilities(self, model: str) -> set[str]:
        return {TEXT, IMAGES, VIDEO, JSON, STREAM, SEARCH}

    def models_for(self, tier, needs, available=None):
        from fortnite_coach.ai.gemini_config import live_model

        s = self._settings()
        g = s.gemini
        main = g.model
        # fast requests (Live tips) honour the Live model the player picked in older versions too
        chosen = (getattr(getattr(s, "live", None), "model", "") or "") if tier == FAST else ""
        lite = live_model(g.available_models, main, chosen)
        order = [lite, main] if tier == FAST else [main, lite]
        return list(dict.fromkeys(m for m in order if m))

    def _client(self, api_key: str, timeout_s: float):
        if self._client_factory is not None:
            return self._client_factory(api_key, int(timeout_s))
        from google import genai
        from google.genai import types

        return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_s * 1000)))

    def _build(self, req: AIRequest, model: str):
        from google.genai import types

        parts = []
        for m in req.media:
            if m.label:
                parts.append(types.Part(text=f"[frame at {m.label}]"))
            parts.append(types.Part(inline_data=types.Blob(data=m.data, mime_type=m.mime)))
        parts.append(types.Part(text=req.prompt))
        cfg = dict(system_instruction=req.system, temperature=req.temperature)
        if req.max_tokens:
            cfg["max_output_tokens"] = req.max_tokens
        if req.json_schema is not None:
            cfg["response_mime_type"] = "application/json"
            cfg["response_schema"] = req.json_schema
        if req.tier == FAST and req.media:
            cfg["media_resolution"] = types.MediaResolution.MEDIA_RESOLUTION_LOW
        if req.tier == FAST and model.startswith("gemini-2.5") and "pro" not in model:
            cfg["thinking_config"] = types.ThinkingConfig(thinking_budget=0)  # faster short answers
        elif req.max_tokens and req.max_tokens < 1024:
            cfg["max_output_tokens"] = 1024  # thinking models count thinking in the output budget
        return [types.Content(role="user", parts=parts)], types.GenerateContentConfig(**cfg)

    def generate(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> AIResponse:
        start = time.monotonic()
        contents, config = self._build(req, model)
        client = self._client(api_key, timeout_s)  # keep a reference: the SDK closes a client when it is freed
        try:
            resp = client.models.generate_content(model=model, contents=contents, config=config)
        except ProviderError:
            raise
        except Exception as e:
            raise to_provider_error(e) from e
        text = getattr(resp, "text", None) or ""
        if not text.strip():
            raise ProviderError(Kind.BLOCKED if "SAFETY" in str(getattr(resp, "candidates", "")) else Kind.UNAVAILABLE,
                                "empty answer")
        usage = getattr(resp, "usage_metadata", None)
        return AIResponse(text, self.id, model, "", getattr(usage, "prompt_token_count", None),
                          getattr(usage, "candidates_token_count", None), int((time.monotonic() - start) * 1000))

    def stream(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> Iterator[str]:
        contents, config = self._build(req, model)
        client = self._client(api_key, timeout_s)
        fn = getattr(client.models, "generate_content_stream", None)
        if fn is None:  # test doubles / old SDKs: one chunk
            yield self.generate(req, api_key, model, timeout_s).text
            return
        try:
            for chunk in fn(model=model, contents=contents, config=config):
                t = getattr(chunk, "text", None)
                if t:
                    yield t
        except ProviderError:
            raise
        except Exception as e:
            raise to_provider_error(e) from e

    def list_models(self, api_key: str, timeout_s: float = 20) -> list[str]:
        client = self._client(api_key, timeout_s)
        try:
            out = []
            for m in client.models.list():
                name = (getattr(m, "name", "") or "").removeprefix("models/")
                actions = getattr(m, "supported_actions", None)
                if actions is None or "generateContent" in actions:
                    out.append(name)
            return out
        except Exception as e:
            raise to_provider_error(e) from e
