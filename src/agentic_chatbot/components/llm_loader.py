"""
LLM factory.

``get_llm("main")`` returns the answering model; ``get_llm("router")`` returns the
(optionally cheaper) model used for routing, titles and summaries. Instances are
created lazily and cached, so importing a node no longer opens network clients
or fails at import time when an API key is missing.

Which model is used, highest priority first:
1. the user's own API keys, when they saved any (services/user_keys.py);
2. the choice saved from the UI's model picker (services/model_selection.py), until LLM_PROVIDER is changed;
3. LLM_PROVIDER / ROUTER_PROVIDER and the model names in .env / config.yaml.

With ``LLM_FALLBACK`` (e.g. ``groq,gemini``) or a daily budget for the chosen
provider (``LLM_DAILY_LIMITS``), the model is wrapped in a FallbackChatModel
(components/resilient_llm.py) that moves to the next provider when one is rate
limited, down or out of today's budget. Without either, the plain model is
returned, exactly as before.
"""

from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel

from agentic_chatbot.core.settings import config_section, get_settings, reload_if_changed
from agentic_chatbot.exception.exception import LLMConfigError
from agentic_chatbot.services.model_selection import load_selection

logger = logging.getLogger(__name__)

Role = Literal["main", "router"]

_ALIASES = {"local2": "ollama", "anthropic": "claude", "google": "gemini"}
KEY_ENV = {
    "claude": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
}
_KEY_ENV = KEY_ENV  # old name, kept for imports elsewhere
# Providers spoken to through their OpenAI-compatible API, with the address used when config.yaml has none.
OPENAI_COMPATIBLE = {
    "openai": None,
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "local": "http://localhost:8000/v1",
}
# Providers that send token usage at the end of a stream when asked (stream_options.include_usage). Groq's
# usage includes prompt_tokens_details.cached_tokens: the part of the prompt its prompt cache served.
STREAM_USAGE = frozenset({"openai", "openrouter", "groq"})


def _normalise(provider: str) -> str:
    provider = str(provider).strip().lower()
    return _ALIASES.get(provider, provider)


def _ui_choice(role: Role) -> dict[str, str] | None:
    """The model picked in the UI for this role (the router falls back to the main pick)."""
    selection = load_selection()
    if not selection:
        return None
    if role == "router":
        return selection.get("router") or selection["main"]
    return selection["main"]


def _user_keys() -> tuple:
    from agentic_chatbot.services.user_keys import current_user_keys

    return current_user_keys()


def selection_source() -> str:
    if _user_keys():
        return "own_key"
    return "ui" if load_selection() else "env"


def _provider_name(role: Role) -> str:
    choice = _ui_choice(role)
    if choice:
        return _normalise(choice["provider"])
    cfg = config_section("llm")
    provider = get_settings().llm_provider or cfg.get("active_provider") or "claude"
    if role == "router" and cfg.get("router_provider"):
        provider = cfg["router_provider"]
    return _normalise(provider)


def provider_config(provider: str) -> dict[str, Any]:
    cfg = config_section("llm")
    block = cfg.get(provider)
    if block is None:
        # accept the legacy key name for ollama
        legacy = {v: k for k, v in _ALIASES.items()}.get(provider)
        block = cfg.get(legacy) if legacy else None
    return dict(block or {})


_provider_config = provider_config  # old name


def request_limit(provider: str) -> int:
    """``max_request_tokens`` for a provider on the server's key (0 = no limit), e.g. Groq's free tier."""
    try:
        return max(0, int((provider_config(provider) or {}).get("max_request_tokens") or 0))
    except (TypeError, ValueError):
        return 0


def default_model(provider: str, role: Role = "main") -> str:
    """Model name from config.yaml / .env for this provider."""
    block = provider_config(provider)
    if role == "router" and block.get("router_model_name"):
        return str(block["router_model_name"])
    return str(block.get("model_name") or "")


