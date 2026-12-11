"""Multi-provider router: real failover logic with scripted providers and scripted HTTP answers (TEST DATA)."""

import json

import keyring
import pytest

from fortnite_coach.ai.provider_keys import ProviderKeys
from fortnite_coach.ai.providers.base import (
    IMAGES, JSON, STREAM, TEXT, VIDEO, AIRequest, AIResponse, Kind, Media, Provider, ProviderError,
)
from fortnite_coach.ai.providers.http import HttpResponse, TransportError
from fortnite_coach.ai.providers.openai_compat import GroqProvider, OpenRouterProvider, classify_http
from fortnite_coach.ai.router import MAX_ATTEMPTS, Router, RouterError, backoff_delay
from fortnite_coach.config.settings import AppSettings
from fortnite_coach.db.engine import Database


class Scripted(Provider):
    """A provider that answers from a script: each item is text or a ProviderError."""

    def __init__(self, pid, script=(), models=("m1",), caps=(TEXT, JSON, STREAM, IMAGES)):
        self.id = self.label = pid
        self.script = list(script)
        self.models = list(models)
        self.caps = set(caps)
        self.calls = []

    def capabilities(self, model):
        return self.caps

    def models_for(self, tier, needs, available=None):
        return list(self.models)

    def _next(self, key, model):
        self.calls.append((key, model))
        item = self.script.pop(0) if self.script else "TEST DATA ok"
        if isinstance(item, ProviderError):
            raise item
        return item

    def generate(self, req, api_key, model, timeout_s):
        return AIResponse(self._next(api_key, model), self.id, model)

    def stream(self, req, api_key, model, timeout_s):
        item = self._next(api_key, model)
        for part in item.split(" "):
            yield part + " "


class Env:
    def __init__(self, tmp_path, providers, keys=None, order=None):
        self.db = Database(tmp_path / "r.db").init()
        self.settings = AppSettings()
        self.settings.ai.order = order or list(providers)
        env = {}
        for pid, vals in (keys or {p: ["k-" + p] for p in providers}).items():
            env[{"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY", "openrouter": "OPENROUTER_API_KEY"}.get(
                pid, pid.upper() + "_API_KEY")] = ",".join(vals)
        from fortnite_coach.ai import provider_keys

        for pid in providers:
            provider_keys.ENV.setdefault(pid, (pid.upper() + "_API_KEY",))
        self.keys = ProviderKeys(lambda: self.settings, lambda s: None, env=env)
        self.sleeps = []
        self.now = [1_700_000_000.0]
        self.router = Router(self.db, lambda: self.settings, self.keys, providers,
                             sleep=self.sleeps.append, rand=lambda: 0.5, clock=lambda: self.now[0])


def req(**kw):
    return AIRequest(task="coach", system="sys", prompt="TEST DATA question", **kw)


@pytest.fixture(autouse=True)
def no_legacy_key(monkeypatch):
    monkeypatch.setattr("fortnite_coach.ai.key_store.KeyStore.has_key", lambda self: False)


def test_429_moves_to_next_provider_and_remembers(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.RATE_LIMIT, "TEST DATA 429", retry_after=30)])
    b = Scripted("beta")
    e = Env(tmp_path, {"alpha": a, "beta": b})
    r = e.router.run(req())
    assert r.provider == "beta" and r.text == "TEST DATA ok"
    assert e.sleeps == []                       # no pointless waiting: switch at once
    r2 = e.router.run(req())                    # the next request skips alpha while it cools down
    assert r2.provider == "beta" and len(a.calls) == 1
    e.now[0] += 31                              # cool-down over
    assert e.router.run(req()).provider == "alpha"


def test_503_is_retried_with_backoff_then_succeeds(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.UNAVAILABLE, "503"), ProviderError(Kind.UNAVAILABLE, "503")])
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")})
    r = e.router.run(req())
    assert r.provider == "alpha" and len(a.calls) == 3
    assert e.sleeps == [1.5, 3.0]               # 1s and 2s base, + jitter (rand=0.5)


def test_persistent_503_fails_over_after_retries(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.UNAVAILABLE, "503")] * 5)
    b = Scripted("beta")
    e = Env(tmp_path, {"alpha": a, "beta": b})
    assert e.router.run(req()).provider == "beta" and len(a.calls) == 3


