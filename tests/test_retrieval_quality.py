"""Upload reliability (batches, progress, time limits, background jobs), query rewriting,
reranking, and the search/passage endpoints the eval harness uses."""

import asyncio
import sys
import time
import types

import pytest
from langchain_core.documents import Document
from langchain_core.messages import AIMessage, HumanMessage

LONG_TEXT = "\n\n".join(
    f"Section {i}. MuRAG retrieves images and text together; this paragraph is number {i} and talks about "
    f"topic {i % 5} in enough words to fill a chunk of reasonable size for the splitter to cut." * 3
    for i in range(30)
).encode()


def _reload_config():
    from agentic_chatbot.core.settings import reset_caches

    reset_caches()


def _upload(client, name="notes.md", body=b"# Notes\n\nPgvector stores embeddings in Postgres.\n"):
    res = client.post("/api/documents", files=[("files", (name, body, "text/markdown"))]).json()
    return res["results"][0]["document"]


class KeywordReranker:
    """Scores passages by how many query words they contain (stands in for flashrank)."""

    backend = "fake"

    def rerank(self, query, docs, top_k=4):
        words = {w.lower().strip("?.,") for w in query.split() if len(w) > 3}
        scored = sorted(docs, key=lambda d: sum(w in d.page_content.lower() for w in words), reverse=True)
        for d in scored:
            d.metadata["rerank_score"] = float(sum(w in d.page_content.lower() for w in words))
        return scored[:top_k]


# ── uploads ───────────────────────────────────────────────────────────────────

def test_ingest_embeds_in_batches_and_reports_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_SIZE", "4")
    _reload_config()
    from agentic_chatbot.components.vector_store_loader import get_vector_store
    from agentic_chatbot.services.knowledge_base import get_knowledge_base

    store = get_vector_store()
    calls = []
    original = store.add_documents
    monkeypatch.setattr(store, "add_documents", lambda docs, ids=None: calls.append(len(docs)) or original(docs, ids=ids))
    path = tmp_path / "paper.txt"
    path.write_bytes(LONG_TEXT)
    seen = []

    record = asyncio.run(get_knowledge_base().ingest_file(path, "paper.txt", len(LONG_TEXT),
                                                          progress=lambda s, d, t: seen.append((s, d, t))))
    total = record["chunks"]
    assert total > 8
    assert all(n <= 4 for n in calls) and sum(calls) == total
    embedding = [d for s, d, t in seen if s == "embedding"]
    assert embedding[0] == 0 and embedding[-1] == total and embedding == sorted(embedding)
    assert seen[0][0] == "parsing" and seen[-1] == ("saving", total, total)


def test_embedding_timeout_gives_clear_error_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_SIZE", "4")
    monkeypatch.setenv("EMBED_TIMEOUT_SECONDS", "1")
    _reload_config()
    from agentic_chatbot.components.embedding_runtime import EmbeddingTimeout
    from agentic_chatbot.components.vector_store_loader import get_vector_store
    from agentic_chatbot.services.knowledge_base import get_knowledge_base

    store = get_vector_store()
    original = store.add_documents
    batches, deleted = [], []

    def slow_second_batch(docs, ids=None):
        batches.append(ids)
        if len(batches) == 2:
            time.sleep(1.6)
        return original(docs, ids=ids)

    monkeypatch.setattr(store, "add_documents", slow_second_batch)
    monkeypatch.setattr(store, "delete", lambda ids: deleted.extend(ids))
    path = tmp_path / "paper.txt"
    path.write_bytes(LONG_TEXT)

    with pytest.raises(EmbeddingTimeout) as info:
        asyncio.run(get_knowledge_base().ingest_file(path, "paper.txt", len(LONG_TEXT)))
    assert "didn't answer within 1 s" in info.value.public_message
    # Both the finished batch and the one that timed out are removed again.
    assert deleted == batches[0] + batches[1]
    assert asyncio.run(get_knowledge_base().documents()) == []


def test_upload_jobs_report_progress_and_finish(client):
    res = client.post("/api/documents/jobs", files=[
        ("files", ("paper.txt", LONG_TEXT, "text/plain")),
        ("files", ("tool.exe", b"MZ", "application/octet-stream")),
    ])
    assert res.status_code == 200
    jobs = res.json()["jobs"]
    assert jobs[1]["status"] == "error" and "isn't supported" in jobs[1]["error"]
    job_id = jobs[0]["id"]
    assert jobs[0]["status"] in {"queued", "parsing", "embedding", "saving", "done"}

    deadline = time.time() + 20
    while time.time() < deadline:
        body = client.get("/api/documents/jobs", params={"ids": f"{job_id},nope"}).json()
        job = body["jobs"][0]
        if job["status"] in {"done", "error"}:
            break
        time.sleep(0.05)
    assert body["missing"] == ["nope"]
    assert job["status"] == "done" and job["percent"] == 100
    assert job["done"] == job["total"] == job["document"]["chunks"]
    assert [d["name"] for d in client.get("/api/documents").json()] == ["paper.txt"]


