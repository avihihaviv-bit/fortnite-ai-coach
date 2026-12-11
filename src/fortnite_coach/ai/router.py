"""Multi-provider AI router: one request, tried on providers in the player's order, one at a time.

Rules (the "why" is in each comment):
- Strictly sequential: the same content is never sent to two providers at once.
- Transient errors (5xx, network, timeout) are retried on the same model with exponential backoff + jitter.
- 429 rate limit -> that provider/model cools down for Retry-After (or 60 s); daily quota -> blocked until the
  provider's daily reset. The router then moves to the NEXT PROVIDER. It does not switch to another key of
  the same provider to get around a limit; another key of the same provider is used only when a key is
  invalid / revoked (auth error).
- Model not available -> next model of the same provider, then next provider.
- Bad request / safety block -> stop: resending the same content elsewhere would not help.
- Loop guard: every (provider, key, model) is tried at most once per request, a hard cap on attempts and an
  overall deadline. States are kept across requests (and restarts) so a used-up provider is skipped at once.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from fortnite_coach.ai.provider_keys import KeyRef, ProviderKeys
from fortnite_coach.ai.providers.base import (
    JSON, RETRYABLE, AIRequest, AIResponse, Kind, Provider, ProviderError, scrub,
)

log = logging.getLogger(__name__)

STATE_KEY = "ai_router_state"
MAX_ATTEMPTS = 8
MAX_RETRIES = 2            # extra tries of the same model for transient errors
BASE_DELAY_S = 1.0
MAX_DELAY_S = 20.0
DEFAULT_COOLDOWN_S = 60.0
MODEL_BAD_S = 6 * 3600
QUOTA_RESET_UTC_HOUR = {"gemini": 8}   # Gemini free quota resets at midnight Pacific; others at 00:00 UTC
PER_MODEL_LIMITS = {"gemini", "groq"}  # their rate limits / daily quotas are counted per model


class RouterError(Exception):
    """Every candidate failed (or none was usable). `i18n_key` explains the main reason."""

    def __init__(self, i18n_key: str, attempts: list[dict], detail: str = ""):
        super().__init__(detail or i18n_key)
        self.i18n_key, self.attempts, self.detail = i18n_key, attempts, detail


@dataclass
class Candidate:
    provider: Provider
    ref: KeyRef
    model: str


@dataclass
class EntryState:
    status: str          # "cooldown" | "exhausted" | "invalid" | "model_unavailable"
    until: float
    detail: str = ""


@dataclass
class ProviderStatus:
    id: str
    label: str
    enabled: bool
    position: int
    keys: list[tuple[str, str, str]] = field(default_factory=list)  # (label, state, until text)
    requests_today: int = 0
    errors_today: int = 0
    avg_latency_ms: int | None = None
    available: bool = False
    note: str = ""


def backoff_delay(attempt: int, retry_after: float | None = None, rand: Callable[[], float] = random.random) -> float:
    """Exponential backoff with full jitter: 1, 2, 4 ... s (+ up to the same again), capped; Retry-After wins."""
    if retry_after is not None and 0 < retry_after <= MAX_DELAY_S:
        return retry_after
    base = min(MAX_DELAY_S, BASE_DELAY_S * (2 ** attempt))
    return min(MAX_DELAY_S, base + rand() * base)


class Router:
    def __init__(self, db, settings_provider, keys: ProviderKeys, providers: dict[str, Provider], *,
                 sleep=time.sleep, rand=random.random, clock=time.time):
        self.db, self._settings, self.keys, self.providers = db, settings_provider, keys, providers
        self._sleep, self._rand, self._clock = sleep, rand, clock
        self._state: dict[str, EntryState] = {}
        self._lock = threading.RLock()   # live tips, the coach and analyses use the router from worker threads
        self.active: tuple[str, str] | None = None   # (provider, model) of the last success
        self._load_state()

    # ---- persistent state ------------------------------------------------------------------------
    def _load_state(self) -> None:
        from fortnite_coach.db.models import Setting

        try:
            with self.db.session() as s:
                row = s.get(Setting, STATE_KEY)
                data = (row.value or {}) if row else {}
        except Exception:
            data = {}
        now = self._clock()
        for k, v in (data.get("entries") or {}).items():
            if v.get("until", 0) > now:
                self._state[k] = EntryState(v["status"], v["until"], v.get("detail", ""))
        act = data.get("active")
        self.active = tuple(act) if act else None

    def _save_state(self) -> None:
        from fortnite_coach.db.models import Setting

        now = self._clock()
        with self._lock:
            entries = dict(self._state)
        data = {"entries": {k: dict(vars(v)) for k, v in entries.items() if v.until > now},
                "active": list(self.active) if self.active else None}
        try:
            with self.db.session() as s:
                row = s.get(Setting, STATE_KEY)
                if row is None:
                    s.add(Setting(key=STATE_KEY, value=data))
                else:
                    row.value = data
        except Exception as e:  # state is an optimisation; never fail a request because of it
            log.warning("Could not save router state: %s", type(e).__name__)

    def _blocked(self, *parts: str) -> EntryState | None:
        with self._lock:
            st = self._state.get("|".join(parts))
        return st if st and st.until > self._clock() else None

    def _set(self, key: str, status: str, seconds: float, detail: str = "") -> None:
        with self._lock:
            self._state[key] = EntryState(status, self._clock() + seconds, scrub(detail)[:200])

    def cooling_down(self) -> bool:
        """Some provider / model is in a short rate-limit cooldown right now."""
        now = self._clock()
        with self._lock:
            return any(v.status == "cooldown" and v.until > now for v in self._state.values())

    def observe(self, provider: str, key_id: str, model: str, error: ProviderError) -> None:
        """A failure seen outside the router (e.g. the specialised video path): remember it the same way."""
        if error.kind in (Kind.BAD_REQUEST, Kind.BLOCKED, Kind.UNSUPPORTED):
            return
        prov = self.providers.get(provider)
        if prov is None:
            return
        from fortnite_coach.ai.provider_keys import KeyRef

        self._apply(Candidate(prov, KeyRef(provider, key_id, "legacy"), model), error)
        self._save_state()

    def is_blocked(self, provider: str, model: str, key_id: str = "main") -> str | None:
        """Why this provider/model cannot be used right now (status), or None."""
        for parts in ((provider, "*", "*"), (provider, "*", model), (provider, key_id, "*")):
            st = self._blocked(*parts)
            if st:
                return st.status
        return None

    def reset(self, provider: str | None = None) -> None:
        """Forget cooldowns / invalid marks (e.g. after the player fixed a key)."""
        with self._lock:
            self._state = {k: v for k, v in self._state.items() if provider and not k.startswith(provider + "|")}
        self._save_state()

    def _quota_seconds(self, provider: str) -> float:
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        reset = now.replace(hour=QUOTA_RESET_UTC_HOUR.get(provider, 0), minute=0, second=0, microsecond=0)
        if reset <= now:
            reset += timedelta(days=1)
        return (reset - now).total_seconds()

    # ---- candidates ------------------------------------------------------------------------------
    def order(self) -> list[str]:
        ai = self._settings().ai
        ids = [p for p in ai.order if p in self.providers]
        ids += [p for p in self.providers if p not in ids]  # providers added later go last
        return [p for p in ids if p not in ai.disabled]

    def _models(self, prov: Provider, req: AIRequest) -> list[str]:
        needs = req.needs() - {JSON}  # JSON is also asked for in the prompt, so it is not a hard need
        chosen = self._settings().ai.models.get(f"{prov.id}:{req.tier}")
        models = ([chosen] if chosen else []) + prov.models_for(req.tier, req.needs())
        return [m for m in dict.fromkeys(models) if needs <= prov.capabilities(m)]

    def candidates(self, req: AIRequest, only: set[str] | None = None, exclude: set[str] | None = None) -> list[Candidate]:
        out = []
        for pid in self.order():
            if (only and pid not in only) or (exclude and pid in exclude):
                continue
            prov = self.providers[pid]
            refs = [r for r in self.keys.refs(pid) if not self._blocked(pid, r.key_id, "*")
                    or self._blocked(pid, r.key_id, "*").status != "invalid"]
            if not refs:
                continue  # no usable key: nothing is sent to this provider
            if hasattr(prov, "ensure_catalog"):
                try:  # OpenRouter: public free-model list; Groq: the key's own model list
                    prov.ensure_catalog(self.keys.secret(refs[0]))
                except Exception as e:
                    log.warning("Model list for %s not read: %s", pid, type(e).__name__)
            for ref in refs:
                if self._blocked(pid, "*", "*"):
                    break  # the whole provider is cooling down / out of quota
                for m in self._models(prov, req):
                    if self._blocked(pid, ref.key_id, "*") or self._blocked(pid, "*", m):
                        continue
                    out.append(Candidate(prov, ref, m))
        return out

    # ---- running ---------------------------------------------------------------------------------
    def run(self, req: AIRequest, *, timeout_s: float = 90, deadline_s: float = 300,
            on_chunk: Callable[[str], None] | None = None, only: set[str] | None = None,
            exclude: set[str] | None = None) -> AIResponse:
        start = self._clock()
        cands = self.candidates(req, only, exclude)
        attempts: list[dict] = []
        if not cands:
            raise RouterError("providers.err_none_available", attempts)
        tried: set[tuple[str, str, str]] = set()
        limited_providers: set[str] = set()   # hit a rate limit / quota in this request: no other keys
        auth_failed: set[tuple[str, str]] = set()
        total = 0
        for c in cands:
            pid, kid = c.provider.id, c.ref.key_id
            if (pid, kid, c.model) in tried or pid in limited_providers or (pid, kid) in auth_failed:
                continue
            if self._blocked(pid, kid, "*") or self._blocked(pid, "*", "*") or self._blocked(pid, "*", c.model):
                continue  # became blocked earlier in this request
            tried.add((pid, kid, c.model))
            secret = self.keys.secret(c.ref)
            if not secret:
                continue
            for retry in range(MAX_RETRIES + 1):
                if total >= MAX_ATTEMPTS or self._clock() - start > deadline_s:
                    return self._give_up(attempts, "providers.err_gave_up")
                total += 1
                t0 = time.monotonic()
                streamed = False
                try:
                    if on_chunk is not None:
                        chunks = []
                        for piece in c.provider.stream(req, secret, c.model, timeout_s):
                            chunks.append(piece)
                            streamed = True
                            on_chunk(piece)
                        if not "".join(chunks).strip():  # same rule as generate(): an empty answer is a failure
                            raise ProviderError(Kind.UNAVAILABLE, "empty answer")
                        resp = AIResponse("".join(chunks), pid, c.model)
                    else:
                        resp = c.provider.generate(req, secret, c.model, timeout_s)
                except ProviderError as e:
                    ms = int((time.monotonic() - t0) * 1000)
                    attempts.append({"provider": pid, "key": c.ref.label, "model": c.model, "error": e.kind,
                                     "detail": scrub(e.detail)[:200], "ms": ms})
                    self._record(req, c, False, ms, e.kind)
                    log.warning("AI %s: %s key=%s model=%s -> %s (%d ms) %s", req.task, pid, c.ref.label, c.model,
                                e.kind, ms, scrub(e.detail)[:160])
                    if streamed:  # part of the answer was already shown: never resend it elsewhere
                        raise RouterError("providers.err_stream_cut", attempts, e.detail) from e
                    if e.kind in RETRYABLE and retry < MAX_RETRIES:
                        self._sleep(backoff_delay(retry, e.retry_after, self._rand))
                        continue
                    if e.kind in (Kind.BAD_REQUEST, Kind.BLOCKED):
                        self._save_state()
                        raise RouterError("providers.err_bad_request" if e.kind == Kind.BAD_REQUEST
                                          else "gemini.err_blocked", attempts, e.detail) from e
                    self._apply(c, e)
                    if e.kind in (Kind.RATE_LIMIT, Kind.QUOTA) and pid not in PER_MODEL_LIMITS:
                        limited_providers.add(pid)
                    if e.kind == Kind.AUTH:
                        auth_failed.add((pid, kid))
                    break  # next candidate
                ms = int((time.monotonic() - t0) * 1000)
                resp.provider, resp.key_id, resp.latency_ms = pid, c.ref.label, resp.latency_ms or ms
                resp.model = resp.model or c.model
                self.active = (pid, c.model)
                self._record(req, c, True, resp.latency_ms, None, resp)
                self._save_state()
                log.info("AI %s: %s key=%s model=%s -> ok (%d ms, %d attempt(s))", req.task, pid, c.ref.label,
                         c.model, resp.latency_ms, total)
                return resp
        return self._give_up(attempts, "providers.err_all_failed")

    def _give_up(self, attempts: list[dict], key: str) -> AIResponse:
        self._save_state()
        kinds = {a["error"] for a in attempts}
        if attempts and kinds <= {Kind.AUTH}:
            key = "providers.err_all_auth"
        elif attempts and kinds <= {Kind.QUOTA, Kind.RATE_LIMIT, Kind.MODEL}:
            key = "providers.err_all_limited"
        elif attempts and kinds <= {Kind.NETWORK, Kind.TIMEOUT}:
            key = "gemini.err_network"
        raise RouterError(key, attempts, attempts[-1]["detail"] if attempts else "")

    def _apply(self, c: Candidate, e: ProviderError) -> None:
        pid, kid, m = c.provider.id, c.ref.key_id, c.model
        # Limits apply to the whole provider (key "*"): another key of the same provider must not be used
        # to get around a rate limit or quota. Only an invalid key is marked on its own.
        scope_model = m if pid in PER_MODEL_LIMITS else "*"
        if e.kind == Kind.AUTH:
            self._set(f"{pid}|{kid}|*", "invalid", 30 * 86400, e.detail)  # until the key is fixed / reset
        elif e.kind == Kind.QUOTA:
            self._set(f"{pid}|*|{scope_model}", "exhausted", self._quota_seconds(pid), e.detail)
        elif e.kind == Kind.RATE_LIMIT:
            secs = e.retry_after if e.retry_after and e.retry_after > 0 else DEFAULT_COOLDOWN_S
            self._set(f"{pid}|*|{scope_model}", "cooldown", min(secs, 3600), e.detail)
        elif e.kind == Kind.MODEL:
            self._set(f"{pid}|*|{m}", "model_unavailable", MODEL_BAD_S, e.detail)
        elif e.kind in RETRYABLE:
            self._set(f"{pid}|*|{scope_model}", "cooldown", 30, e.detail)

    def _record(self, req: AIRequest, c: Candidate, ok: bool, ms: int, err: str | None, resp=None) -> None:
        from fortnite_coach.ai import usage_tracker

        try:
            usage_tracker.record(self.db, model=c.model, kind=req.task, success=ok, error_code=err,
                                 prompt_tokens=getattr(resp, "prompt_tokens", None),
                                 output_tokens=getattr(resp, "output_tokens", None),
                                 provider=c.provider.id, key_id=c.ref.label, latency_ms=ms)
        except Exception as e:
            log.warning("Could not record usage: %s", type(e).__name__)

    # ---- status for the management screen --------------------------------------------------------
    def status(self) -> list[ProviderStatus]:
        from sqlalchemy import func, select

        from fortnite_coach.ai.usage_tracker import _today_start
        from fortnite_coach.db.models import ApiUsage

        ai = self._settings().ai
        ids = [p for p in ai.order if p in self.providers] + [p for p in self.providers if p not in ai.order]
        out = []
        with self.db.session() as s:
            rows = s.execute(select(ApiUsage.provider, ApiUsage.success, func.count(), func.avg(ApiUsage.latency_ms))
                             .where(ApiUsage.timestamp >= _today_start(), ApiUsage.cache_hit.is_(False),
                                    ApiUsage.kind != "connection_test")
                             .group_by(ApiUsage.provider, ApiUsage.success)).all()
        for i, pid in enumerate(ids):
            prov = self.providers[pid]
            st = ProviderStatus(pid, prov.label, pid not in ai.disabled, i)
            for p, ok, n, avg in rows:
                if p != pid:
                    continue
                st.requests_today += n
                if not ok:
                    st.errors_today += n
                elif avg is not None:
                    st.avg_latency_ms = int(avg)
            with self._lock:
                entries = list(self._state.items())
            for ref in self.keys.refs(pid):
                blocked = [(k, v) for k, v in entries
                           if (k.startswith(f"{pid}|{ref.key_id}|") or k.startswith(f"{pid}|*|"))
                           and v.until > self._clock() and not (v.status == "model_unavailable")]
                if any(v.status == "invalid" for _, v in blocked):
                    state = "invalid"
                elif any(k.endswith("|*") for k, _ in blocked):
                    state = blocked[0][1].status
                elif blocked:
                    state = "partial"   # some models cooling down / used up, others still usable
                else:
                    state = "ok"
                until = max((v.until for _, v in blocked), default=0)
                until_txt = datetime.fromtimestamp(until).strftime("%H:%M") if until and state != "invalid" else ""
                st.keys.append((ref.label, state, until_txt))
            st.available = st.enabled and any(k[1] in ("ok", "partial") for k in st.keys)
            out.append(st)
        return out