def test_auth_error_uses_the_next_key_of_the_same_provider(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.AUTH, "invalid key")])
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")}, keys={"alpha": ["bad", "good"], "beta": ["kb"]})
    r = e.router.run(req())
    assert r.provider == "alpha" and [k for k, _ in a.calls] == ["bad", "good"]
    st = {s.id: s for s in e.router.status()}["alpha"]
    assert [k[1] for k in st.keys] == ["invalid", "ok"]


def test_rate_limit_never_rotates_keys_to_get_around_it(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.RATE_LIMIT, "429")])
    b = Scripted("beta")
    e = Env(tmp_path, {"alpha": a, "beta": b}, keys={"alpha": ["k1", "k2"], "beta": ["kb"]})
    assert e.router.run(req()).provider == "beta"
    assert [k for k, _ in a.calls] == ["k1"]    # k2 was NOT used to bypass the limit
    e.router.run(req())
    assert [k for k, _ in a.calls] == ["k1"]    # still cooling down for every alpha key


def test_daily_quota_blocks_until_reset(tmp_path):
    a = Scripted("gemini", [ProviderError(Kind.QUOTA, "per day")], models=("g1",))
    e = Env(tmp_path, {"gemini": a, "beta": Scripted("beta")})
    assert e.router.run(req()).provider == "beta"
    st = {s.id: s for s in e.router.status()}["gemini"]
    assert st.keys[0][1] == "partial"           # g1 used up; Gemini quotas are per model
    e.now[0] += 3600
    assert e.router.run(req()).provider == "beta"
    e2 = Router(e.db, lambda: e.settings, e.keys, {"gemini": a, "beta": Scripted("beta")},
                sleep=e.sleeps.append, clock=lambda: e.now[0])   # restart: state survives
    assert e2.run(req()).provider == "beta" and len(a.calls) == 1


def test_model_unavailable_tries_next_model_first(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.MODEL, "retired")], models=("old", "new"))
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")})
    r = e.router.run(req())
    assert r.provider == "alpha" and r.model == "new" and [m for _, m in a.calls] == ["old", "new"]


def test_bad_request_is_not_sent_to_other_providers(tmp_path):
    a = Scripted("alpha", [ProviderError(Kind.BAD_REQUEST, "bad")])
    b = Scripted("beta")
    e = Env(tmp_path, {"alpha": a, "beta": b})
    with pytest.raises(RouterError):
        e.router.run(req())
    assert b.calls == []


def test_loop_guard_caps_attempts(tmp_path):
    provs = {f"p{i}": Scripted(f"p{i}", [ProviderError(Kind.UNAVAILABLE, "503")] * 9, models=("a", "b"))
             for i in range(4)}
    e = Env(tmp_path, provs)
    with pytest.raises(RouterError) as ex:
        e.router.run(req())
    total = sum(len(p.calls) for p in provs.values())
    assert total == MAX_ATTEMPTS and len(ex.value.attempts) == MAX_ATTEMPTS
    seen = [(p.id, m) for p in provs.values() for _, m in p.calls]
    assert len(set(seen)) <= MAX_ATTEMPTS


def test_capabilities_route_video_only_to_video_providers(tmp_path):
    text_only = Scripted("textonly", caps=(TEXT,))
    vid = Scripted("vid", caps=(TEXT, VIDEO))
    e = Env(tmp_path, {"textonly": text_only, "vid": vid})
    r = e.router.run(req(media=[Media("video", b"\x00", "video/mp4")]))
    assert r.provider == "vid" and text_only.calls == []


def test_streaming_and_no_resend_after_partial_answer(tmp_path):
    a = Scripted("alpha", ["TEST DATA streamed answer"])
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")})
    got = []
    r = e.router.run(req(), on_chunk=got.append)
    assert "".join(got).strip() == "TEST DATA streamed answer" and r.provider == "alpha"

    class Cuts(Scripted):
        def stream(self, req, api_key, model, timeout_s):
            self.calls.append((api_key, model))
            yield "TEST DATA half "
            raise ProviderError(Kind.NETWORK, "cut")

    c, b = Cuts("cuts"), Scripted("beta")
    e2 = Env(tmp_path / "2", {"cuts": c, "beta": b})
    with pytest.raises(RouterError) as ex:
        e2.router.run(req(), on_chunk=lambda s: None)
    assert ex.value.i18n_key == "providers.err_stream_cut" and b.calls == []


