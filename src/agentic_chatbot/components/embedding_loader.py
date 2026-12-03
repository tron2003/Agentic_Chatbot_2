"""Embedding model factory (configured under ``embeddings`` in config.yaml)."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from langchain_core.embeddings import Embeddings

from agentic_chatbot.core.settings import config_section
from agentic_chatbot.exception.exception import VectorStoreException

_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}


def parse_duration(value: Any) -> float | None:
    """Ollama-style keep_alive ("30m", "1h", "90s", "300", "-1") in seconds. None = forever, 0 = unload at once."""
    if value is None or str(value).strip() == "":
        return 300.0  # Ollama's default
    text = str(value).strip().lower()
    if text.lstrip("-").isdigit():
        n = int(text)
        return None if n < 0 else float(n)
    total, found = 0.0, False
    for amount, unit in re.findall(r"(-?\d+(?:\.\d+)?)\s*(ms|s|m|h)", text):
        found = True
        if float(amount) < 0:
            return None
        total += float(amount) * _UNITS[unit]
    return total if found else 300.0


def keep_alive_seconds(value: Any) -> int:
    """keep_alive as the integer seconds OllamaEmbeddings accepts (-1 = keep loaded)."""
    seconds = parse_duration(value)
    return -1 if seconds is None else round(seconds)


def embedding_provider() -> str:
    return str(config_section("embeddings").get("provider") or "ollama").lower()


def _seconds(key: str, default: float) -> float:
    try:
        return max(1.0, float(config_section("embeddings").get(key) or default))
    except (TypeError, ValueError):
        return default


def batch_timeout() -> float:
    """Time limit for one embedding call once the model is loaded."""
    return _seconds("timeout_seconds", 60.0)


def load_timeout() -> float:
    """Time limit for a call that may have to load the model first."""
    return max(_seconds("load_timeout_seconds", 180.0), batch_timeout())


def request_timeout() -> float:
    """HTTP timeout for the embedding client: a little longer than the longest time limit."""
    return load_timeout() + 5.0


@lru_cache(maxsize=1)
def get_embeddings() -> Embeddings:
    cfg = config_section("embeddings")
    provider = embedding_provider()

    if provider == "ollama":
        from langchain_ollama import OllamaEmbeddings

        block = cfg.get("ollama") or {}
        return OllamaEmbeddings(
            model=block.get("model", "qwen3-embedding:0.6b"),
            base_url=block.get("base_url", "http://127.0.0.1:11434"),
            # Keep the model loaded between calls, so uploads and searches don't wait ~80 s for a reload.
            # OllamaEmbeddings takes whole seconds; config accepts "30m", "1h", "-1".
            keep_alive=keep_alive_seconds(block.get("keep_alive")),
            # The HTTP client gives up too, so a stuck request doesn't hold a worker thread forever
            # (components/embedding_runtime.py also puts a time limit on each call).
            client_kwargs={"timeout": request_timeout()},
        )

    if provider == "openai":
        from langchain_openai import OpenAIEmbeddings

        block = cfg.get("openai") or {}
        if not block.get("api_key"):
            raise VectorStoreException(
                "OPENAI_API_KEY missing for embeddings",
                public_message="OpenAI embeddings need OPENAI_API_KEY in .env.",
            )
        return OpenAIEmbeddings(model=block.get("model", "text-embedding-3-small"), api_key=block["api_key"])

    if provider == "fake":
        from langchain_core.embeddings import DeterministicFakeEmbedding

        return DeterministicFakeEmbedding(size=256)

    raise VectorStoreException(
        f"Unknown embedding provider {provider}",
        public_message=f"Unknown embedding provider '{provider}'. Use ollama, openai or fake.",
    )


class EmbeddingLoader:
    """Backwards-compatible wrapper."""

    def load_embeddings(self) -> Embeddings:
        return get_embeddings()
