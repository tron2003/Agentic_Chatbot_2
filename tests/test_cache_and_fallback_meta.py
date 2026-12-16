"""What a turn records about its model calls (16 Dec): the prompt tokens the provider served from its prompt
cache, and why each provider in the fallback chain didn't answer. Both reach the message metadata, so
scripts/measure.py can report them against the live site without the server's logs."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from agentic_chatbot.components import llm_loader
from agentic_chatbot.services.quotas import UsageCounter
from tests.test_phase1 import Fake, HTTPErr, _clean_chain_state, chain  # noqa: F401 - the fixture resets breakers

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def _result(input_tokens: int, cached: int, output: int) -> LLMResult:
    msg = AIMessage(content="ok", usage_metadata={
        "input_tokens": input_tokens, "output_tokens": output, "total_tokens": input_tokens + output,
        "input_token_details": {"cache_read": cached}})
    return LLMResult(generations=[[ChatGeneration(message=msg)]])


def test_usage_counter_adds_up_cached_prompt_tokens():
    counter = UsageCounter()

    async def run():
        await counter.on_llm_end(_result(1000, 0, 50), run_id=uuid4())     # the router: first call, cold cache
        await counter.on_llm_end(_result(3000, 2048, 200), run_id=uuid4())  # the answer: system prompt cached

    asyncio.run(run())
    assert counter.tokens == 4250
    assert counter.summary() == {"calls": 2, "input_tokens": 4000, "cached_tokens": 2048, "output_tokens": 250,
                                 "cache_hit_rate": 0.512}


def test_usage_counter_has_no_summary_when_nothing_was_reported():
    counter = UsageCounter()
    asyncio.run(counter.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content="hi"))]]),
                                   run_id=uuid4()))
    assert counter.summary() is None and counter.tokens > 0  # estimated from characters, as before


def test_streams_ask_groq_and_openrouter_for_usage():
    groq = llm_loader.build_llm("groq", "openai/gpt-oss-120b", "main", api_key="gsk_test")
    gemini = llm_loader.build_llm("gemini", "gemini-2.5-flash", "main", api_key="test")
    assert groq.stream_usage is True
    assert not gemini.stream_usage  # Gemini's OpenAI endpoint isn't asked: it has no prompt-cache field there


def test_a_fallback_says_why_the_chosen_provider_didnt_answer():
    model = chain(Fake(errors=[HTTPErr(429, "rate limit")]), Fake(reply="from the second"))
    message = asyncio.run(model.ainvoke("hi"))
    meta = message.response_metadata
    assert meta["fallback_from"] == ["p1"]
    assert meta["fallback_why"] == ["p1: rate_limit"]


def test_measure_reads_the_cache_and_the_fallback_reason():
    from live_session import read_turn

    def sse(*events):
        return [f"data: {json.dumps(e)}" for e in events]

    ticks = iter([0.5, 2.0])
    turn = read_turn(sse({"type": "token", "text": "Hi"},
                         {"type": "done", "message": {"metadata": {
                             "route": "chat", "served_provider": "gemini", "fallback_from": ["groq"],
                             "fallback_why": ["groq: rate_limit"],
                             "usage": {"input_tokens": 4000, "cached_tokens": 2048}}}}),
                     0.0, clock=lambda: next(ticks))
    assert turn.answered_by == "gemini (after groq: rate_limit)"
    assert (turn.input_tokens, turn.cached_tokens) == (4000, 2048)