def test_upload_job_errors_are_reported(client, monkeypatch):
    from agentic_chatbot.exception.exception import VectorStoreException
    from agentic_chatbot.services import knowledge_base

    async def broken(*args, **kwargs):
        raise VectorStoreException("boom", public_message="Couldn't reach Ollama at http://x. Start Ollama.")

    monkeypatch.setattr(knowledge_base.KnowledgeBase, "_index", broken)
    job = client.post("/api/documents/jobs", files=[("files", ("a.md", b"# A\n\ntext", "text/markdown"))]).json()["jobs"][0]
    for _ in range(200):
        job = client.get("/api/documents/jobs", params={"ids": job["id"]}).json()["jobs"][0]
        if job["status"] == "error":
            break
        time.sleep(0.02)
    assert job["status"] == "error" and "Start Ollama" in job["error"]
    assert client.get("/api/documents").json() == []


def test_ollama_embeddings_client_builds_with_keep_alive(monkeypatch):
    """The real Ollama client (not the fake one the other tests use) accepts the configured settings."""
    monkeypatch.setenv("EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_KEEP_ALIVE", "30m")
    _reload_config()
    from agentic_chatbot.components.embedding_loader import get_embeddings

    get_embeddings.cache_clear()
    try:
        emb = get_embeddings()
        emb = getattr(emb, "inner", emb)  # the model behind the embedding cache
        assert emb.keep_alive == 1800 and emb.client_kwargs["timeout"] == 185.0
    finally:
        get_embeddings.cache_clear()


def test_keep_alive_durations():
    from agentic_chatbot.components.embedding_loader import keep_alive_seconds
    from agentic_chatbot.components.embedding_runtime import parse_duration

    assert keep_alive_seconds("30m") == 1800 and keep_alive_seconds("-1") == -1 and keep_alive_seconds(None) == 300

    assert parse_duration("30m") == 1800
    assert parse_duration("1h30m") == 5400
    assert parse_duration("90s") == 90
    assert parse_duration("300") == 300
    assert parse_duration("-1") is None
    assert parse_duration("0") == 0
    assert parse_duration(None) == 300


# ── query rewriting ───────────────────────────────────────────────────────────

def test_rewrite_only_for_follow_ups_and_falls_back(monkeypatch):
    from agentic_chatbot.services import query_rewriter
    from agentic_chatbot.services.query_rewriter import clean_query, rewrite_query

    first = [HumanMessage("What is MuRAG?")]
    assert asyncio.run(rewrite_query(first, "What is MuRAG?")) == "What is MuRAG?"

    follow = [HumanMessage("What is MuRAG?"), AIMessage("A multimodal RAG model."), HumanMessage("What are its limits?")]
    rewritten = asyncio.run(rewrite_query(follow, "What are its limits?"))
    assert "MuRAG" in rewritten  # the demo model resolves "its" from the earlier question
    assert asyncio.run(rewrite_query(follow, "What are its limits?", enabled=False)) == "What are its limits?"

    def broken(role="main"):
        raise RuntimeError("model down")

    monkeypatch.setattr(query_rewriter, "get_llm", broken)
    assert asyncio.run(rewrite_query(follow, "What are its limits?")) == "What are its limits?"

    assert clean_query('Search query: "limitations of MuRAG"\nBecause…', "x") == "limitations of MuRAG"
    assert clean_query("<think>hmm</think>\nMuRAG limits", "x") == "MuRAG limits"
    assert clean_query("", "fallback") == "fallback"
    assert clean_query("a" * 400, "fallback") == "fallback"


def test_search_endpoint_rewrites_follow_ups(client):
    doc = _upload(client)
    body = {
        "query": "How does it store them?",
        "history": [{"role": "user", "content": "Tell me about pgvector"}, {"role": "assistant", "content": "It is…"}],
    }
    res = client.post("/api/documents/search", json=body).json()
    assert res["rewritten"] is True and "pgvector" in res["search_query"]
    assert res["passages"][0]["doc_id"] == doc["id"] and "Pgvector" in res["passages"][0]["text"]
    assert res["passages"][0]["rank"] == 1

    off = client.post("/api/documents/search", json={**body, "rewrite": False}).json()
    assert off["rewritten"] is False and off["search_query"] == body["query"]


