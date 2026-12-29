"""Each word of an answer is reported once, also when the model has tools (components/resilient_llm.py)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda

from agentic_chatbot.components.resilient_llm import Candidate, FallbackChatModel

WORDS = ["one ", "two ", "three"]
TOOL = {"type": "function", "function": {"name": "search", "parameters": {}}}


class _Provider(BaseChatModel):
    """Like ChatOpenAI: ``bind_tools`` wraps the model in a RunnableBinding."""

    got: list[Any] = []

    @property
    def _llm_type(self) -> str:
        return "provider"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.got.append(kwargs.get("tools"))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="".join(WORDS)))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.got.append(kwargs.get("tools"))
        for word in WORDS:
            chunk = ChatGenerationChunk(message=AIMessageChunk(content=word))
            if run_manager:
                await run_manager.on_llm_new_token(word, chunk=chunk)
            yield chunk


class _Screen(AsyncCallbackHandler):
    def __init__(self) -> None:
        self.calls, self.words = 0, []

    async def on_chat_model_start(self, *args, **kwargs) -> None:
        self.calls += 1

    async def on_llm_new_token(self, token, **kwargs) -> None:
        if token:  # the last chunk of a stream is empty
            self.words.append(token)


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_a_turn_reports_each_word_and_each_call_once(tools, stream):
    provider, screen = _Provider(got=[]), _Screen()
    model = FallbackChatModel(candidates=[Candidate("p", "m", provider)])
    model = model.bind_tools([TOOL]) if tools else model

    async def node(question):  # as in a graph node: the turn's callbacks live in a context variable
        if stream:
            return "".join([chunk.content async for chunk in model.astream([HumanMessage(content=question)])])
        return (await model.ainvoke([HumanMessage(content=question)])).content

    answer = asyncio.run(RunnableLambda(node).ainvoke("hi", config={"callbacks": [screen]}))
    assert answer == "".join(WORDS)
    assert screen.calls == 1
    assert screen.words == (WORDS if stream else [])
    assert provider.got == [[TOOL] if tools else None], "the tools still reach the provider"


def test_deep_research_streams_each_word_once(stream, monkeypatch):
    from agentic_chatbot.nodes import agent_node

    monkeypatch.setattr(agent_node, "get_llm", lambda role="main": FallbackChatModel(candidates=[Candidate("p", "m", _Provider(got=[]))]))
    events = stream({"message": "what is 17 * 23?"})
    assert next(e for e in events if e["type"] == "route")["route"] == "agent"
    assert "".join(e["text"] for e in events if e["type"] == "token") == events[-1]["message"]["content"] == "one two three"