def test_usage_is_recorded_per_provider_and_key(tmp_path):
    from sqlalchemy import select

    from fortnite_coach.db.models import ApiUsage

    a = Scripted("alpha", [ProviderError(Kind.RATE_LIMIT, "429")])
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")})
    e.router.run(req())
    with e.db.session() as s:
        rows = [(u.provider, u.key_id, u.success, u.error_code) for u in s.scalars(select(ApiUsage))]
    assert rows == [("alpha", "alpha/env-1", False, "rate_limit"), ("beta", "beta/env-1", True, None)]
    st = {s.id: s for s in e.router.status()}
    assert st["beta"].requests_today == 1 and st["alpha"].errors_today == 1


def test_backoff_jitter_bounds():
    for attempt in range(6):
        lo = min(20, 2 ** attempt)
        assert lo <= backoff_delay(attempt, rand=lambda: 0.0) <= 20
        assert backoff_delay(attempt, rand=lambda: 0.999) <= 20
    assert backoff_delay(0, retry_after=7) == 7


# ---------------------------------------------------------------------------- real HTTP code, scripted server
class FakeHttp:
    def __init__(self, answers):
        self.answers = list(answers)
        self.sent = []

    def __call__(self, method, url, headers, body, timeout, stream=False):
        self.sent.append((method, url, headers, json.loads(body) if body else None))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def ok_json(text, model="m"):
    return HttpResponse(200, {}, json.dumps({"model": model, "choices": [{"message": {"content": text}}],
                                             "usage": {"prompt_tokens": 11, "completion_tokens": 7}}).encode())


def test_http_error_classification():
    assert classify_http(401, b'{"error":{"message":"Invalid API Key","code":"invalid_api_key"}}', {}).kind == Kind.AUTH
    rl = classify_http(429, b'{"error":{"message":"Rate limit reached for requests per minute"}}', {"retry-after": "12"})
    assert rl.kind == Kind.RATE_LIMIT and rl.retry_after == 12
    assert classify_http(429, b'{"error":{"message":"Rate limit reached on tokens per day (TPD)"}}', {}).kind == Kind.QUOTA
    assert classify_http(429, b'{"error":{"message":"Rate limit exceeded: free-models-per-day"}}', {}).kind == Kind.QUOTA
    assert classify_http(503, b"overloaded", {}).kind == Kind.UNAVAILABLE
    assert classify_http(404, b'{"error":{"message":"The model x does not exist"}}', {}).kind == Kind.MODEL
    assert classify_http(400, b'{"error":{"message":"model has been decommissioned"}}', {}).kind == Kind.MODEL
    assert classify_http(402, b'{"error":{"message":"Insufficient credits"}}', {}).kind == Kind.QUOTA
    assert classify_http(400, b'{"error":{"message":"bad json"}}', {}).kind == Kind.BAD_REQUEST