def test_rag_route_shows_rewritten_query_and_passage_ids(client, stream):
    _upload(client)
    first = stream({"message": "What does my notes document say about pgvector?"})
    cid = first[0]["conversation_id"]
    events = stream({"message": "What does the document say about it?", "conversation_id": cid})
    assert next(e for e in events if e["type"] == "route")["route"] == "rag"
    retrieval = [e["step"] for e in events if e["type"] == "step" and e["step"]["kind"] == "retrieval"]
    assert "Searched for:" in retrieval[-1]["detail"]
    sources = next(e for e in events if e["type"] == "sources")["items"]
    assert sources[0]["chunk"] == 0 and sources[0]["doc_id"]


# ── reranking ─────────────────────────────────────────────────────────────────

def test_search_reranks_candidates(client, monkeypatch):
    from agentic_chatbot.services import knowledge_base

    body = "\n\n".join(f"Paragraph {i} is about bananas and fruit bowls number {i}." * 12 for i in range(12))
    body += "\n\nThe reranker should surface this passage about pgvector indexes and HNSW search." * 3
    _upload(client, "mixed.md", body.encode())
    monkeypatch.setattr(knowledge_base, "get_reranker", lambda *a, **k: KeywordReranker())

    res = client.post("/api/documents/search", json={"query": "pgvector HNSW indexes", "rerank": True, "k": 3}).json()
    assert res["reranked"] is True and len(res["passages"]) == 3
    assert "pgvector" in res["passages"][0]["text"]
    assert res["passages"][0]["rerank_score"] >= res["passages"][1]["rerank_score"]

    plain = client.post("/api/documents/search", json={"query": "pgvector HNSW indexes", "rerank": False, "k": 3}).json()
    assert plain["reranked"] is False and all(p["rerank_score"] is None for p in plain["passages"])


def test_rerank_failure_keeps_vector_order(client, monkeypatch):
    from agentic_chatbot.services import knowledge_base

    class Broken:
        def rerank(self, *a, **k):
            raise RuntimeError("onnx exploded")

    _upload(client)
    monkeypatch.setattr(knowledge_base, "get_reranker", lambda *a, **k: Broken())
    res = client.post("/api/documents/search", json={"query": "pgvector", "rerank": True}).json()
    assert res["reranked"] is False and res["passages"]


def test_flashrank_backend_maps_scores(monkeypatch, tmp_path):
    from agentic_chatbot.components import reranker

    class FakeRanker:
        def __init__(self, model_name, cache_dir, log_level):
            self.model_name = model_name

        def rerank(self, request):
            return sorted(({"id": p["id"], "score": float(len(p["text"]))} for p in request.passages),
                          key=lambda r: r["score"], reverse=True)

    class FakeRequest:
        def __init__(self, query, passages):
            self.query, self.passages = query, passages

    monkeypatch.setitem(sys.modules, "flashrank", types.SimpleNamespace(Ranker=FakeRanker, RerankRequest=FakeRequest))
    r = reranker.FlashRankReranker("ms-marco-TinyBERT-L-2-v2")
    docs = [Document("short"), Document("a much longer passage"), Document("mid size")]
    out = r.rerank("q", docs, top_k=2)
    assert [d.page_content for d in out] == ["a much longer passage", "mid size"]
    assert out[0].metadata["rerank_score"] == float(len("a much longer passage"))


def test_rerank_settings_and_missing_package(monkeypatch):
    from agentic_chatbot.components import reranker

    monkeypatch.setenv("RAG_RERANK", "true")
    monkeypatch.setenv("RAG_RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")  # left over from the old config
    _reload_config()
    cfg = reranker.rerank_settings()
    assert cfg == {"enabled": True, "backend": "flashrank", "model": "ms-marco-MiniLM-L-12-v2"}

    monkeypatch.setitem(sys.modules, "flashrank", None)  # import fails
    reranker.reset_reranker()
    assert reranker.get_reranker() is None


def test_merge_interleaves_and_dedupes():
    from agentic_chatbot.services.knowledge_base import _merge

    def d(i):
        return Document(f"p{i}", metadata={"doc_id": "a", "chunk": i})

    merged = _merge([[d(1), d(2), d(3)], [d(2), d(4)]])
    assert [m.metadata["chunk"] for m in merged] == [1, 2, 4, 3]  # row by row: 1, 2 | (2), 4 | 3


# ── passages ──────────────────────────────────────────────────────────────────

def test_passage_endpoint(client):
    doc = _upload(client)
    res = client.get(f"/api/documents/{doc['id']}/passages/0")
    assert res.status_code == 200 and "Pgvector" in res.json()["text"]
    assert client.get(f"/api/documents/{doc['id']}/passages/99").status_code == 404
    assert client.get("/api/documents/nope/passages/0").status_code == 404


def test_meta_reports_retrieval_settings(client):
    kb = client.get("/api/meta").json()["knowledge_base"]
    assert kb["rerank"]["enabled"] is False and kb["rerank"]["backend"] == "flashrank"
    assert kb["rewrite_query"] is True and kb["embeddings"]["warm"] is True