def _model_name(provider: str, role: Role) -> str:
    choice = _ui_choice(role)
    if choice and _normalise(choice["provider"]) == provider and choice["model"]:
        return choice["model"]
    return default_model(provider, role)


def fallback_providers(primary: str) -> list[str]:
    """LLM_FALLBACK, without the primary provider and without repeats."""
    out: list[str] = []
    for name in get_settings().llm_fallback.split(","):
        name = _normalise(name)
        if name and name != primary and name not in out:
            out.append(name)
    return out


def active_model(role: Role = "main") -> tuple[str, str]:
    """(provider, model name) in use for this role, without creating the client."""
    sync_config()
    keys = _user_keys()
    if keys:
        return keys[0].provider, keys[0].model
    provider = _provider_name(role)
    return provider, _model_name(provider, role) or provider


def sync_config() -> None:
    """Pick up edits to .env / config.yaml without restarting the server."""
    if reload_if_changed():
        reset_llm_cache()


def describe_llm() -> dict[str, Any]:
    """Non-secret description of the configured models, for /api/meta."""
    sync_config()
    info: dict[str, Any] = {"source": selection_source()}
    keys = _user_keys()
    for role in ("main", "router"):
        if keys:
            info[role] = {"provider": keys[0].provider, "model": keys[0].model}
            continue
        provider = _provider_name(role)  # type: ignore[arg-type]
        info[role] = {"provider": provider, "model": _model_name(provider, role) or provider}  # type: ignore[arg-type]
    info["fallback"] = [k.provider for k in keys[1:]] if keys else fallback_providers(info["main"]["provider"])
    try:
        get_llm("main")
        info["configured"] = True
        info["error"] = None
    except LLMConfigError as exc:
        info["configured"] = False
        info["error"] = exc.public_message
    return info


def build_llm(provider: str, model: str, role: Role, *, api_key: str | None = None,
              retries: int | None = None) -> BaseChatModel:
    """Create a chat model. Raises LLMConfigError with a user-safe message when it can't.

    ``api_key`` overrides the configured key (a user's own key). ``retries`` overrides ``llm.max_retries``:
    inside a fallback chain it is 0, so a busy provider hands over at once instead of retrying.
    """
    provider = _normalise(provider)
    block = provider_config(provider)
    common = config_section("llm")
    timeout = float(common.get("request_timeout_seconds", 120))
    retries = int(common.get("max_retries", 2)) if retries is None else retries
    temperature = float(block.get("temperature", 0.3)) if role == "main" else 0.0
    key = api_key or block.get("api_key")

    if provider == "demo":
        from agentic_chatbot.components.demo_llm import DemoChatModel

        return DemoChatModel()

    if provider in KEY_ENV and not key:
        source = "The model picker" if selection_source() == "ui" else f"LLM_PROVIDER is '{provider}', which"
        raise LLMConfigError(
            f"{KEY_ENV[provider]} is not set",
            public_message=(
                f"{source} needs {KEY_ENV[provider]} for '{provider}'. Add the key to .env "
                "(saved changes apply without a restart), or choose another model."
            ),
        )
    if not model:
        raise LLMConfigError(
            f"No model_name configured for provider '{provider}'",
            public_message=f"No model is set for provider '{provider}'. Pick one in the model picker or set it in config.yaml.",
        )

    if provider == "claude":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=model,
            api_key=key,
            temperature=temperature,
            max_tokens=int(block.get("max_tokens", 4096)) if role == "main" else 1024,
            timeout=timeout,
            max_retries=retries,
        )

    if provider in OPENAI_COMPATIBLE:
        from langchain_openai import ChatOpenAI

        kwargs: dict[str, Any] = dict(
            model=model,
            api_key=key or "not-needed",
            temperature=temperature,
            timeout=timeout,
            max_retries=retries,
        )
        base_url = block.get("base_url") or OPENAI_COMPATIBLE[provider]
        if base_url:
            kwargs["base_url"] = base_url
        if provider in STREAM_USAGE:
            # Token counts on streamed answers too (a last chunk with usage), including the prompt tokens the
            # provider served from its prompt cache: input_token_details.cache_read. Without this a stream
            # reports nothing and the turn's tokens are estimated from characters.
            kwargs["stream_usage"] = True
        return ChatOpenAI(**kwargs)

    if provider == "ollama":
        from langchain_ollama import ChatOllama

        kwargs = dict(model=model, base_url=block.get("base_url"), temperature=temperature)
        if "reasoning" in block and "reasoning" in ChatOllama.model_fields:
            kwargs["reasoning"] = bool(block["reasoning"])
        return ChatOllama(**kwargs)

    raise LLMConfigError(
        f"Unknown LLM provider: {provider}",
        public_message=(
            "Unknown LLM provider "
            f"'{provider}'. Use one of: claude, openai, openrouter, groq, gemini, ollama, local, demo."
        ),
    )


