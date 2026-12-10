"""
Users' own model API keys ("bring your own key").

A user can save a key for OpenRouter, Groq or Gemini. Their turns then run on
their own keys, in that order, and never touch the server's shared keys or the
shared daily budget (components/resilient_llm.py). Their token quota doesn't
apply either, since they pay for those tokens; the message quota still does.

Security:

* Keys are encrypted at rest with Fernet (AES-128-CBC + HMAC-SHA256) under a
  key derived from ``USER_KEYS_SECRET``. The database only ever holds
  ciphertext and the last four characters, for display.
* A key is never sent back to the browser, logged, or put in an error.
* Changing ``USER_KEYS_SECRET`` makes saved keys unreadable: they are skipped
  (with a warning) and the user is asked to add them again.
* Without ``USER_KEYS_SECRET`` a secret is generated into the workspace in
  development. In production the feature is off until it is set, because
  Render's disk is wiped on restart and the keys would be lost.

Decrypted keys live only for one request, in a context variable that the model
factory (components/llm_loader.py) reads, like the current user (core/tenancy.py).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.services.store import get_store

logger = logging.getLogger(__name__)

# The order their turns try them in. Every one has an OpenAI-compatible API (components/llm_loader.py).
PROVIDERS: dict[str, dict[str, str]] = {
    "openrouter": {"label": "OpenRouter", "default_model": "openai/gpt-oss-20b:free",
                   "keys_url": "https://openrouter.ai/settings/keys"},
    "groq": {"label": "Groq", "default_model": "openai/gpt-oss-120b",
             "keys_url": "https://console.groq.com/keys"},
    "gemini": {"label": "Google Gemini", "default_model": "gemini-2.5-flash",
               "keys_url": "https://aistudio.google.com/apikey"},
}
MIN_KEY, MAX_KEY = 16, 300

# Checking a key before saving it: the provider's model list (OpenAI-compatible /models). Providers retire
# models (Groq dropped the Llama 3.3 models), so the model is checked against what this key can use today.
MODELS_URL = {
    "openrouter": "https://openrouter.ai/api/v1/models",
    "groq": "https://api.groq.com/openai/v1/models",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/models",
}
KEY_CHECK_URL = {"openrouter": "https://openrouter.ai/api/v1/key"}  # OpenRouter lists models without a key
# Picked in this order when no model is given (the first one the key can use).
PREFERRED = {
    "openrouter": ["openai/gpt-oss-20b:free", "openai/gpt-oss-120b:free", "qwen/qwen3-coder:free"],
    "groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
    "gemini": ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"],
}
NOT_CHAT = ("whisper", "tts", "guard", "orpheus", "embedding", "embed", "imagen", "veo", "aqa", "allam")


class UserKeyError(ValueError):
    """A key that can't be saved (bad provider, malformed key, feature off). The message is user-safe."""


@dataclass(frozen=True)
class UserKey:
    provider: str
    api_key: str
    model: str

    def __repr__(self) -> str:  # never print the key
        return f"UserKey({self.provider}, …{self.api_key[-4:]}, {self.model})"


# ── encryption ───────────────────────────────────────────────────────────────

def _secret() -> str | None:
    settings = get_settings()
    if settings.user_keys_secret.strip():
        return settings.user_keys_secret.strip()
    if settings.is_production:
        return None
    path = settings.workspace_dir / ".user_keys_secret"
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(secrets.token_urlsafe(48), encoding="utf-8")
            logger.info("Generated a development secret for saved API keys at %s", path)
        return path.read_text(encoding="utf-8").strip() or None
    except OSError as exc:
        logger.warning("Couldn't read or create %s: %s", path, exc)
        return None


@lru_cache(maxsize=4)
def _fernet(secret: str) -> Any:
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def _previous_secrets() -> list[str]:
    """Old secrets that may still decrypt (USER_KEYS_SECRET_PREVIOUS, comma-separated), during a rotation."""
    return [s.strip() for s in get_settings().user_keys_secret_previous.split(",") if s.strip()]


