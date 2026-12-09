"""Gemini embeddings: request shape, task types, normalisation, pacing, retries and config."""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import httpx
import pytest

from agentic_chatbot.components import embedding_loader
from agentic_chatbot.components.gemini_embeddings import (
    GeminiEmbeddingError,
    GeminiEmbeddings,
    RateLimiter,
    suggested_wait,
)
from agentic_chatbot.exception.exception import VectorStoreException


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    return httpx.Response(200, json={"embeddings": [{"values": [3.0, 4.0]} for _ in body["requests"]]})


def _embedder(handler, **kwargs) -> tuple[GeminiEmbeddings, FakeClock]:
    clock = FakeClock()
    limiter = kwargs.pop("limiter", None) or RateLimiter(kwargs.pop("per_minute", 100), clock=clock, sleep=clock.sleep)
    return GeminiEmbeddings("test-key", client=_client(handler), limiter=limiter, sleep=clock.sleep, **kwargs), clock


def test_documents_and_queries_use_their_task_types_and_768_dims():
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "key": request.headers.get("x-goog-api-key"),
                     "body": json.loads(request.content)})
        return _ok(request)

    emb, _ = _embedder(handler)
    emb.embed_documents(["alpha", "beta"])
    emb.embed_query("what is alpha?")

    assert seen[0]["url"].endswith("/models/gemini-embedding-001:batchEmbedContents")
    assert seen[0]["key"] == "test-key"  # header, never a ?key= in the URL (URLs end up in logs)
    assert "key=" not in seen[0]["url"]
    doc_req = seen[0]["body"]["requests"]
    assert [r["taskType"] for r in doc_req] == ["RETRIEVAL_DOCUMENT", "RETRIEVAL_DOCUMENT"]
    assert all(r["outputDimensionality"] == 768 and r["model"] == "models/gemini-embedding-001" for r in doc_req)
    assert seen[1]["body"]["requests"][0]["taskType"] == "RETRIEVAL_QUERY"


def test_vectors_are_normalised_and_full_size_sends_no_dimension():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok(request)

    emb, _ = _embedder(handler, dimensions=3072)
    vector = emb.embed_query("x")
    assert vector == pytest.approx([0.6, 0.8])
    assert math.isclose(sum(v * v for v in vector), 1.0)
    assert "outputDimensionality" not in bodies[0]["requests"][0]


def test_blank_passages_still_get_a_vector():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok(request)

    emb, _ = _embedder(handler)
    assert len(emb.embed_documents(["", "   "])) == 2
    assert all(r["content"]["parts"][0]["text"] == " " for r in bodies[0]["requests"])


def test_large_inputs_are_split_into_batches_of_at_most_100():
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(json.loads(request.content)["requests"]))
        return _ok(request)

    emb, _ = _embedder(handler, per_minute=1000)
    assert len(emb.embed_documents([f"t{i}" for i in range(250)])) == 250
    assert sizes == [100, 100, 50]


def test_rate_limiter_waits_for_the_window_instead_of_hitting_429():
    clock = FakeClock()
    limiter = RateLimiter(10, clock=clock, sleep=clock.sleep)
    assert limiter.acquire(6) == 0
    clock.now = 20.0
    assert limiter.acquire(4) == 0          # 10 in the window: still allowed
    waited = limiter.acquire(3)             # the first 6 (sent at t=0) must leave the window
    assert waited == pytest.approx(40.01)
    assert clock.now == pytest.approx(60.01)


def test_429_with_a_short_suggested_delay_is_retried():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "3"}, json={"error": {"message": "slow down"}})
        return _ok(request)

    emb, clock = _embedder(handler)
    assert emb.embed_query("x") == pytest.approx([0.6, 0.8])
    assert calls["n"] == 2 and 3.0 in clock.slept


