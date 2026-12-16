"""Prompt caching (Groq, OpenAI, OpenRouter) matches the start of a prompt: whatever stays the same between turns
must come before whatever changes. These tests pin that order, so a later edit can't put the user's memories
or the chat summary in front of the fixed instructions and quietly drop the cache hit rate to zero."""

from __future__ import annotations

import pytest

from agentic_chatbot.prompts.agent_prompt import build_agent_prompt
from agentic_chatbot.prompts.prompt import build_chat_prompt
from agentic_chatbot.prompts.rag_prompt import build_rag_prompt

MARK = "What you know about the user"


def _shared_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


@pytest.mark.parametrize("build", [
    lambda s, m: build_chat_prompt(s, m),
    lambda s, m: build_rag_prompt(s, m),
    lambda s, m: build_agent_prompt(["web_search", "calculator"], s, m),
], ids=["chat", "rag", "agent"])
def test_the_changing_parts_come_last(build):
    first = build("They talked about Kyoto.", "- name: Kanish")
    later = build("They talked about Kyoto, then about trains.", "- name: Kanish\n- likes ramen")
    same = _shared_prefix(first, later)
    # Everything up to the user's memories is identical between the two turns...
    assert first.index(MARK) <= same
    # ...and that fixed part is most of the prompt, which is what the provider can serve from cache.
    assert same / len(first) > 0.6
    # The summary, the part that changes most often, is after the memories.
    assert first.index("Conversation summary") > first.index(MARK)


def test_the_chat_prompt_is_the_same_on_every_turn_of_a_day():
    assert build_chat_prompt("s", "m") == build_chat_prompt("s", "m")