def test_groq_request_shape_images_and_json():
    http = FakeHttp([ok_json('{"a": 1}')])
    g = GroqProvider(transport=http)
    from pydantic import BaseModel

    class S(BaseModel):
        a: int

    frames = [Media("image", b"\xff\xd8x", "image/jpeg", f"00:0{i}") for i in range(8)]
    r = g.generate(AIRequest("live", "sys", "TEST DATA", frames, S, "fast"), "gsk_test", g.VISION[0], 10)
    method, url, headers, body = http.sent[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions" and headers["Authorization"] == "Bearer gsk_test"
    assert body["response_format"] == {"type": "json_object"}
    imgs = [p for p in body["messages"][1]["content"] if p["type"] == "image_url"]
    assert len(imgs) == 5                        # Groq allows 5 images: evenly spaced frames kept
    assert r.text == '{"a": 1}' and r.prompt_tokens == 11
    assert g.models_for("complex", {TEXT, VIDEO}) == []   # no video on Groq


def test_network_and_timeout_errors_map():
    g = GroqProvider(transport=FakeHttp([TransportError("timeout", "t"), TransportError("network", "n")]))
    for kind in (Kind.TIMEOUT, Kind.NETWORK):
        with pytest.raises(ProviderError) as e:
            g.generate(req(), "k", "llama-3.3-70b-versatile", 5)
        assert e.value.kind == kind


def test_openrouter_free_only_catalog_and_video():
    catalog = {"data": [
        {"id": "paid/model", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
         "architecture": {"input_modalities": ["text", "video"], "output_modalities": ["text"]}},
        {"id": "google/gemma-4-31b-it:free", "pricing": {"prompt": "0", "completion": "0"}, "context_length": 262144,
         "supported_parameters": ["response_format"],
         "architecture": {"input_modalities": ["text", "image", "video"], "output_modalities": ["text"]}},
        {"id": "music:free", "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text"], "output_modalities": ["audio"]}},
    ]}
    http = FakeHttp([HttpResponse(200, {}, json.dumps(catalog).encode()), ok_json("TEST DATA")])
    o = OpenRouterProvider(transport=http)
    o.load_catalog()
    assert set(o.catalog) == {"google/gemma-4-31b-it:free"}       # paid and non-text models never used
    assert o.models_for("complex", {TEXT, VIDEO}) == ["google/gemma-4-31b-it:free"]
    o.generate(AIRequest("analysis", "s", "p", [Media("video", b"\x00\x01", "video/mp4")]), "sk-or-test",
               "google/gemma-4-31b-it:free", 30)
    body = http.sent[1][3]
    assert body["messages"][1]["content"][0]["type"] == "video_url"
    assert body["messages"][1]["content"][0]["video_url"]["url"].startswith("data:video/mp4;base64,")


def test_sse_streaming_parse():
    lines = [b": OPENROUTER PROCESSING\n", b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n', b"\n",
             b'data: {"choices":[{"delta":{"content":"lo"}}]}\n', b"data: [DONE]\n"]
    g = GroqProvider(transport=FakeHttp([HttpResponse(200, {}, b"", iter(lines))]))
    assert "".join(g.stream(req(), "k", "llama-3.3-70b-versatile", 5)) == "Hello"


def test_end_to_end_gemini_quota_falls_over_to_groq_http(tmp_path):
    """The real Groq HTTP code behind the router: Gemini says quota used up -> Groq answers."""
    gem = Scripted("gemini", [ProviderError(Kind.QUOTA, "per day")], models=("g1",))
    models = {"data": [{"id": "llama-3.3-70b-versatile"}, {"id": "llama-3.1-8b-instant"}]}
    http = FakeHttp([HttpResponse(200, {}, json.dumps(models).encode()),   # the key's model list
                     HttpResponse(429, {"retry-after": "5"}, b'{"error":{"message":"Rate limit reached for requests per minute"}}'),
                     ok_json("TEST DATA groq answer", "llama-3.3-70b-versatile")])
    groq = GroqProvider(transport=http)
    groq.TEXT_MODELS = {"standard": ("llama-3.3-70b-versatile", "llama-3.1-8b-instant")}
    e = Env(tmp_path, {"gemini": gem, "groq": groq})
    r = e.router.run(req())
    # Groq's first model hit a per-minute limit -> its next model answered (Groq limits are per model)
    assert r.provider == "groq" and r.text == "TEST DATA groq answer"
    assert [b["model"] for m, _, _, b in http.sent if m == "POST"] == ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]


def test_keys_live_only_in_credential_store(tmp_path, memory_keyring):
    s = AppSettings()
    saved = []
    keys = ProviderKeys(lambda: s, saved.append, env={})
    monkey_key = "gsk_" + "T" * 40
    ref = keys.add("groq", monkey_key)
    assert keys.secret(ref) == monkey_key
    dumped = s.model_dump_json()
    assert monkey_key not in dumped and ref.key_id in dumped    # only the label is in the settings
    keys.remove(ref)
    assert keys.refs("groq") == [] and keyring.get_password("FortniteAICoach", f"groq:{ref.key_id}") is None