def test_used_up_quota_fails_at_once_with_a_clear_message():
    calls = {"n": 0}
    quota = {"error": {"message": "Quota exceeded", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3600s"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, json=quota)

    emb, clock = _embedder(handler)
    with pytest.raises(GeminiEmbeddingError) as err:
        emb.embed_query("x")
    assert calls["n"] == 1 and not clock.slept   # no pointless hour-long wait
    assert err.value.status == 429 and "1,000 a day" in str(err.value)


def test_bad_key_is_reported_without_retrying():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": {"message": "API key not valid. Please pass a valid API key."}})

    emb, _ = _embedder(handler)
    with pytest.raises(GeminiEmbeddingError, match="GEMINI_API_KEY"):
        emb.embed_documents(["x"])
    assert calls["n"] == 1


def test_server_errors_are_retried_then_reported():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": {"message": "overloaded"}})

    emb, clock = _embedder(handler, max_retries=2)
    with pytest.raises(GeminiEmbeddingError, match="503"):
        emb.embed_query("x")
    assert calls["n"] == 3 and clock.slept == [2.0, 4.0]


def test_suggested_wait_reads_google_retry_info():
    resp = httpx.Response(429, json={"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}})
    assert suggested_wait(resp) == 37.0
    assert suggested_wait(httpx.Response(503, text="no json")) is None


# --- config ---------------------------------------------------------------------------------------

@pytest.fixture
def gemini_config(monkeypatch):
    cfg: dict = {"provider": "gemini", "gemini": {"api_key": "k", "model": "gemini-embedding-001", "dimensions": 768}}

    def fake_section(name: str) -> dict:
        return cfg if name == "embeddings" else {}

    monkeypatch.setattr(embedding_loader, "config_section", fake_section)
    embedding_loader.get_embeddings.cache_clear()
    yield cfg
    embedding_loader.get_embeddings.cache_clear()


def test_loader_builds_gemini_embeddings(gemini_config):
    emb = embedding_loader.get_embeddings()
    model = getattr(emb, "inner", emb)              # behind the embedding cache
    assert isinstance(model, GeminiEmbeddings) and model.dimensions == 768
    assert embedding_loader.embedding_signature() == "gemini:gemini-embedding-001:768"


def test_loader_needs_a_key(gemini_config):
    gemini_config["gemini"]["api_key"] = ""
    with pytest.raises(VectorStoreException, match="GEMINI_API_KEY"):
        embedding_loader.get_embeddings()


def test_loader_rejects_unsupported_sizes(gemini_config):
    gemini_config["gemini"]["dimensions"] = 1000
    with pytest.raises(VectorStoreException) as err:
        embedding_loader.gemini_dimensions()
    assert "768, 1536, 3072" in err.value.public_message


def test_dimension_mismatch_explains_how_to_reindex(gemini_config, monkeypatch):
    from agentic_chatbot.services import knowledge_base

    monkeypatch.setattr(knowledge_base, "embedding_provider", lambda: "gemini")
    hint = knowledge_base._embedding_hint(Exception("different vector dimensions 1024 and 768"), "fallback")
    assert "scripts/reindex.py" in hint
    passthrough = knowledge_base._embedding_hint(GeminiEmbeddingError("Gemini rejected ... GEMINI_API_KEY"), "x")
    assert passthrough.startswith("Gemini rejected")


# --- scripts/reindex.py helpers ---------------------------------------------------------------------

def _reindex_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reindex.py"
    spec = importlib.util.spec_from_file_location("reindex_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_reindex_skips_passages_already_moved():
    reindex = _reindex_module()
    assert reindex.plan(["d:0", "d:1", "d:2"], {"d:1"}) == ["d:0", "d:2"]
    assert reindex.batches([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]


def test_reindex_refuses_the_same_collection(monkeypatch, capsys):
    reindex = _reindex_module()
    from agentic_chatbot.core import settings as settings_mod

    class S:
        effective_vector_db_uri = "postgresql://x"

    def fake_settings() -> S:
        return S()

    fake_settings.cache_clear = lambda: None  # conftest clears the settings cache after each test
    monkeypatch.setattr(settings_mod, "get_settings", fake_settings)
    monkeypatch.setattr(settings_mod, "config_section", lambda name: {"collection": "chatbot_docs"})
    assert reindex.main(["--from-collection", "chatbot_docs"]) == 2
    assert "Set it to a new name" in capsys.readouterr().out
