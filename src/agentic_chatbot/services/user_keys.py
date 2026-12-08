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
    "groq": {"label": "Groq", "default_model": "llama-3.3-70b-versatile",
             "keys_url": "https://console.groq.com/keys"},
    "gemini": {"label": "Google Gemini", "default_model": "gemini-2.5-flash",
               "keys_url": "https://aistudio.google.com/apikey"},
}
MIN_KEY, MAX_KEY = 16, 300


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
    from cryptography.fernet import InvalidToken

    secret = _secret()
    if secret is None:
        return None
    try:
        return _fernet(secret).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None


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
        plain = decrypt(row["ciphertext"])
        if plain is None:
            logger.warning("A saved %s key can't be decrypted (USER_KEYS_SECRET changed?); skipping it",
                           row["provider"], extra={"user_id": user_id})
            continue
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


async def save_key(user_id: str, provider: str, api_key: str, model: str = "") -> dict[str, Any]:
    if provider not in PROVIDERS:
        raise UserKeyError(f"Unknown provider. Use one of: {', '.join(PROVIDERS)}.")
    ok, why = available()
    if not ok:
        raise UserKeyError(why)
    key = clean_key(api_key)
    model = (model or "").strip()[:200] or PROVIDERS[provider]["default_model"]
    await get_store().set_user_key(user_id, provider, encrypt(key), key[-4:], model)
    logger.info("Saved an own API key", extra={"user_id": user_id, "provider": provider})
    return {"provider": provider, "label": PROVIDERS[provider]["label"], "last4": key[-4:], "model": model,
            "readable": True}


async def remove_key(user_id: str, provider: str) -> bool:
    return await get_store().delete_user_key(user_id, provider)
