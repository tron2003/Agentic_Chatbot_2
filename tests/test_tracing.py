"""LangSmith tracing (core/tracing.py): off by default, one trace per turn when on, nothing secret sent.

No test talks to LangSmith: a recording callback stands in for the tracer, and the client's privacy hooks
are called directly.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
from langchain_core.callbacks import BaseCallbackHandler

from agentic_chatbot.core import tracing
from agentic_chatbot.core.settings import reset_caches


class Recorder(BaseCallbackHandler):
    """Sees what LangChainTracer would see: every chain (graph, node) and model run of the turn."""

    def __init__(self) -> None:
        self.chains: list[dict[str, Any]] = []
        self.models: list[dict[str, Any]] = []

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, tags=None, metadata=None, **kw):
        self.chains.append({"run_id": run_id, "parent": parent_run_id, "tags": tags or [],
                            "metadata": metadata or {}, "name": kw.get("name")})

    def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, metadata=None, **kw):
        self.models.append({"run_id": run_id, "parent": parent_run_id, "metadata": metadata or {}})

    @property
    def roots(self) -> list[dict[str, Any]]:
        return [c for c in self.chains if c["parent"] is None]


@pytest.fixture
def tracing_on(monkeypatch):
    monkeypatch.setenv("TRACING", "langsmith")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2_pt_" + "a" * 32)
    monkeypatch.setenv("TRACE_SAMPLE_RATE", "1")
    reset_caches()
    recorders: list[Recorder] = []

    def make() -> Recorder:
        recorders.append(Recorder())
        return recorders[-1]

    monkeypatch.setattr(tracing, "make_tracer", make)
    return recorders


# ── switching on ──────────────────────────────────────────────────────────────

def test_off_by_default():
    assert not tracing.enabled()
    assert tracing.start_turn(conversation_id="c_1") is None
    assert tracing.describe() == {"enabled": False, "provider": None, "project": None, "sample_rate": None,
                                  "hide_content": None}


def test_langsmith_tracing_env_var_alone_does_not_switch_it_on(monkeypatch):
    """LANGSMITH_TRACING would trace evals and scripts too; only our own TRACING switch counts."""
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2_pt_" + "a" * 32)
    reset_caches()
    assert tracing.start_turn(conversation_id="c_1") is None


def test_on_without_a_key_stays_off(monkeypatch, caplog):
    monkeypatch.setenv("TRACING", "langsmith")
    reset_caches()
    with caplog.at_level("WARNING"):
        assert tracing.start_turn(conversation_id="c_1") is None
    assert "LANGSMITH_API_KEY" in caplog.text


@pytest.mark.parametrize(("rate", "roll", "traced"), [
    ("1", 0.99, True), ("0", 0.0, False), ("0.25", 0.10, True), ("0.25", 0.30, False), ("7", 0.99, True),
    ("-1", 0.0, False),
])
def test_sampling(tracing_on, monkeypatch, rate, roll, traced):
    monkeypatch.setenv("TRACE_SAMPLE_RATE", rate)
    reset_caches()
    monkeypatch.setattr(tracing.random, "random", lambda: roll)
    assert (tracing.start_turn(conversation_id="c_1") is not None) is traced


def test_a_broken_tracer_never_stops_the_turn(tracing_on, monkeypatch):
    def boom():
        raise RuntimeError("langsmith import failed")

    monkeypatch.setattr(tracing, "make_tracer", boom)
    assert tracing.start_turn(conversation_id="c_1") is None


# ── what a trace carries ──────────────────────────────────────────────────────

def test_turn_trace_metadata_and_tags(tracing_on, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "e38ef86abcdef")
    trace = tracing.start_turn(conversation_id="c_abc", source="web", mode="deep_research", user_id="usr_123",
                               resumed=True)
    assert trace is not None
    uuid.UUID(trace.run_id)
    assert trace.run_name == "chat_turn"
    assert {"reittia", "env:development", "source:web", "mode:deep_research", "resumed"} <= set(trace.tags)
    meta = trace.metadata
    assert meta["thread_id"] == "c_abc"  # LangSmith groups a conversation's turns by thread_id
    assert meta["user_ref"] == tracing.user_ref("usr_123") != "usr_123"
    assert "usr_123" not in str(meta)
    assert meta["commit"] == "e38ef86"
    assert meta["provider"] == "demo"
    assert meta["app_version"]


def test_user_ref_is_stable_and_one_way():
    assert tracing.user_ref("usr_1") == tracing.user_ref("usr_1")
    assert tracing.user_ref("usr_1") != tracing.user_ref("usr_2")
    assert tracing.user_ref("usr_1").startswith("u_") and "usr_1" not in tracing.user_ref("usr_1")
    assert tracing.user_ref(None) == "anonymous"


def test_apply_keeps_existing_callbacks_and_sets_the_run_id(tracing_on):
    trace = tracing.start_turn(conversation_id="c_1")
    usage = object()
    config = trace.apply({"configurable": {"thread_id": "c_1"}, "callbacks": [usage]})
    assert config["callbacks"][0] is usage and config["callbacks"][1] is tracing_on[0]
    assert config["run_id"] == uuid.UUID(trace.run_id)
    assert config["run_name"] == "chat_turn"
    assert config["metadata"]["thread_id"] == "c_1"


# ── redaction ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("text", "gone", "kept"), [
    ("my key is sk-or-v1-" + "a1b2" * 10, "sk-or-v1-", "[key removed]"),
    ("groq gsk_" + "Z" * 40 + " ok", "gsk_", "[key removed]"),
    ("google AIza" + "x" * 35, "AIza", "[key removed]"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdefghijklmnop", "eyJhbGci", "Bearer"),
    ("DB_URI=postgresql://chatbot:hunter2secret@ep-1.neon.tech/db", "hunter2secret", "postgresql://chatbot:[removed]@"),
    ("mail me at kanish.dev@example.com please", "kanish.dev@example.com", "[email]"),
    ("card 4111 1111 1111 1111 exp 12/29", "4111 1111", "[number removed]"),
])
def test_redact_text(text, gone, kept):
    out = tracing.redact(text)
    assert gone not in out
    assert kept in out


def test_redact_keeps_ordinary_text_numbers_and_dates():
    text = "Revenue grew 12% in Q3 2026 to 1,250,000 on 2026-12-11; call 555-0100."
    assert tracing.redact(text) == text


def test_redact_walks_nested_values_and_secret_keys():
    value = {"messages": [[{"kwargs": {"content": "reach me at a@b.io"}}]],
             "headers": {"api_key": "short", "x-session_token": "abc", "authorization": "x"},
             "usage": {"input_tokens": 120, "output_tokens": 40}, "ok": True}
    out = tracing.redact(value)
    assert out["messages"][0][0]["kwargs"]["content"] == "reach me at [email]"
    assert out["headers"] == {"api_key": "[removed]", "x-session_token": "[removed]", "authorization": "[removed]"}
    assert out["usage"] == {"input_tokens": 120, "output_tokens": 40}
    assert out["ok"] is True


def test_hide_content_keeps_structure_tokens_and_models():
    value = {"messages": [[{"type": "human", "content": "my secret plan"}]],
             "generations": [[{"text": "the answer", "message": {"kwargs": {
                 "content": "the answer", "response_metadata": {"model_name": "openai/gpt-oss-120b",
                                                                "served_by": "groq"},
                 "usage_metadata": {"input_tokens": 10, "output_tokens": 3}}}}]]}
    out = tracing.redact(value, hide=True)
    assert "secret plan" not in str(out) and "the answer" not in str(out)
    assert out["messages"][0][0] == {"type": "human", "content": "[14 characters hidden]"}
    msg = out["generations"][0][0]["message"]["kwargs"]
    assert msg["response_metadata"] == {"model_name": "openai/gpt-oss-120b", "served_by": "groq"}
    assert msg["usage_metadata"] == {"input_tokens": 10, "output_tokens": 3}


def test_redact_handles_message_objects_and_deep_nesting():
    from langchain_core.messages import HumanMessage

    assert "[email]" in str(tracing.redact([HumanMessage(content="x@y.com")]))
    deep: Any = "x@y.com"
    for _ in range(60):
        deep = [deep]
    assert "x@y.com" not in str(tracing.redact(deep))


def test_client_privacy_hooks(tracing_on, monkeypatch):
    """The LangSmith client gets hooks that redact inputs, outputs and metadata before sending."""
    import langsmith

    made: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **kwargs):
            made.append(kwargs)

    monkeypatch.setattr(langsmith, "Client", FakeClient)
    client = tracing.get_client()
    assert tracing.get_client() is client  # one client per settings
    kw = made[0]
    assert kw["api_key"].startswith("lsv2_pt_") and "api_url" not in kw
    assert kw["hide_inputs"]({"q": "a@b.io"}) == {"q": "[email]"}
    assert kw["hide_outputs"]({"text": "sk-" + "x" * 30}) == {"text": "[key removed]"}
    assert kw["hide_metadata"]({"user_id": "usr_9", "thread_id": "c_1"}) == {
        "user_id": tracing.user_ref("usr_9"), "thread_id": "c_1"}

    monkeypatch.setenv("TRACE_HIDE_CONTENT", "true")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://eu.api.smith.langchain.com")
    reset_caches()
    tracing.get_client()
    assert made[1]["api_url"] == "https://eu.api.smith.langchain.com"
    assert made[1]["hide_inputs"]({"q": "hello"}) == {"q": "[5 characters hidden]"}


def test_hidden_content_also_drops_the_first_streamed_token(monkeypatch):
    from langchain_core.tracers.langchain import LangChainTracer

    seen: list[Any] = []
    monkeypatch.setattr(LangChainTracer, "_llm_run_with_token_event",
                        lambda self, token, run_id, chunk=None, parent_run_id=None: seen.append(token))
    tracer = tracing._tracer_class()(project_name="t", client=object())
    tracer._llm_run_with_token_event("Hello", uuid.uuid4())
    tracer.hide_tokens = True
    tracer._llm_run_with_token_event("secret", uuid.uuid4())
    assert seen == ["Hello", ""]


# ── a real turn ───────────────────────────────────────────────────────────────

def test_a_chat_turn_is_one_trace(tracing_on, stream):
    events = stream({"message": "hello there"})
    done = next(e for e in events if e["type"] == "done")
    trace_id = done["message"]["metadata"]["trace_id"]

    [recorder] = tracing_on
    [root] = recorder.roots  # the whole LangGraph run under one root
    assert str(root["run_id"]) == trace_id
    assert root["name"] == "chat_turn"
    conversation_id = next(e for e in events if e["type"] == "meta")["conversation_id"]
    assert root["metadata"]["thread_id"] == conversation_id
    assert "source:web" in root["tags"]
    names = {c["name"] for c in recorder.chains}
    assert {"recall", "router"} <= names  # nodes are children of the turn
    assert recorder.models, "model calls should be inside the trace"
    assert all(m["parent"] is not None for m in recorder.models)


def test_langsmith_down_costs_traces_not_answers(monkeypatch, stream, caplog):
    """The real tracer and LangSmith client with the network down: the turn still answers normally."""
    import langsmith
    import requests

    class DeadNetwork(requests.Session):  # every request fails at once: no retries left running after the test
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("LangSmith is down")

    class OfflineClient(langsmith.Client):
        def __init__(self, **kwargs):
            super().__init__(session=DeadNetwork(), **kwargs)

    monkeypatch.setattr(langsmith, "Client", OfflineClient)
    monkeypatch.setenv("TRACING", "langsmith")
    monkeypatch.setenv("LANGSMITH_API_KEY", "lsv2_pt_" + "a" * 32)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "http://127.0.0.1:9")
    reset_caches()
    events = stream({"message": "hello there"})
    assert not [e for e in events if e["type"] == "error"]
    done = next(e for e in events if e["type"] == "done")
    assert done["message"]["content"].strip()
    assert done["message"]["metadata"]["trace_id"]
    started = time.monotonic()
    with caplog.at_level("WARNING", logger="agentic_chatbot.core.tracing"):
        tracing.flush(timeout=3)  # what shutdown does: bounded, then the background thread stops
    assert time.monotonic() - started < 6
    assert "answers are unaffected" in caplog.text or "unsent" in caplog.text  # a warning, never a crash


def test_untraced_turns_store_no_trace_id(stream):
    events = stream({"message": "hello there"})
    done = next(e for e in events if e["type"] == "done")
    assert "trace_id" not in done["message"]["metadata"]


def test_openai_compatible_stateless_calls_are_traced(tracing_on, tmp_path, monkeypatch):
    """A call without a session (no ``user``) runs on a throwaway thread: still one trace."""
    from fastapi.testclient import TestClient

    from agentic_chatbot.api.app import create_app
    from tests.test_integrations import write_config

    write_config(tmp_path, monkeypatch, {"openai_api": {"enabled": True, "model_name": "junction"}})
    with TestClient(create_app()) as c:
        res = c.post("/v1/chat/completions", json={"model": "junction", "messages": [
            {"role": "user", "content": "hi"}]})
    assert res.status_code == 200, res.text
    [recorder] = tracing_on
    [root] = recorder.roots
    assert "source:openai_api" in root["tags"]
    assert root["metadata"]["thread_id"].startswith("oai_tmp_")


def test_meta_and_health_report_tracing(tracing_on, client):
    from agentic_chatbot.core.healthcheck import check_tracing

    assert client.get("/api/meta").json()["tracing"] == {
        "enabled": True, "provider": "langsmith", "project": "reittia", "sample_rate": 1.0, "hide_content": False}
    check = check_tracing(False)
    assert check.status == "ok" and "reittia" in check.detail and "100%" in check.detail


def test_health_check_when_off_or_without_key(monkeypatch):
    from agentic_chatbot.core.healthcheck import check_tracing

    assert check_tracing(False).status == "off"
    monkeypatch.setenv("TRACING", "langsmith")
    reset_caches()
    assert check_tracing(False).status == "warn"


@pytest.mark.parametrize(("error", "status", "words"), [
    (None, "ok", "key accepted"),
    ("Failed to GET /projects: 403 Client Error: Forbidden", "ok", "write-only"),  # a Tracing Only key
    ("Failed to GET /projects: 401 Client Error: Unauthorized", "warn", "401"),
])
def test_deep_health_check_accepts_a_tracing_only_key(tracing_on, monkeypatch, error, status, words):
    from agentic_chatbot.core.healthcheck import check_tracing

    class FakeClient:
        def list_projects(self, limit=1):
            if error:
                raise RuntimeError(error)
            return iter([])

    monkeypatch.setattr(tracing, "get_client", FakeClient)
    check = check_tracing(True)
    assert check.status == status and words in check.detail


def test_flush_without_clients_is_a_no_op():
    tracing.flush(timeout=0.1)
