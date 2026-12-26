"""After a fallback, the assistant names the model that actually answered (components/resilient_llm.py +
services/identity_guard.py).

The system prompt is built once per turn for the chosen model. When OpenRouter is busy and Groq answers,
Groq must read, say, and be checked against, its own name, and the saved answer must record it.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from agentic_chatbot.components import llm_loader, resilient_llm
from agentic_chatbot.components.resilient_llm import Candidate, FallbackChatModel
from agentic_chatbot.core.settings import reset_caches
from agentic_chatbot.nodes import answer_guard
from agentic_chatbot.services import identity_guard
from agentic_chatbot.services.identity_guard import facts_for, guard_answer, identity_section, retarget_prompt
from tests.test_phase1 import HTTPErr

CHOSEN = ("openrouter", "openai/gpt-oss-20b:free")
GROQ = ("groq", "openai/gpt-oss-120b")
GEMINI = ("gemini", "gemini-2.5-flash")


class Echo(BaseChatModel):
    """Answers "which model are you" from its own system prompt, like an obedient model; records what it got."""

    errors: list = Field(default_factory=list)
    seen: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "echo"

    def _answer(self, messages) -> str:
        self.seen.append(list(messages))
        system = next((m.content for m in messages if m.type == "system"), "")
        line = re.search(r"The language model writing your answers is (.+?)\. Never", system)
        return f"I'm Reittiä, and my answers are written by {line.group(1) if line else 'an unknown model'}."

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self._answer(messages)))])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._generate(messages)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        for word in self._answer(messages).split(" "):
            yield ChatGenerationChunk(message=AIMessageChunk(content=word + " "))


def chain(*pairs: tuple[tuple[str, str], Echo]) -> FallbackChatModel:
    return FallbackChatModel(candidates=[Candidate(p, m, model) for (p, m), model in pairs])


@pytest.fixture(autouse=True)
def chosen_is_openrouter(monkeypatch):
    """The model picker says OpenRouter (the system prompt is written for it)."""
    resilient_llm.breakers.reset()
    resilient_llm.budget.reset()
    monkeypatch.setenv("LLM_DAILY_LIMITS", "")
    monkeypatch.setenv("LLM_FALLBACK_ROUNDS", "1")

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(resilient_llm, "_backoff", no_wait)
    monkeypatch.setattr(llm_loader, "active_model", lambda role="main": CHOSEN)
    reset_caches()
    yield
    resilient_llm.breakers.reset()
    resilient_llm.budget.reset()


def prompt(question: str = "which model are you?") -> list:
    return [SystemMessage(content="You are Reittiä.\n" + identity_section(facts_for(*CHOSEN)) + "Be concise."),
            HumanMessage(content=question)]


# ── rewriting the prompt ──────────────────────────────────────────────────────

def test_retarget_rewrites_only_the_identity_section():
    original = prompt()
    out = retarget_prompt(original, *GROQ, chosen=facts_for(*CHOSEN))
    system = out[0].content
    assert "openai/gpt-oss-120b, running on Groq" in system
    assert "through OpenRouter" not in system and "gpt-oss-20b" not in system
    assert system.startswith("You are Reittiä.\n") and system.endswith("Be concise.")
    assert out[1] is original[1], "the conversation itself is untouched"
    assert "through OpenRouter" in original[0].content, "the caller's messages aren't modified"


def test_retarget_is_a_no_op_for_the_chosen_model_or_without_an_identity_section():
    original = prompt()
    assert retarget_prompt(original, *CHOSEN, chosen=facts_for(*CHOSEN)) is original
    plain = [SystemMessage(content="Classify the question."), HumanMessage(content="hi")]
    assert retarget_prompt(plain, *GROQ, chosen=facts_for(*CHOSEN)) is plain


def test_retarget_handles_content_blocks():
    section = identity_section(facts_for(*CHOSEN))
    msgs = [SystemMessage(content=[{"type": "text", "text": section}, {"type": "text", "text": "rules"}])]
    out = retarget_prompt(msgs, *GEMINI, chosen=facts_for(*CHOSEN))
    assert "gemini-2.5-flash from Google" in out[0].content[0]["text"]
    assert out[0].content[1] == {"type": "text", "text": "rules"}


# ── the chain sends each provider its own prompt ─────────────────────────────

@pytest.mark.parametrize("streaming", [False, True])
def test_the_stand_in_reads_and_says_its_own_name(streaming):
    openrouter, groq = Echo(errors=[HTTPErr(429, retry_after=30)]), Echo()
    model = chain((CHOSEN, openrouter), (GROQ, groq))

    async def run():
        if not streaming:
            return await model.ainvoke(prompt())
        out = None
        async for chunk in model.astream(prompt()):
            out = chunk if out is None else out + chunk
        return out

    msg = asyncio.run(run())
    assert "openai/gpt-oss-120b, running on Groq" in msg.content
    assert "OpenRouter" not in msg.content
    assert "through OpenRouter" in openrouter.seen[0][0].content if openrouter.seen else True
    assert "running on Groq" in groq.seen[0][0].content
    meta = msg.response_metadata
    assert meta["served_provider"] == "groq" and meta["served_model"] == "openai/gpt-oss-120b"
    assert meta["fallback_from"] == ["openrouter"]


def test_the_chosen_model_gets_the_prompt_unchanged():
    openrouter = Echo()
    msg = asyncio.run(chain((CHOSEN, openrouter), (GROQ, Echo())).ainvoke(prompt()))
    assert "through OpenRouter" in msg.content
    assert "fallback_from" not in msg.response_metadata
    assert openrouter.seen[0][0].content == prompt()[0].content


def test_a_second_fallback_names_the_third_provider():
    model = chain((CHOSEN, Echo(errors=[HTTPErr(503)])), (GROQ, Echo(errors=[HTTPErr(429)])), (GEMINI, Echo()))
    msg = asyncio.run(model.ainvoke(prompt()))
    assert "gemini-2.5-flash from Google" in msg.content
    assert msg.response_metadata["fallback_from"] == ["openrouter", "groq"]


def test_the_chosen_provider_answering_in_a_retry_round_is_not_a_fallback(monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_ROUNDS", "2")
    reset_caches()
    model = chain((CHOSEN, Echo(errors=[HTTPErr(503)])), (GROQ, Echo(errors=[HTTPErr(503)])))
    msg = asyncio.run(model.ainvoke(prompt()))
    assert "through OpenRouter" in msg.content
    assert msg.response_metadata["served_provider"] == "openrouter"
    assert "fallback_from" not in msg.response_metadata


def test_a_skipped_chosen_provider_still_counts_as_a_fallback():
    """Production, 11 Dec: the first call got a 404 and opened OpenRouter's breaker; every later call SKIPPED
    OpenRouter instead of trying it, so the answer looked like OpenRouter's and the UI named the wrong model."""
    model = chain((CHOSEN, Echo(errors=[HTTPErr(404, "model not found")])), (GROQ, Echo()))
    first = asyncio.run(model.ainvoke(prompt()))
    assert first.response_metadata["fallback_from"] == ["openrouter"]
    second = asyncio.run(model.ainvoke(prompt()))  # OpenRouter is cooling down now: skipped, not tried
    assert second.response_metadata["served_provider"] == "groq"
    assert second.response_metadata["fallback_from"] == ["openrouter"]
    assert "running on Groq" in second.content