@lru_cache(maxsize=4)
def _multi(current: str, previous: tuple[str, ...]) -> Any:
    """Encrypts with the current secret; decrypts with it or any previous one (key rotation)."""
    from cryptography.fernet import MultiFernet

    return MultiFernet([_fernet(current), *(_fernet(s) for s in previous if s != current)])


def available() -> tuple[bool, str]:
    """(can keys be saved here, why not)."""
    if _secret() is None:
        return False, "Saving your own API keys needs USER_KEYS_SECRET on this server."
    return True, ""


def encrypt(text: str) -> str:
    secret = _secret()
    if secret is None:
        raise UserKeyError(available()[1])
    return _fernet(secret).encrypt(text.encode()).decode()


def decrypt(token: str) -> str | None:
    return decrypt_with_status(token)[0]


def decrypt_with_status(token: str) -> tuple[str | None, bool]:
    """(plain text or None, True when it was encrypted with a previous secret and should be re-encrypted)."""
    from cryptography.fernet import InvalidToken

    secret = _secret()
    if secret is None:
        return None, False
    try:
        return _fernet(secret).decrypt(token.encode()).decode(), False
    except (InvalidToken, ValueError):
        pass
    previous = tuple(_previous_secrets())
    if not previous:
        return None, False
    try:
        return _multi(secret, previous).decrypt(token.encode()).decode(), True
    except (InvalidToken, ValueError):
        return None, False


def rotate(token: str) -> str | None:
    """The same secret re-encrypted under the current USER_KEYS_SECRET, or None if no secret can read it."""
    plain, _ = decrypt_with_status(token)
    return None if plain is None else encrypt(plain)


# ── per-request context ──────────────────────────────────────────────────────

_current: ContextVar[tuple[UserKey, ...]] = ContextVar("user_llm_keys", default=())


def current_user_keys() -> tuple[UserKey, ...]:
    return _current.get()


def set_user_keys(keys: tuple[UserKey, ...]) -> None:
    """For the rest of the current task and the tasks it starts (the pipeline, the title)."""
    _current.set(tuple(keys))


@contextmanager
def use_user_keys(keys: tuple[UserKey, ...]) -> Iterator[None]:
    token = _current.set(tuple(keys))
    try:
        yield
    finally:
        _current.reset(token)


# ── storage ──────────────────────────────────────────────────────────────────

def _order(provider: str) -> int:
    return list(PROVIDERS).index(provider) if provider in PROVIDERS else len(PROVIDERS)


async def load_keys(user_id: str) -> tuple[UserKey, ...]:
    """The user's usable keys, decrypted, in fallback order. Empty when none (or the feature is off)."""
    rows = await get_store().list_user_keys(user_id)  # most users have none: no secret needed then
    if not rows or not available()[0]:
        return ()
    keys = []
    for row in rows:
        if row["provider"] not in PROVIDERS:
            continue
        plain, stale = decrypt_with_status(row["ciphertext"])
        if plain is None:
            logger.warning("A saved %s key can't be decrypted (USER_KEYS_SECRET changed?); skipping it",
                           row["provider"], extra={"user_id": user_id})
            continue
        if stale:
            # Encrypted with a previous secret: re-encrypt it with the current one now (lazy rotation), so
            # USER_KEYS_SECRET_PREVIOUS can be removed once every key has been used or rotate_keys.py has run.
            try:
                await get_store().set_user_key(user_id, row["provider"], encrypt(plain), plain[-4:], row.get("model") or "")
                logger.info("Re-encrypted a saved key with the current secret",
                            extra={"user_id": user_id, "provider": row["provider"]})
            except Exception as exc:  # noqa: BLE001 - the key still works this turn
                logger.warning("Couldn't re-encrypt a saved key: %s", exc)
        keys.append(UserKey(row["provider"], plain, row.get("model") or PROVIDERS[row["provider"]]["default_model"]))
    return tuple(sorted(keys, key=lambda k: _order(k.provider)))