@lru_cache(maxsize=8)
def _cached(provider: str, model: str, role: Role) -> BaseChatModel:
    llm = build_llm(provider, model, role)
    logger.info("LLM ready", extra={"provider": provider, "role": role, "model": model})
    return llm


@lru_cache(maxsize=8)
def _cached_chain(provider: str, model: str, fallbacks: tuple[str, ...], role: Role) -> BaseChatModel:
    """The chosen model first, then each fallback provider with its configured model. A fallback that isn't
    set up (no key) is left out with a warning; the chosen model must work, as without a chain."""
    from agentic_chatbot.components.resilient_llm import Candidate, FallbackChatModel

    retries = 0 if fallbacks else None
    candidates = [Candidate(provider, model, build_llm(provider, model, role, retries=retries),
                            max_request_tokens=request_limit(provider))]
    for name in fallbacks:
        fb_model = default_model(name, role) or default_model(name, "main")
        try:
            candidates.append(Candidate(name, fb_model, build_llm(name, fb_model, role, retries=0),
                                        max_request_tokens=request_limit(name)))
        except LLMConfigError as exc:
            logger.warning("Fallback provider %s skipped: %s", name, exc.error_message)
    logger.info("LLM chain ready", extra={"role": role, "chain": [c.name for c in candidates]})
    return FallbackChatModel(candidates=candidates)


@lru_cache(maxsize=64)
def _cached_user_chain(keys: tuple[tuple[str, str, str], ...], role: Role) -> BaseChatModel:
    """A user's own keys, in order. Each key gets its own circuit breaker, so one user's rejected key never
    pauses the provider for everyone else."""
    from agentic_chatbot.components.resilient_llm import Candidate, FallbackChatModel

    candidates = []
    for provider, model, api_key in keys:
        tag = hashlib.sha256(api_key.encode()).hexdigest()[:12]
        candidates.append(Candidate(provider, model, build_llm(provider, model, role, api_key=api_key, retries=0),
                                    breaker_key=f"own:{tag}:{provider}:{model}", shared=False))
    return FallbackChatModel(candidates=candidates, own_keys=True)


def get_llm(role: Role = "main") -> BaseChatModel:
    sync_config()
    keys = _user_keys()
    if keys:
        return _cached_user_chain(tuple((k.provider, k.model, k.api_key) for k in keys), role)
    provider = _provider_name(role)
    model = _model_name(provider, role)
    fallbacks = tuple(fallback_providers(provider))
    from agentic_chatbot.components.resilient_llm import daily_limits

    if fallbacks or provider in daily_limits():
        return _cached_chain(provider, model, fallbacks, role)
    # The model is part of the cache key, so a new pick in the UI takes effect on the next request.
    return _cached(provider, model, role)


def reset_llm_cache() -> None:
    _cached.cache_clear()
    _cached_chain.cache_clear()
    _cached_user_chain.cache_clear()


class LLMLoader:
    """Backwards-compatible wrapper for code that used ``LLMLoader().load_llm()``."""

    def load_llm(self) -> BaseChatModel:
        return get_llm("main")