def test_a_retired_model_is_logged_once_with_the_setting_to_change(caplog):
    resilient_llm._retired_logged.clear()
    retired = HTTPErr(404, "This model is unavailable for free. The paid version is available now")
    model = chain((CHOSEN, Echo(errors=[retired, retired])), (GROQ, Echo()))
    with caplog.at_level("ERROR", logger="agentic_chatbot.components.resilient_llm"):
        asyncio.run(model.ainvoke(prompt()))
        resilient_llm.breakers.reset()
        asyncio.run(model.ainvoke(prompt()))
    errors = [r.getMessage() for r in caplog.records if "no longer serves" in r.getMessage()]
    assert len(errors) == 1
    assert "openai/gpt-oss-20b:free" in errors[0] and "OPENROUTER_MODEL" in errors[0]


def test_a_rewrite_failure_still_answers(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(identity_guard, "retarget_prompt", broken)
    model = chain((CHOSEN, Echo(errors=[HTTPErr(429)])), (GROQ, Echo()))
    assert asyncio.run(model.ainvoke(prompt())).content


# ── the guard checks against the model that answered ─────────────────────────

def test_guard_replaces_a_stale_model_name_on_identity_questions():
    groq = facts_for(*GROQ)
    stale_answer = "I'm Reittiä, and my answers are written by openai/gpt-oss-20b:free through OpenRouter."
    result = guard_answer(stale_answer, question="what model are you?", facts=groq,
                          stale=["openai/gpt-oss-20b:free", "OpenRouter"])
    assert result.changed
    assert "openai/gpt-oss-120b, running on Groq" in result.text
    assert "20b:free" not in result.text and "OpenRouter" not in result.text


def test_guard_leaves_model_names_alone_outside_identity_questions():
    groq = facts_for(*GROQ)
    answer = "For coding, openai/gpt-oss-20b:free on OpenRouter is a decent free choice."
    result = guard_answer(answer, question="which free model is good for code?", facts=groq,
                          stale=["openai/gpt-oss-20b:free", "OpenRouter"])
    assert not result.changed and result.text == answer


def test_finish_answer_uses_the_stand_ins_facts_and_keeps_the_fallback():
    response = AIMessage(content="x", response_metadata={
        "model_name": "openai/gpt-oss-120b", "served_provider": "groq", "served_model": "openai/gpt-oss-120b",
        "served_by": "groq:openai/gpt-oss-120b", "fallback_from": ["openrouter"]})
    text, meta = answer_guard.finish_answer(
        "I'm Reittiä, and my answers are written by openai/gpt-oss-20b:free through OpenRouter.",
        response, "which model are you?", streamed=False)
    assert "running on Groq" in text and "OpenRouter" not in text
    assert meta == {"model_name": "openai/gpt-oss-120b", "served_provider": "groq",
                    "served_model": "openai/gpt-oss-120b", "fallback_from": ["openrouter"]}


def test_lenticular_citations_become_plain_ones():
    response = AIMessage(content="")
    answer = "Kept 14 days【1】, replayable【2†L3-L8】 by admins 【1, 3】."
    text, _ = answer_guard.finish_answer(answer, response, "how long?", route="rag")
    assert text == "Kept 14 days[1], replayable[2] by admins [1][3]."
    assert answer_guard.finish_answer("【1】 見出し", response, "hi", route="chat")[0] == "【1】 見出し"


def test_finish_answer_without_a_fallback_is_as_before():
    response = AIMessage(content="x", response_metadata={"model_name": "openai/gpt-oss-20b"})
    text, meta = answer_guard.finish_answer("Paris is the capital of France.", response, "capital of France?",
                                            streamed=False)
    assert text == "Paris is the capital of France." and meta == {"model_name": "openai/gpt-oss-20b"}


# ── end to end: a chat turn ──────────────────────────────────────────────────

def test_a_chat_turn_after_a_fallback(monkeypatch, stream):
    from agentic_chatbot.nodes import chat_node

    model = chain((CHOSEN, Echo(errors=[HTTPErr(429, retry_after=30)])), (GROQ, Echo()))
    monkeypatch.setattr(chat_node, "get_llm", lambda role="main": model)
    events = stream({"message": "which model are you?"})
    done = next(e for e in events if e["type"] == "done")
    stored = done["message"]
    assert "openai/gpt-oss-120b, running on Groq" in stored["content"]
    assert "OpenRouter" not in stored["content"]
    meta = stored["metadata"]
    assert meta["route"] == "chat"
    assert meta["served_model"] == "openai/gpt-oss-120b"
    assert meta["served_provider"] == "groq" and meta["fallback_from"] == ["openrouter"]