async def list_public(user_id: str) -> list[dict[str, Any]]:
    """What the Settings window shows: provider, last four characters, model. Never the key."""
    rows = await get_store().list_user_keys(user_id)
    out = []
    for row in sorted(rows, key=lambda r: _order(r["provider"])):
        if row["provider"] not in PROVIDERS:
            continue
        created = row.get("created_at")
        out.append({"provider": row["provider"], "label": PROVIDERS[row["provider"]]["label"],
                    "last4": row.get("last4") or "", "model": row.get("model") or "",
                    "readable": decrypt(row["ciphertext"]) is not None,
                    "created_at": created.isoformat() if hasattr(created, "isoformat") else str(created or "")})
    return out


def clean_key(api_key: str) -> str:
    key = (api_key or "").strip()
    if not (MIN_KEY <= len(key) <= MAX_KEY) or any(c.isspace() for c in key):
        raise UserKeyError("That doesn't look like an API key. Paste the whole key, without spaces.")
    return key


async def available_models(provider: str, api_key: str) -> list[str]:
    """Chat models this key can use, from the provider. Raises UserKeyError when the key is rejected or the
    provider can't be reached (the message is user-safe and never contains the key)."""
    import httpx

    label = PROVIDERS[provider]["label"]
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if provider in KEY_CHECK_URL:
                check = await client.get(KEY_CHECK_URL[provider], headers=headers)
                if check.status_code in (401, 403):
                    raise UserKeyError(f"{label} rejected this key. Check that you copied all of it.")
            res = await client.get(MODELS_URL[provider], headers=headers)
    except httpx.HTTPError as exc:
        raise UserKeyError(f"Couldn't reach {label} to check the key ({type(exc).__name__}). Try again.") from exc
    if res.status_code in (400, 401, 403):
        raise UserKeyError(f"{label} rejected this key. Check that you copied all of it.")
    if res.status_code >= 300:
        raise UserKeyError(f"{label} couldn't check the key right now ({res.status_code}). Try again in a minute.")
    ids = [str(m.get("id", "")).removeprefix("models/") for m in res.json().get("data", [])]
    return [i for i in ids if i and not any(word in i.lower() for word in NOT_CHAT)]


def choose_model(provider: str, wanted: str, models: list[str]) -> str:
    """The model to save: the one asked for if this key has it, else the first preferred one it has."""
    label = PROVIDERS[provider]["label"]
    if wanted:
        if wanted in models:
            return wanted
        hints = [m for m in PREFERRED[provider] if m in models] or models[:5]
        raise UserKeyError(f'{label} has no model "{wanted}" for this key. Try: {", ".join(hints[:5])}.')
    for m in PREFERRED[provider]:
        if m in models:
            return m
    free = [m for m in models if m.endswith(":free")]
    if free or models:
        return (free or models)[0]
    raise UserKeyError(f"{label} lists no chat models for this key.")


async def _saved_key(user_id: str, provider: str) -> str | None:
    for row in await get_store().list_user_keys(user_id):
        if row["provider"] == provider:
            return decrypt(row["ciphertext"])
    return None


async def save_key(user_id: str, provider: str, api_key: str, model: str = "") -> dict[str, Any]:
    """Check the key with the provider, pick a model it can use, then save it encrypted.
    An empty ``api_key`` keeps the saved key and only changes the model."""
    if provider not in PROVIDERS:
        raise UserKeyError(f"Unknown provider. Use one of: {', '.join(PROVIDERS)}.")
    ok, why = available()
    if not ok:
        raise UserKeyError(why)
    if not (api_key or "").strip():
        saved = await _saved_key(user_id, provider)
        if not saved:
            raise UserKeyError("Paste the API key.")
        api_key = saved
    key = clean_key(api_key)
    model = choose_model(provider, (model or "").strip()[:200], await available_models(provider, key))
    await get_store().set_user_key(user_id, provider, encrypt(key), key[-4:], model)
    logger.info("Saved an own API key", extra={"user_id": user_id, "provider": provider})
    return {"provider": provider, "label": PROVIDERS[provider]["label"], "last4": key[-4:], "model": model,
            "readable": True}


async def remove_key(user_id: str, provider: str) -> bool:
    return await get_store().delete_user_key(user_id, provider)
