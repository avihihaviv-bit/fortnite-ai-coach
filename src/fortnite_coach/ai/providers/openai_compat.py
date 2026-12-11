"""Providers that speak the OpenAI-compatible Chat Completions API: Groq and OpenRouter.

Only free models are chosen automatically (OpenRouter: price 0 in its public model list).
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator

from fortnite_coach.ai.providers.base import (
    COMPLEX, FAST, IMAGES, JSON, STREAM, TEXT, VIDEO, AIRequest, AIResponse, Kind, Provider, ProviderError, scrub,
)
from fortnite_coach.ai.providers.http import HttpResponse, TransportError, urllib_transport

_DAILY = re.compile(r"per[ -]?day|daily|tokens per day|requests per day|\bRPD\b|\bTPD\b|free-models-per-day", re.I)


def classify_http(status: int, body: bytes, headers: dict) -> ProviderError:
    text = body.decode("utf-8", "replace")[:600]
    try:
        err = json.loads(body).get("error", {})
        msg = err.get("message", "") if isinstance(err, dict) else str(err)
        code = str(err.get("code", "")) if isinstance(err, dict) else ""
    except (ValueError, AttributeError):
        msg, code = text, ""
    detail = scrub(msg or text)[:300]
    low = (msg + " " + code + " " + text).lower()
    retry_after = None
    ra = headers.get("retry-after")
    if ra:
        try:
            retry_after = float(ra)
        except ValueError:
            retry_after = None
    if status in (401, 403):
        return ProviderError(Kind.AUTH, detail, status=status)
    if status == 402:  # OpenRouter: no credits (we only use free models, but a model may stop being free)
        return ProviderError(Kind.QUOTA, detail, status=status)
    if status == 429:
        kind = Kind.QUOTA if _DAILY.search(low) else Kind.RATE_LIMIT
        return ProviderError(kind, detail, status=status, retry_after=retry_after)
    if status == 404 or "model_not_found" in low or "does not exist" in low or "no endpoints found" in low \
            or "decommissioned" in low or "not a valid model" in low:
        return ProviderError(Kind.MODEL, detail, status=status)
    if status in (500, 502, 503, 504, 529):
        return ProviderError(Kind.UNAVAILABLE, detail, status=status, retry_after=retry_after)
    if status == 400 and ("image" in low or "video" in low) and ("support" in low or "not allowed" in low):
        return ProviderError(Kind.UNSUPPORTED, detail, status=status)
    if status in (400, 413, 422) and any(w in low for w in (
            "response_format", "json mode", "json_object", "structured output", "context length", "context_length",
            "maximum context", "too large", "too long", "payload", "request entity", "max_tokens", "reduce the length")):
        # this model/provider cannot take this request (option or size) - another one may: not a content error
        return ProviderError(Kind.UNSUPPORTED, detail, status=status)
    if status in (400, 413, 422):
        if "safety" in low or "moderation" in low or "flagged" in low:
            return ProviderError(Kind.BLOCKED, detail, status=status)
        return ProviderError(Kind.BAD_REQUEST, detail, status=status)
    return ProviderError(Kind.UNAVAILABLE if status >= 500 else Kind.BAD_REQUEST, detail, status=status)


def _schema_text(schema: type) -> str:
    return json.dumps(schema.model_json_schema(), ensure_ascii=False)[:6000]


class OpenAICompatProvider(Provider):
    base_url = ""
    extra_headers: dict = {}

    def __init__(self, transport=urllib_transport):
        self.transport = transport

    # ---- request building --------------------------------------------------------------------
    def _content(self, req: AIRequest, model: str) -> list | str:
        caps = self.capabilities(model)
        if not req.media:
            return req.prompt
        parts: list[dict] = []
        images = [m for m in req.media if m.kind == "image"]
        videos = [m for m in req.media if m.kind == "video"]
        if videos and VIDEO not in caps:
            raise ProviderError(Kind.UNSUPPORTED, f"{self.id}/{model}: no video input")
        if images and IMAGES not in caps:
            raise ProviderError(Kind.UNSUPPORTED, f"{self.id}/{model}: no image input")
        if len(images) > self.max_images:  # keep evenly spaced frames, never fail on count
            step = len(images) / self.max_images
            images = [images[int(i * step)] for i in range(self.max_images)]
        for v in videos:
            url = f"data:{v.mime};base64,{base64.b64encode(v.data).decode()}"
            parts.append({"type": "video_url", "video_url": {"url": url}})
        for im in images:
            if im.label:
                parts.append({"type": "text", "text": f"[frame at {im.label}]"})
            url = f"data:{im.mime};base64,{base64.b64encode(im.data).decode()}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
        parts.append({"type": "text", "text": req.prompt})
        return parts

    def _body(self, req: AIRequest, model: str, stream: bool) -> dict:
        system = req.system
        if req.json_schema is not None:
            system += ("\n\nAnswer with ONLY one JSON object (no markdown, no code fences) matching this JSON "
                       f"schema:\n{_schema_text(req.json_schema)}")
        body = {"model": model, "temperature": req.temperature,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": self._content(req, model)}]}
        if req.max_tokens:
            body["max_tokens"] = req.max_tokens
        if req.json_schema is not None and JSON in self.capabilities(model):
            body["response_format"] = {"type": "json_object"}
        if stream:
            body["stream"] = True
        return body

    def _headers(self, api_key: str) -> dict:
        return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                "User-Agent": "FortniteAICoach", **self.extra_headers}

    def _post(self, path: str, body: dict, api_key: str, timeout_s: float, stream: bool = False) -> HttpResponse:
        try:
            r = self.transport("POST", self.base_url + path, self._headers(api_key),
                               json.dumps(body).encode(), timeout_s, stream)
        except TransportError as e:
            raise ProviderError(Kind.TIMEOUT if e.kind == "timeout" else Kind.NETWORK, scrub(str(e))[:200]) from e
        if r.status >= 400:
            if r.lines is not None and not r.body:
                r.body = b"".join(r.lines)
            raise classify_http(r.status, r.body, r.headers)
        return r

    # ---- API ---------------------------------------------------------------------------------
    def generate(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> AIResponse:
        start = time.monotonic()
        r = self._post("/chat/completions", self._body(req, model, False), api_key, timeout_s)
        try:
            data = r.json()
        except ValueError as e:
            raise ProviderError(Kind.UNAVAILABLE, "invalid response") from e
        if isinstance(data.get("error"), dict):  # OpenRouter may answer 200 with an error object
            err = data["error"]
            raise classify_http(int(err.get("code") or 502) if str(err.get("code", "")).isdigit() else 502,
                                json.dumps(data).encode(), {})
        choices = data.get("choices") or []
        text = ((choices[0].get("message") or {}).get("content") if choices else None) or ""
        if not text.strip():
            reason = choices[0].get("finish_reason") if choices else ""
            kind = Kind.BLOCKED if reason in ("content_filter", "safety") else Kind.UNAVAILABLE
            raise ProviderError(kind, f"empty answer ({reason})")
        usage = data.get("usage") or {}
        return AIResponse(text, self.id, data.get("model") or model, "", usage.get("prompt_tokens"),
                          usage.get("completion_tokens"), int((time.monotonic() - start) * 1000))

    def stream(self, req: AIRequest, api_key: str, model: str, timeout_s: float) -> Iterator[str]:
        r = self._post("/chat/completions", self._body(req, model, True), api_key, timeout_s, stream=True)
        if r.lines is None:  # transport could not stream: whole answer at once
            data = r.json()
            yield ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            return
        for raw in self._iter_lines(r.lines):
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue  # comments / keep-alives (": OPENROUTER PROCESSING")
            payload = line[5:].strip()
            if payload == "[DONE]":
                return
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            if isinstance(data.get("error"), dict):
                raise ProviderError(Kind.UNAVAILABLE, scrub(str(data["error"].get("message", "")))[:200])
            delta = ((data.get("choices") or [{}])[0].get("delta") or {}).get("content")
            if delta:
                yield delta

    @staticmethod
    def _iter_lines(lines) -> Iterator[bytes]:
        """Read the event stream; a timeout / dropped connection while reading becomes a ProviderError."""
        it = iter(lines)
        while True:
            try:
                raw = next(it)
            except StopIteration:
                return
            except (TimeoutError, OSError) as e:  # socket.timeout is a TimeoutError subclass
                kind = Kind.TIMEOUT if isinstance(e, TimeoutError) else Kind.NETWORK
                raise ProviderError(kind, scrub(str(e))[:200]) from e
            yield raw

    def list_models(self, api_key: str, timeout_s: float = 20) -> list[str]:
        try:
            r = self.transport("GET", self.base_url + "/models", self._headers(api_key), None, timeout_s, False)
        except TransportError as e:
            raise ProviderError(Kind.TIMEOUT if e.kind == "timeout" else Kind.NETWORK, scrub(str(e))[:200]) from e
        if r.status >= 400:
            raise classify_http(r.status, r.body, r.headers)
        return [m.get("id", "") for m in (r.json().get("data") or []) if m.get("id")]


class GroqProvider(OpenAICompatProvider):
    """Groq: very fast Llama models on a free tier. Images yes (up to 5 per request), video no."""

    id, label = "groq", "Groq"
    base_url = "https://api.groq.com/openai/v1"
    max_images = 5
    key_hint = "console.groq.com/keys"
    VISION = ("meta-llama/llama-4-scout-17b-16e-instruct", "meta-llama/llama-4-maverick-17b-128e-instruct")
    TEXT_MODELS = {FAST: ("llama-3.1-8b-instant", "llama-3.3-70b-versatile"),
                   "standard": ("llama-3.3-70b-versatile", "meta-llama/llama-4-maverick-17b-128e-instruct"),
                   COMPLEX: ("llama-3.3-70b-versatile", "meta-llama/llama-4-maverick-17b-128e-instruct")}

    NOT_CHAT = ("whisper", "tts", "guard", "embed", "orpheus", "playai", "distil", "prompt-guard", "compound")

    def __init__(self, transport=urllib_transport):
        super().__init__(transport)
        self.available: list[str] = []     # the key's real model list (Groq retires models often)
        self.available_at = 0.0
        self._tried_at = 0.0

    @staticmethod
    def is_vision(model: str) -> bool:
        m = model.lower()
        return "llama-4" in m or "vision" in m or "-vl" in m or "scout" in m or "maverick" in m

    def ensure_catalog(self, api_key: str | None = None) -> None:
        if not api_key or (self.available and time.time() - self.available_at < 6 * 3600):
            return
        if time.time() - self._tried_at < 600:
            return
        self._tried_at = time.time()
        try:
            ids = [m for m in self.list_models(api_key, timeout_s=10) if not any(x in m.lower() for x in self.NOT_CHAT)]
        except ProviderError:
            return
        if ids:
            self.available, self.available_at = ids, time.time()

    def capabilities(self, model: str) -> set[str]:
        caps = {TEXT, JSON, STREAM}
        if self.is_vision(model):
            caps.add(IMAGES)
        return caps

    def models_for(self, tier, needs, available=None):
        if VIDEO in needs:
            return []  # no video input on Groq
        vision = IMAGES in needs
        models = list(self.VISION) if vision else list(self.TEXT_MODELS.get(tier, self.TEXT_MODELS["standard"]))
        live = available or self.available
        if live:  # the preferred models the key really has, then other suitable ones it offers
            kept = [m for m in models if m in live]
            if vision:
                others = [m for m in live if self.is_vision(m)]
            else:  # bigger models first for text
                others = sorted(live, key=lambda m: any(x in m for x in ("70b", "120b", "maverick", "32b")), reverse=True)
            models = list(dict.fromkeys(kept + others))[:3]
        return models


class OpenRouterProvider(OpenAICompatProvider):
    """OpenRouter: one key, many models. Only FREE models are used (price 0), chosen from its public list."""

    id, label = "openrouter", "OpenRouter"
    base_url = "https://openrouter.ai/api/v1"
    max_images = 10
    key_hint = "openrouter.ai/keys"
    extra_headers = {"X-Title": "Fortnite AI Coach"}
    # used until the live model list has been read (they are free on OpenRouter at the time of writing)
    FALLBACK = {"video": ("google/gemma-4-31b-it:free", "nvidia/nemotron-3.5-super-vl:free"),
                "image": ("google/gemma-4-31b-it:free", "openrouter/free"),
                "text": ("google/gemma-4-31b-it:free", "openrouter/free")}

    def __init__(self, transport=urllib_transport):
        super().__init__(transport)
        self.catalog: dict[str, dict] = {}   # model id -> {"inputs": set, "json": bool, "context": int}
        self.catalog_at = 0.0

    def load_catalog(self, timeout_s: float = 20) -> None:
        """Public model list (no key needed). Keeps only free text-output models."""
        r = self.transport("GET", self.base_url + "/models", {"User-Agent": "FortniteAICoach"}, None, timeout_s, False)
        if r.status >= 400:
            raise classify_http(r.status, r.body, r.headers)
        cat = {}
        for m in r.json().get("data") or []:
            p = m.get("pricing") or {}
            try:
                free = all(float(p.get(k) or 0) == 0 for k in ("prompt", "completion", "request", "image"))
            except (TypeError, ValueError):
                free = False
            arch = m.get("architecture") or {}
            if not free or "text" not in (arch.get("output_modalities") or ["text"]):
                continue
            cat[m["id"]] = {"inputs": set(arch.get("input_modalities") or ["text"]),
                            "json": "response_format" in (m.get("supported_parameters") or []),
                            "context": int(m.get("context_length") or 0)}
        if cat:
            self.catalog, self.catalog_at = cat, time.time()

    def ensure_catalog(self, api_key: str | None = None) -> None:
        """Read the public free-model list at most every 6 hours; on failure keep the built-in choices."""
        if self.catalog and time.time() - self.catalog_at < 6 * 3600:
            return
        if time.time() - getattr(self, "_catalog_tried", 0) < 600:
            return
        self._catalog_tried = time.time()
        try:
            self.load_catalog(timeout_s=10)
        except Exception:
            pass

    def capabilities(self, model: str) -> set[str]:
        if model == "openrouter/free":  # picks a different model each time: JSON mode is not guaranteed
            return {TEXT, IMAGES, STREAM}
        info = self.catalog.get(model)
        if info is None:
            ins = {"text", "image", "video"} if model in self.FALLBACK["video"] else {"text", "image"}
            info = {"inputs": ins, "json": True}
        caps = {TEXT, STREAM}
        if "image" in info["inputs"]:
            caps.add(IMAGES)
        if "video" in info["inputs"]:
            caps.add(VIDEO)
        if info.get("json"):
            caps.add(JSON)
        return caps

    def models_for(self, tier, needs, available=None):
        want = "video" if VIDEO in needs else ("image" if IMAGES in needs else "text")
        if not self.catalog:
            return list(self.FALLBACK[want])
        ok = [mid for mid, info in self.catalog.items()
              if (want == "text" or want in info["inputs"]) and (JSON not in needs or info["json"])
              and mid != "openrouter/free" and "lyria" not in mid]
        # bigger context / known strong families first; the auto "openrouter/free" router last
        ok.sort(key=lambda m: (("gemma-4-31b" in m) * 3 + ("nemotron-3.5-super" in m) * 2 + ("gemma" in m),
                               self.catalog[m]["context"]), reverse=True)
        if want != "video" and "openrouter/free" in self.catalog:
            ok.append("openrouter/free")
        return ok[:3]
