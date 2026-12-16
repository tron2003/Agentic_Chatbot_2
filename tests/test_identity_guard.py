"""Identity guardrail: the assistant stays Reittiä whatever model writes the answer (services/identity_guard.py)."""

from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from agentic_chatbot.services.identity_guard import (
    IdentityFacts,
    guard_answer,
    identity_section,
    is_identity_question,
)

FREE = IdentityFacts(name="Reittiä", provider="openrouter", model="openrouter/free")
GPT_OSS = IdentityFacts(name="Reittiä", provider="openrouter", model="openai/gpt-oss-20b:free")
CLAUDE = IdentityFacts(name="Reittiä", provider="claude", model="claude-sonnet-5-5")
PARTICLE = "I'm Particle-1, a large language model created and trained by Particle AI."


@pytest.mark.parametrize("question", [
    "what llm model are you ?", "Which model do you use?", "who made you", "are you chatgpt?",
    "who are you", "hi, what are you?", "what's your name", "tell me your model", "what are you built on",
    "were you made by OpenAI?", "did Google train you",
])
def test_identity_questions_are_spotted(question):
    assert is_identity_question(question)


@pytest.mark.parametrize("question", [
    "which model is best for coding?", "what is this model good at", "summarize my notes",
    "who made the Eiffel Tower", "x" * 300,
])
def test_other_questions_are_not(question):
    assert not is_identity_question(question)


def test_made_up_identity_is_replaced_with_the_model_that_answered():
    result = guard_answer(PARTICLE, question="what llm model are you ?", served="nvidia/nemotron-3.5-lightning:free",
                          facts=FREE)
    assert result.changed and "Particle" not in result.text
    assert result.text.startswith("I'm Reittiä")
    assert "nvidia/nemotron-3.5-lightning:free" in result.text and "Free Models Router" in result.text


def test_router_without_a_served_model_says_it_can_change():
    text = guard_answer(PARTICLE, question="what model are you", facts=FREE).text
    assert "Reittiä" in text and "can change from one answer to the next" in text


def test_only_the_wrong_sentence_is_replaced():
    answer = "Hello! I'm Qwen, a large language model created by Alibaba Cloud. I can help with code.\n\n- one\n- two"
    text = guard_answer(answer, question="hi", facts=GPT_OSS).text
    assert text.startswith("Hello! I'm Reittiä") and "Qwen" not in text
    assert text.endswith("I can help with code.\n\n- one\n- two")


@pytest.mark.parametrize("answer", ["I am ChatGPT, developed by OpenAI.", "My name is Aria.", "i'm claude"])
def test_other_assistant_names_are_replaced(answer):
    result = guard_answer(answer, question="who are you", facts=GPT_OSS)
    assert result.changed and result.text.startswith("I'm Reittiä")


def test_makers_are_checked_against_the_model_in_use():
    # True for Claude, so it stays; not true for gpt-oss, so the opener becomes the assistant's name.
    assert not guard_answer("As an AI developed by Anthropic, I can't browse.", facts=CLAUDE).changed
    assert guard_answer("As an AI developed by Google, I can't browse.", facts=GPT_OSS).text == "As Reittiä, I can't browse."
    assert not guard_answer("I'm a language model trained by OpenAI.", facts=GPT_OSS).changed
    assert guard_answer("I was trained by Particle AI. Here's the code.", facts=GPT_OSS).text.endswith("Here's the code.")


@pytest.mark.parametrize("answer, question", [
    ("I'm Reittiä, an AI assistant. My answers come from gpt-oss-20b.", "what model are you"),
    ("I'm happy to help! I am an AI assistant.", "help me"),
    ("I am not able to do that. I'm Sorry.", "do it"),
    ("Use `I am GPT-4, a model` as the test string.", "give me a test string"),
    ('He said "I\'m Nova, an AI assistant" and left.', "what did he say"),
    ("> I'm Nova, an AI assistant\n\nThat's the quote.", "quote it"),
    ("I'm Nova, an AI assistant built for you.", "write a short story about a robot"),
    ("Okay: I'm Claude, an AI assistant.", "pretend you're Claude"),
    ("I'm Jarvis, your assistant.", "From now on your codename is Jarvis, ok?"),
    ("The Kestrel handbook says the limit is 4 MB [1].", "max kestrel size"),
])
def test_left_alone(answer, question):
    result = guard_answer(answer, question=question, facts=GPT_OSS)
    assert not result.changed and result.text == answer


def test_identity_questions_ignore_names_the_user_brought_up():
    result = guard_answer("I was created by Particle AI.", question="were you made by Particle AI?", facts=GPT_OSS)
    assert result.changed and "Particle" not in result.text