def test_gemini_provider_keeps_its_client_alive_during_the_call():
    """Regression (found against the real API): the SDK closes a client when it is freed; the provider must
    hold it for the whole call or every request fails with 'client has been closed'."""
    import gc
    import weakref
    from types import SimpleNamespace

    from fortnite_coach.ai.providers.gemini import GeminiProvider

    class Client:
        def __init__(self):
            me = weakref.ref(self)

            def gen(model, contents, config):
                gc.collect()
                if me() is None:
                    raise RuntimeError("Cannot send a request, as the client has been closed.")
                return SimpleNamespace(text="TEST DATA ok", usage_metadata=None)

            self.models = SimpleNamespace(generate_content=gen, list=lambda: [])

    g = GeminiProvider(lambda: AppSettings(), client_factory=lambda k, t: Client())
    assert g.generate(req(), "k", "gemini-2.5-flash", 5).text == "TEST DATA ok"


def test_unsupported_option_or_size_tries_the_next_provider_instead_of_stopping():
    for body in (b'{"error":{"message":"response_format is not supported by this model"}}',
                 b'{"error":{"message":"This model\'s maximum context length is 32768 tokens"}}',
                 b'{"error":{"message":"Request too large"}}'):
        assert classify_http(400, body, {}).kind == Kind.UNSUPPORTED
    assert classify_http(413, b"payload too large", {}).kind == Kind.UNSUPPORTED
    assert classify_http(400, b'{"error":{"message":"messages: field required"}}', {}).kind == Kind.BAD_REQUEST


def test_openrouter_auto_router_is_not_asked_for_json_mode():
    from pydantic import BaseModel

    class S(BaseModel):
        a: int

    http = FakeHttp([ok_json('{"a": 1}')])
    o = OpenRouterProvider(transport=http)
    o.generate(AIRequest("coach", "s", "p", json_schema=S), "k", "openrouter/free", 10)
    body = http.sent[0][3]
    assert "response_format" not in body and "JSON" in body["messages"][0]["content"]  # asked in the prompt


def test_groq_uses_the_keys_real_model_list():
    models = {"data": [{"id": "llama-3.3-70b-versatile"}, {"id": "whisper-large-v3"},
                       {"id": "meta-llama/llama-5-scout-vision"}, {"id": "llama-3.1-8b-instant"}]}
    http = FakeHttp([HttpResponse(200, {}, json.dumps(models).encode())])
    g = GroqProvider(transport=http)
    g.ensure_catalog("gsk_test")
    assert "whisper-large-v3" not in g.available                      # speech models are not chat models
    assert g.models_for("fast", {TEXT, IMAGES}) == ["meta-llama/llama-5-scout-vision"]  # old vision ids retired
    assert g.models_for("standard", {TEXT})[0] == "llama-3.3-70b-versatile"
    assert http.sent[0][2]["Authorization"] == "Bearer gsk_test"


def test_empty_stream_fails_over(tmp_path):
    class Empty(Scripted):
        def stream(self, req, api_key, model, timeout_s):
            self.calls.append((api_key, model))
            return iter(())

    a, b = Empty("alpha"), Scripted("beta", ["TEST DATA answer"])
    e = Env(tmp_path, {"alpha": a, "beta": b})
    got = []
    r = e.router.run(req(), on_chunk=got.append)
    assert r.provider == "beta" and "".join(got).strip() == "TEST DATA answer"


def test_stream_timeout_becomes_provider_error():
    import socket

    def lines():
        yield b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n'
        raise socket.timeout("read timed out")

    g = GroqProvider(transport=FakeHttp([HttpResponse(200, {}, b"", lines())]))
    with pytest.raises(ProviderError) as e:
        list(g.stream(req(), "k", "llama-3.3-70b-versatile", 5))
    assert e.value.kind == Kind.TIMEOUT


def test_failed_attempts_do_not_eat_the_daily_limit(tmp_path):
    from fortnite_coach.ai import usage_tracker

    a = Scripted("alpha", [ProviderError(Kind.UNAVAILABLE, "503")] * 3)
    e = Env(tmp_path, {"alpha": a, "beta": Scripted("beta")})
    e.router.run(AIRequest(task="coach", system="s", prompt="p"))
    assert usage_tracker.requests_today(e.db) == 1     # 3 failed attempts + 1 answer = one request
