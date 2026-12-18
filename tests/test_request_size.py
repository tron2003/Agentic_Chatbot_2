"""Requests too big for a provider (Groq free: 413 over 8,000 tokens a minute) go to the next provider
without a call and without pausing the provider for everyone (components/resilient_llm.py)."""

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from agentic_chatbot.components import resilient_llm
from agentic_chatbot.components.llm_loader import request_limit
from agentic_chatbot.components.resilient_llm import (
    Candidate,
    FallbackChatModel,
    ModelsBusyError,
    classify,
    request_tokens,
)


class Http413(Exception):
    def __init__(self):
        super().__init__("Error code: 413 - {'error': {'message': 'Request too large for model `openai/gpt-oss-120b` "
                         "on tokens per minute (TPM): Limit 8000, Requested 31903, please reduce your message size "
                         "and try again.', 'type': 'tokens', 'code': 'rate_limit_exceeded'}}")
        self.status_code = 413
        self.response = SimpleNamespace(status_code=413, headers={})


class Fake(BaseChatModel):
    reply: str = "ok"
    errors: list = Field(default_factory=list)
    calls: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply))])


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    resilient_llm.breakers.reset()
    resilient_llm.budget.reset()
    monkeypatch.setenv("LLM_DAILY_LIMITS", "")
    monkeypatch.setenv("LLM_FALLBACK_ROUNDS", "1")
    yield
    resilient_llm.breakers.reset()


def test_413_is_too_large_and_leaves_the_breaker_closed():
    assert classify(Http413()) == ("too_large", None), "not rate_limit, although Groq's body says so"
    groq, gemini = Fake(reply="groq", errors=[Http413()] * 3), Fake(reply="gemini")
    model = FallbackChatModel(candidates=[Candidate("groq", "g", groq), Candidate("gemini", "m", gemini)])
    for _ in range(3):
        assert asyncio.run(model.ainvoke("big")).content == "gemini"
    assert resilient_llm.breakers.wait_seconds("groq:g") == 0, "three big requests don't pause Groq for small ones"
    assert asyncio.run(model.ainvoke("small")).content == "groq"


def test_requests_over_the_limit_skip_the_provider_without_calling_it():
    groq, gemini = Fake(reply="groq"), Fake(reply="gemini")
    model = FallbackChatModel(candidates=[Candidate("groq", "g", groq, max_request_tokens=100),
                                          Candidate("gemini", "m", gemini)])
    message = asyncio.run(model.ainvoke([HumanMessage(content="word " * 1000)]))
    assert message.content == "gemini" and groq.calls == 0
    assert asyncio.run(model.ainvoke("short")).content == "groq"


def test_users_own_keys_are_never_size_limited():
    own = Fake(reply="mine")
    model = FallbackChatModel(candidates=[Candidate("groq", "g", own, shared=False, max_request_tokens=10)],
                              own_keys=True)
    assert asyncio.run(model.ainvoke("word " * 500)).content == "mine"


def test_too_large_for_every_provider_says_so():
    model = FallbackChatModel(candidates=[Candidate("groq", "g", Fake(), max_request_tokens=10)])
    with pytest.raises(ModelsBusyError) as err:
        asyncio.run(model.ainvoke("word " * 500))
    assert "more text than the free models" in err.value.public_message


def test_request_tokens_counts_bound_tools():
    bound = SimpleNamespace(kwargs={"tools": [{"type": "function", "function": {"name": "x", "description": "d" * 400}}]})
    plain = request_tokens([HumanMessage(content="hello")])
    assert request_tokens([HumanMessage(content="hello")], bound) >= plain + 100


def test_groq_has_a_request_limit_by_default():
    assert request_limit("groq") == 7000
    assert request_limit("gemini") == 0
