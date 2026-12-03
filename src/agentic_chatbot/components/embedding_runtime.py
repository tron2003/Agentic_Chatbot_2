"""
Time limits and warm-up for embedding calls.

Uploads used to spin forever when Ollama was slow: nothing put a limit on an
embedding call, and after 5 idle minutes Ollama unloads the model, so the next
upload or search first waited ~80 s for it to load. This module:

* runs every blocking embedding call (indexing a batch, a similarity search) in
  a worker thread with a time limit, and turns a timeout into a clear error;
* gives the first call a longer limit (``embeddings.load_timeout_seconds``)
  while the model may still be loading, and the normal one
  (``embeddings.timeout_seconds``) once a call has succeeded recently;
* can warm the model up in the background when the server starts.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any, TypeVar

from agentic_chatbot.components.embedding_loader import (
    batch_timeout,
    embedding_provider,
    get_embeddings,
    load_timeout,
)
from agentic_chatbot.core.flags import as_flag
from agentic_chatbot.core.settings import config_section
from agentic_chatbot.exception.exception import VectorStoreException

logger = logging.getLogger(__name__)

T = TypeVar("T")

_warm_until = 0.0          # monotonic time until which the model is assumed to be loaded
_last_load_seconds: float | None = None
_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}


class EmbeddingTimeout(VectorStoreException):
    """The embedding model didn't answer within its time limit."""

    error_code = "EMBEDDING_TIMEOUT"
    status_code = 504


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


def _keep_alive_seconds() -> float | None:
    if embedding_provider() != "ollama":
        return None  # hosted providers don't unload anything
    block = config_section("embeddings").get("ollama") or {}
    return parse_duration(block.get("keep_alive"))


def is_warm() -> bool:
    if embedding_provider() != "ollama":
        return True
    return time.monotonic() < _warm_until


def _mark_warm() -> None:
    global _warm_until
    keep = _keep_alive_seconds()
    # Treat the model as loaded for most of its keep-alive time; a little margin for clock and idle drift.
    _warm_until = float("inf") if keep is None else time.monotonic() + max(0.0, keep * 0.9 - 5)


def reset_warm_state() -> None:
    global _warm_until, _last_load_seconds
    _warm_until = 0.0
    _last_load_seconds = None


def current_timeout() -> float:
    return batch_timeout() if is_warm() else load_timeout()


def _timeout_message(limit: float, what: str) -> str:
    if embedding_provider() == "ollama":
        return (f"The embedding model didn't answer within {limit:.0f} s while {what}. Ollama may still be loading it, "
                "or the computer is short on memory: close a few apps and try again "
                "(or raise EMBED_TIMEOUT_SECONDS / EMBED_LOAD_TIMEOUT_SECONDS in .env).")
    return f"The embedding service didn't answer within {limit:.0f} s while {what}. Try again in a moment."


async def run_embedding(fn: Callable[..., T], *args: Any, what: str = "embedding", **kwargs: Any) -> T:
    """Run a blocking call that embeds text in a worker thread, with a time limit.

    The worker thread can't be killed, but the HTTP client has its own timeout
    (``embedding_loader.request_timeout``), so it ends soon after.
    """
    limit = current_timeout()
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=limit)
    except TimeoutError as exc:
        raise EmbeddingTimeout(f"Embedding timed out after {limit:.0f}s ({what})",
                               public_message=_timeout_message(limit, what)) from exc
    took = time.monotonic() - started
    if not is_warm() and took > 5:
        logger.info("Embedding model loaded in %.1f s (%s)", took, what)
    _mark_warm()
    return result


async def warm_up() -> float | None:
    """Load the embedding model now (one tiny embedding). Returns the seconds it took, or None if it failed."""
    global _last_load_seconds
    if embedding_provider() != "ollama":
        return None
    from agentic_chatbot.services.knowledge_base import ensure_embeddings_ready

    started = time.monotonic()
    try:
        await ensure_embeddings_ready()
        await run_embedding(get_embeddings().embed_query, "warm-up", what="loading the model")
    except Exception as exc:  # noqa: BLE001 - warm-up is best effort
        logger.info("Embedding warm-up skipped: %s", getattr(exc, "public_message", None) or exc)
        return None
    _last_load_seconds = time.monotonic() - started
    logger.info("Embedding model warm (%.1f s)", _last_load_seconds)
    return _last_load_seconds


def warmup_enabled() -> bool:
    if embedding_provider() != "ollama":
        return False
    block = config_section("embeddings").get("ollama") or {}
    return as_flag(block.get("warmup"), default=True)


def status() -> dict[str, Any]:
    """For /api/meta: is the model loaded, and how long the last warm-up took."""
    return {"warm": is_warm(), "last_load_seconds": _last_load_seconds,
            "timeout_seconds": batch_timeout(), "load_timeout_seconds": load_timeout()}
