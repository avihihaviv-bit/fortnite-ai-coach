"""API keys for every provider: several per provider, stored ONLY in the OS credential store
(Windows Credential Manager) or read from environment variables. Never in settings, the database or logs.

- Gemini key #1 is the key saved by the Gemini card (kept where it always was).
- Extra keys: keyring entry "<provider>:<key id>"; the settings keep only the non-secret key id.
- Environment: GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY (comma-separated for several).
"""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass

import keyring

from fortnite_coach.ai.key_store import SERVICE, USERNAME, KeyStore, KeyStoreError, validate_key_format

log = logging.getLogger(__name__)
ENV = {"gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "groq": ("GROQ_API_KEY",), "openrouter": ("OPENROUTER_API_KEY",)}


@dataclass(frozen=True)
class KeyRef:
    provider: str
    key_id: str          # non-secret label, e.g. "groq-3f2a" or "env-1"
    source: str          # "keyring" | "env" | "legacy"

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.key_id}"


class ProviderKeys:
    def __init__(self, settings_provider, save_settings, legacy: KeyStore | None = None, env=None):
        self._settings = settings_provider
        self._save = save_settings
        self.legacy = legacy or KeyStore()
        self._env = os.environ if env is None else env

    def refs(self, provider: str) -> list[KeyRef]:
        out = []
        if provider == "gemini" and self.legacy.has_key():
            out.append(KeyRef("gemini", "main", "legacy"))
        for kid in self._settings().ai.key_ids.get(provider, []):
            out.append(KeyRef(provider, kid, "keyring"))
        n = 0
        for var in ENV.get(provider, ()):
            for _ in [k for k in (self._env.get(var) or "").split(",") if k.strip()]:
                n += 1
                out.append(KeyRef(provider, f"env-{n}", "env"))
        return out

    def secret(self, ref: KeyRef) -> str | None:
        if ref.source == "legacy":
            return self.legacy.load()
        if ref.source == "env":
            vals = [k.strip() for var in ENV.get(ref.provider, ()) for k in (self._env.get(var) or "").split(",")
                    if k.strip()]
            i = int(ref.key_id.split("-")[1]) - 1
            return vals[i] if 0 <= i < len(vals) else None
        try:
            return keyring.get_password(SERVICE, f"{ref.provider}:{ref.key_id}")
        except Exception as e:  # never let the credential store crash the app
            log.warning("Could not read %s: %s", ref.label, type(e).__name__)
            return None

    def add(self, provider: str, key: str) -> KeyRef:
        clean = validate_key_format(key)
        if provider == "gemini" and not self.legacy.has_key():
            self.legacy.save(clean)  # the first Gemini key stays in its usual place
            return KeyRef("gemini", "main", "legacy")
        if not self.legacy.backend_available():
            raise KeyStoreError("apikey.err_no_backend")
        kid = f"{provider}-{secrets.token_hex(2)}"
        try:
            keyring.set_password(SERVICE, f"{provider}:{kid}", clean)
        except Exception as e:
            raise KeyStoreError("apikey.err_save") from e
        s = self._settings()
        ids = dict(s.ai.key_ids)
        ids[provider] = [*ids.get(provider, []), kid]
        ai = s.ai.model_copy()
        ai.key_ids = ids
        s.ai = ai
        self._save(s)
        return KeyRef(provider, kid, "keyring")

    def remove(self, ref: KeyRef) -> None:
        if ref.source == "env":
            raise KeyStoreError("providers.err_env_key")  # set in Windows, not in the app
        if ref.source == "legacy":
            self.legacy.delete()
            return
        try:
            keyring.delete_password(SERVICE, f"{ref.provider}:{ref.key_id}")
        except Exception:
            pass
        s = self._settings()
        ids = dict(s.ai.key_ids)
        ids[ref.provider] = [k for k in ids.get(ref.provider, []) if k != ref.key_id]
        ai = s.ai.model_copy()
        ai.key_ids = ids
        s.ai = ai
        self._save(s)


__all__ = ["KeyRef", "ProviderKeys", "USERNAME"]