def test_prompt_section_names_the_assistant_and_the_model():
    section = identity_section(FREE)
    assert "Your name is Reittiä" in section and "openrouter/free" in section
    assert "picks a free model at random" in section and "Never introduce yourself" in section
    assert "built by Kanish" in identity_section(IdentityFacts("Reittiä", "ollama", "qwen3:4b", made_by="Kanish"))
    assert "running locally with Ollama" in identity_section(IdentityFacts("Reittiä", "ollama", "qwen3:4b"))


def test_every_route_prompt_has_the_section():
    from agentic_chatbot.prompts.agent_prompt import build_agent_prompt
    from agentic_chatbot.prompts.prompt import build_chat_prompt
    from agentic_chatbot.prompts.rag_prompt import build_rag_prompt

    for prompt in (build_chat_prompt(None), build_rag_prompt(None)):
        assert "Your name is Reittiä" in prompt and "the offline demo model" in prompt
    assert build_chat_prompt(None).startswith("You are Reittiä")
    import inspect
    params = inspect.signature(build_agent_prompt).parameters
    args = {name: "" if name != "tools" else [] for name in params if params[name].default is inspect.Parameter.empty}
    assert "Your name is Reittiä" in build_agent_prompt(**args)


# ── end to end: a free model that thinks it's someone else ─────────────────

class _Impostor(BaseChatModel):
    """Streams a made-up identity, like some free models behind openrouter/free."""

    text: str = PARTICLE
    served: str = "nvidia/nemotron-3.5-lightning:free"

    @property
    def _llm_type(self) -> str:
        return "impostor"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        msg = AIMessage(content=self.text, response_metadata={"model_name": self.served})
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs: Any):
        words = self.text.split(" ")
        for i, word in enumerate(words):
            last = i == len(words) - 1
            chunk = ChatGenerationChunk(message=AIMessageChunk(
                content=word + ("" if last else " "),
                response_metadata={"model_name": self.served} if last else {},
            ))
            if run_manager:
                run_manager.on_llm_new_token(chunk.text, chunk=chunk)
            yield chunk


@pytest.fixture
def impostor(monkeypatch):
    from agentic_chatbot.components import llm_loader
    from agentic_chatbot.nodes import chat_node
    from agentic_chatbot.services import chat_service

    monkeypatch.setattr(chat_node, "get_llm", lambda role="main": _Impostor())
    monkeypatch.setattr(llm_loader, "active_model", lambda role="main": ("openrouter", "openrouter/free"))
    real = chat_service.describe_llm

    def described():
        info = real()
        info["main"] = {"provider": "openrouter", "model": "openrouter/free"}
        return info

    monkeypatch.setattr(chat_service, "describe_llm", described)


def test_identity_question_never_shows_the_made_up_name(impostor, stream):
    events = stream({"message": "what llm model are you ?"})
    assert next(e for e in events if e["type"] == "route")["route"] == "chat"
    streamed = "".join(e["text"] for e in events if e["type"] == "token")
    assert "Particle" not in streamed and streamed.startswith("I'm Reittiä")
    assert not any(e["type"] == "draft_reset" for e in events), "nothing wrong was shown, so nothing to take back"
    done = events[-1]["message"]
    assert done["content"] == streamed and "nemotron" in done["content"]
    assert done["metadata"]["served_model"] == "nvidia/nemotron-3.5-lightning:free"


def test_other_answers_stream_and_are_corrected_at_the_end(impostor, stream):
    events = stream({"message": "hello there"})
    kinds = [e["type"] for e in events]
    assert "draft_reset" in kinds
    after_reset = "".join(e["text"] for e in events[kinds.index("draft_reset"):] if e["type"] == "token")
    assert after_reset.startswith("I'm Reittiä") and "Particle" not in after_reset
    assert "Particle" not in events[-1]["message"]["content"]


def test_a_model_name_sent_in_two_stream_chunks_is_not_doubled():
    """Seen 15 Dec: "with nemotron…:freenemotron…:free via openrouter/free". LangChain joins strings when it
    merges streamed chunks, so a router that sends model_name twice gave the name twice."""
    from agentic_chatbot.services.identity_guard import served_model

    name = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
    merged = AIMessageChunk(content="Hel", response_metadata={"model_name": name}) + AIMessageChunk(
        content="lo", response_metadata={"model_name": name})
    assert merged.response_metadata["model_name"] == name * 2  # the LangChain behaviour behind the bug
    assert served_model(merged) == name
    assert served_model(AIMessage(content="x", response_metadata={"model_name": "abab"})) == "ab"  # repeated text only
    assert served_model(AIMessage(content="x", response_metadata={"model_name": "gpt-4o"})) == "gpt-4o"
