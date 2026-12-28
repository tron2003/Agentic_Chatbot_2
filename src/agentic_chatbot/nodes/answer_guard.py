"""Last step of every answering node: the identity guardrail (services/identity_guard.py) and the check that an
answer doesn't repeat the app's own instructions (services/prompt_guard.py).

If the model claimed another identity, the corrected answer replaces what was
streamed (``draft_reset`` + the new text), so the client, the saved message and
the thread history all hold the corrected version. The model that actually
wrote the answer goes into the message's response metadata; routers like
``openrouter/free`` report it there, and the UI shows it under the answer.

After a fallback (OpenRouter busy, Groq answered), the answer is checked against
the model that wrote it, and the metadata says which provider stood in, so the UI
can show "with <model> · OpenRouter was busy".
"""

from __future__ import annotations

import logging
import re
from typing import Any

from langchain_core.runnables import RunnableConfig

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.nodes.events import emit
from agentic_chatbot.services.identity_guard import current_facts, guard_answer, is_identity_question, served_facts, served_model
from agentic_chatbot.services.prompt_guard import REFUSAL, asks_for_prompt, leaks_prompt

logger = logging.getLogger(__name__)

_LABELS = {"openrouter": "OpenRouter", "groq": "Groq", "gemini": "Gemini", "claude": "Anthropic",
           "openai": "OpenAI", "ollama": "Ollama"}

# gpt-oss models cite as 【1】, 【1†L3-L8】 or 【1, 2】 whatever the prompt says; the app's citations are [1].
_LENTICULAR = re.compile(r"【\s*(\d{1,2}(?:\s*,\s*\d{1,2})*)\s*(?:†[^】]*)?】")


def plain_citations(text: str) -> str:
    return _LENTICULAR.sub(lambda m: "".join(f"[{n.strip()}]" for n in m.group(1).split(",")), text)


def _fallback(response: Any) -> tuple[Any, list[str], dict[str, Any]]:
    """(facts for the model that wrote it, model names that didn't, metadata to keep) after a fallback."""
    facts = served_facts(response)
    if facts is None:
        return None, [], {}
    meta = getattr(response, "response_metadata", None) or {}
    chosen = current_facts()
    stale = [chosen.model]
    if chosen.provider != facts.provider:
        stale.append(_LABELS.get(chosen.provider, chosen.provider))
    keep = {"served_provider": facts.provider, "served_model": facts.model,
            "fallback_from": list(meta.get("fallback_from") or []),
            **({"fallback_why": list(meta["fallback_why"])} if meta.get("fallback_why") else {})}
    return facts, stale, keep


def answer_config(config: RunnableConfig, question: str) -> tuple[RunnableConfig, bool]:
    """Keep sensitive answers private until checked, including on tool and report routes."""
    tags = config.get("tags") or []
    if "nostream" in tags:
        return config, True
    settings = get_settings()
    hold = settings.hold_answer_drafts if settings.hold_answer_drafts is not None else settings.is_production
    if hold or asks_for_prompt(question) or is_identity_question(question):
        return {**config, "tags": [*tags, "nostream"]}, True
    return config, False


def _leaks(answer: str, question: str | None) -> bool:
    try:
        return leaks_prompt(answer, question)
    except Exception:
        logger.exception("Prompt check failed; withholding the unchecked answer")
        return True


def finish_answer(answer: str, response: Any, question: str | None, *, streamed: bool = True,
                  route: str = "chat") -> tuple[str, dict[str, Any]]:
    """Check the answer; return (text to keep, response metadata for the AIMessage).

    ``streamed=False`` means the client hasn't seen any of the answer yet (the call
    was tagged ``nostream``), so the final text is sent now.
    """
    if route != "chat":  # nothing to cite there, and 【1】 can be an ordinary heading in Japanese or Chinese
        answer = plain_citations(answer)
    served = served_model(response)
    try:
        facts, stale, fallback = _fallback(response)
    except Exception:  # noqa: BLE001 - a guardrail bug must never cost the user their answer
        logger.exception("Couldn't read which model answered; checking against the chosen one")
        facts, stale, fallback = None, [], {}
    if _leaks(answer, question):
        logger.warning("Withheld a %s answer that repeated the system prompt", route, extra={"served_model": served})
        if streamed:
            emit({"type": "draft_reset"})
        emit({"type": "token", "text": REFUSAL})
        return REFUSAL, {**({"model_name": served} if served else {}), **fallback}
    try:
        result = guard_answer(answer, question=question, served=served, facts=facts, stale=stale)
    except Exception:  # noqa: BLE001 - a guardrail bug must never cost the user their answer
        logger.exception("Identity guardrail failed; keeping the answer as written")
        result = None
    text = result.text if result else answer
    if result and result.changed:
        logger.warning("Replaced an identity claim in the %s answer: %s", route, " | ".join(result.claims)[:300],
                       extra={"served_model": served})
        if streamed:
            emit({"type": "draft_reset"})
    if text and (not streamed or (result and result.changed)):
        emit({"type": "token", "text": text})
    return text, {**({"model_name": served} if served else {}), **fallback}
