"""
Per-user daily limits, needed before sign-up is open to anyone.

What is limited (settings ``QUOTA_*``, 0 = no limit):

* messages per day: every new message or regenerate counts one; approving
  a paused answer doesn't.
* tokens per day: every model call in a turn (router, answer, summaries,
  research workers, memory), from the provider's reported usage, or about
  four characters per token when a provider reports none.
* uploaded MB per day, number of documents, and total stored MB.

Limits apply only while accounts are on, to signed-in users. The admin and
API-key callers (scripts, ``/v1``, ``/mcp``, which act as the admin) are
exempt unless ``QUOTA_EXEMPT_ADMIN=false``. Usage is still counted for
everyone, so ``GET /api/usage`` shows it.

Days are UTC dates: counts start again at 00:00 UTC (05:30 in India). A turn
that is already running finishes even if it goes over the token limit; the
next message is refused.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.outputs import LLMResult

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import Principal, current_principal
from agentic_chatbot.services.store import get_store

logger = logging.getLogger(__name__)

MB = 1024 * 1024


class QuotaExceeded(Exception):
    """Over a daily limit (HTTP 429)."""

    def __init__(self, kind: str, message: str, retry_after: int):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after = retry_after


@dataclass(frozen=True)
class Limits:
    messages_per_day: int
    tokens_per_day: int
    upload_mb_per_day: int
    max_documents: int
    storage_mb: int


def limits() -> Limits:
    s = get_settings()
    return Limits(max(0, s.quota_messages_per_day), max(0, s.quota_tokens_per_day),
                  max(0, s.quota_upload_mb_per_day), max(0, s.quota_max_documents), max(0, s.quota_storage_mb))


def today() -> date:
    return datetime.now(UTC).date()


def seconds_to_reset() -> int:
    now = datetime.now(UTC)
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return max(1, int((midnight - now).total_seconds()))


def _resets_in() -> str:
    secs = seconds_to_reset()
    hours, minutes = divmod(secs // 60, 60)
    when = f"{hours} h {minutes} min" if hours else f"{max(1, minutes)} min"
    return f"Your limit resets at midnight UTC, in {when}."


def applies(principal: Principal | None = None) -> bool:
    """True when the caller has limits: accounts on, signed in, and not an exempt admin or API key."""
    settings = get_settings()
    if not settings.accounts_enabled:
        return False
    principal = principal or current_principal()
    if principal.via != "session":
        return not settings.quota_exempt_admin  # API keys act as the admin
    return not (principal.is_admin and settings.quota_exempt_admin)


# ── chat ─────────────────────────────────────────────────────────────────────

async def check_chat(principal: Principal | None = None, *, new_message: bool = True, own_key: bool = False) -> None:
    """Raise QuotaExceeded when the user can't start another turn today.

    ``own_key``: the turn runs on the user's own API keys, so they pay for the tokens and the token limit
    doesn't apply. The message limit still does (it also protects the server)."""
    principal = principal or current_principal()
    if not applies(principal):
        return
    lim = limits()
    used = await get_store().get_usage(principal.user_id, today())
    if new_message and lim.messages_per_day and used["messages"] >= lim.messages_per_day:
        raise QuotaExceeded("messages", f"You've sent today's {lim.messages_per_day} messages. {_resets_in()}",
                            seconds_to_reset())
    if lim.tokens_per_day and not own_key and used["tokens"] >= lim.tokens_per_day:
        raise QuotaExceeded("tokens", f"You've used today's {lim.tokens_per_day:,} tokens. {_resets_in()}",
                            seconds_to_reset())


async def record_message(user_id: str) -> None:
    await get_store().add_usage(user_id, today(), messages=1)


async def record_tokens(user_id: str, tokens: int) -> None:
    if tokens > 0:
        await get_store().add_usage(user_id, today(), tokens=tokens)


