"""
Turn a follow-up question into a standalone search query.

"What are its limitations?" searches the vector store for the word "its": the
passages about the paper the user means never come back. Before searching, the
routing model rewrites the latest message using the recent conversation
("What are the limitations of MuRAG?"). The first message of a chat, and any
failure or timeout, use the question as it is.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from contextvars import ContextVar

from langchain_core.messages import BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from agentic_chatbot.components.llm_loader import get_llm
from agentic_chatbot.core.flags import as_flag
from agentic_chatbot.core.settings import config_section
from agentic_chatbot.utils.message_builder import message_text, strip_think, transcript

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 6
MAX_QUERY_CHARS = 300

# Why the last rewrite in this task fell back to the question as typed (a rate limit, a timeout), or None.
# The search API reports it, so the eval's "+rewrite" rows can say which questions weren't really rewritten
# instead of quietly scoring the original question as a rewrite (3 Dec baseline).
_failure: ContextVar[str | None] = ContextVar("rewrite_failure", default=None)


def rewrite_failure() -> str | None:
    return _failure.get()

REWRITE_PROMPT = """Rewrite the user's latest message as a standalone search query for finding passages in their documents.

Rules:
- Replace pronouns and references ("it", "they", "that paper", "the second method") with what they refer to in the conversation.
- Keep names, numbers, acronyms and technical terms exactly as written.
- If the latest message is already understandable on its own, return it unchanged.
- Do not answer the question. Do not add facts that aren't in the conversation.
- Reply with the query only: one line, no quotes, no explanation.

{summary}Conversation:
{history}

Latest message: {question}

Standalone search query:"""

_PREFIX = re.compile(r"^(standalone search query|search query|query|rewritten query)\s*:\s*", re.I)


def rewrite_enabled() -> bool:
    return as_flag(config_section("rag").get("rewrite_query"), default=True)


def needs_rewrite(messages: Sequence[BaseMessage]) -> bool:
    """Only follow-ups need rewriting: there must be an earlier user message in the window."""
    return sum(1 for m in messages if isinstance(m, HumanMessage)) > 1


def clean_query(text: str, fallback: str) -> str:
    """The model's reply as a single-line query; the original question when the reply is unusable."""
    text = strip_think(text).strip()
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    line = _PREFIX.sub("", line).strip().strip('"').strip("'").strip("`").strip()
    if not line or len(line) > MAX_QUERY_CHARS:
        return fallback
    return line


async def rewrite_query(messages: Sequence[BaseMessage], question: str, summary: str | None = None,
                        config: RunnableConfig | None = None, enabled: bool | None = None) -> str:
    """A standalone version of ``question`` for retrieval (or ``question`` itself).

    ``messages`` is the conversation ending with the latest user message;
    ``enabled`` overrides ``rag.rewrite_query``.
    """
    _failure.set(None)
    on = rewrite_enabled() if enabled is None else enabled
    if not question.strip() or not on or not needs_rewrite(messages):
        return question
    last_user = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
    earlier = list(messages[:last_user])
    history = transcript(earlier[-MAX_HISTORY_MESSAGES:], max_chars_per_message=600)
    if not history:
        return question
    prompt = REWRITE_PROMPT.format(
        summary=f"Summary of earlier conversation:\n{summary}\n\n" if summary else "",
        history=history,
        question=question,
    )
    timeout = float(config_section("rag").get("rewrite_timeout_seconds") or 15)
    quiet: RunnableConfig = {**(config or {}), "tags": [*((config or {}).get("tags") or []), "nostream"]}
    try:
        reply = await asyncio.wait_for(get_llm("router").ainvoke([HumanMessage(content=prompt)], config=quiet), timeout)
    except Exception as exc:  # noqa: BLE001 - retrieval still works with the original question
        logger.info("Query rewrite skipped (%s: %s)", type(exc).__name__, str(exc)[:160])
        _failure.set(f"{type(exc).__name__}: {str(exc)[:120]}")
        return question
    rewritten = clean_query(message_text(reply.content), question)
    if rewritten != question:
        logger.info("Rewrote search query", extra={"query": rewritten[:200]})
    return rewritten