class UsageCounter(AsyncCallbackHandler):
    """Adds up the tokens of every model call in one turn (passed in the graph's run config)."""

    raise_error = False

    def __init__(self) -> None:
        self.tokens = 0
        # What providers reported (no estimates): prompt tokens, the part served from a prompt cache, output.
        self.input_tokens = 0
        self.cached_tokens = 0
        self.output_tokens = 0
        self.calls = 0
        self._prompt_chars: dict[UUID, int] = {}

    def summary(self) -> dict[str, Any] | None:
        """The turn's reported usage for the message metadata, or None when no provider reported any."""
        if not self.input_tokens:
            return None
        return {"calls": self.calls, "input_tokens": self.input_tokens, "cached_tokens": self.cached_tokens,
                "output_tokens": self.output_tokens,
                "cache_hit_rate": round(self.cached_tokens / self.input_tokens, 3)}

    def _count(self, usage: dict[str, Any]) -> None:
        self.calls += 1
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        details = usage.get("input_token_details") or {}
        self.cached_tokens += int(details.get("cache_read") or 0)

    async def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[Any]], *,
                                  run_id: UUID, **kwargs: Any) -> None:
        self._prompt_chars[run_id] = sum(len(str(getattr(m, "content", m))) for batch in messages for m in batch)

    async def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], *, run_id: UUID,
                           **kwargs: Any) -> None:
        self._prompt_chars[run_id] = sum(len(p) for p in prompts)

    async def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        prompt_chars = self._prompt_chars.pop(run_id, 0)
        reported = 0
        output_chars = 0
        for batch in response.generations or []:
            for gen in batch:
                output_chars += len(gen.text or "")
                usage = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
                reported += int(usage.get("total_tokens") or 0)
                if usage.get("input_tokens"):
                    self._count(usage)
        if not reported:
            usage = (response.llm_output or {}).get("token_usage") or (response.llm_output or {}).get("usage") or {}
            reported = int(usage.get("total_tokens") or 0) if isinstance(usage, dict) else 0
        self.tokens += reported or (prompt_chars + output_chars + 3) // 4

    async def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._prompt_chars.pop(run_id, None)


# ── uploads ──────────────────────────────────────────────────────────────────

@dataclass
class UploadAllowance:
    """What one upload request may still add. ``None`` fields mean no limit."""

    user_id: str
    limited: bool
    files_left: int | None
    bytes_left: int | None  # the smaller of today's upload allowance and the storage left

    def admit(self, name: str, size: int) -> str | None:
        """Error message when this file doesn't fit, else None (and count it)."""
        if not self.limited:
            return None
        if self.files_left is not None and self.files_left <= 0:
            return (f"{name} wasn't added: you've reached the limit of {limits().max_documents} documents. "
                    "Delete some to add more.")
        if self.bytes_left is not None and size > self.bytes_left:
            left = max(0, self.bytes_left) / MB
            return (f"{name} wasn't added: it's {size / MB:.1f} MB and you have {left:.1f} MB left "
                    f"(today's uploads or your storage). {_resets_in()}")
        if self.files_left is not None:
            self.files_left -= 1
        if self.bytes_left is not None:
            self.bytes_left -= size
        return None


async def upload_allowance(principal: Principal | None = None) -> UploadAllowance:
    """Raise QuotaExceeded when nothing more can be uploaded; otherwise what is left."""
    principal = principal or current_principal()
    if not applies(principal):
        return UploadAllowance(principal.user_id, False, None, None)
    lim = limits()
    store = get_store()
    docs = await store.list_documents()  # the current user's documents only
    used = await store.get_usage(principal.user_id, today())
    files_left = lim.max_documents - len(docs) if lim.max_documents else None
    candidates = []
    if lim.upload_mb_per_day:
        candidates.append(lim.upload_mb_per_day * MB - used["upload_bytes"])
    if lim.storage_mb:
        candidates.append(lim.storage_mb * MB - sum(int(d.get("size_bytes") or 0) for d in docs))
    bytes_left = min(candidates) if candidates else None
    if files_left is not None and files_left <= 0:
        raise QuotaExceeded("documents", f"You've reached the limit of {lim.max_documents} documents. "
                            "Delete some to add more.", 0)
    if bytes_left is not None and bytes_left <= 0:
        raise QuotaExceeded("uploads", f"You've used today's upload allowance or your storage. {_resets_in()}",
                            seconds_to_reset())
    return UploadAllowance(principal.user_id, True, files_left, bytes_left)


async def record_upload(user_id: str, size: int) -> None:
    if size > 0:
        await get_store().add_usage(user_id, today(), upload_bytes=size)


# ── summary ──────────────────────────────────────────────────────────────────

async def usage_summary(principal: Principal | None = None) -> dict[str, Any]:
    principal = principal or current_principal()
    store = get_store()
    used = await store.get_usage(principal.user_id, today())
    docs = await store.list_documents()
    lim = limits()
    limited = applies(principal)
    # With accounts on, the configured limits are reported even to exempt callers (the admin), so the
    # Settings window can draw usage against them; `limited` says whether they are enforced for this caller.
    show = get_settings().accounts_enabled

    def item(value: int, limit: int) -> dict[str, int | None]:
        return {"used": value, "limit": (limit or None) if show else None}

    return {
        "limited": limited,
        "day": today().isoformat(),
        "resets_in_seconds": seconds_to_reset(),
        "messages": item(used["messages"], lim.messages_per_day),
        "tokens": item(used["tokens"], lim.tokens_per_day),
        "upload_mb": item(round(used["upload_bytes"] / MB, 1), lim.upload_mb_per_day),  # type: ignore[arg-type]
        "documents": item(len(docs), lim.max_documents),
        "storage_mb": item(round(sum(int(d.get("size_bytes") or 0) for d in docs) / MB, 1),  # type: ignore[arg-type]
                           lim.storage_mb),
    }
