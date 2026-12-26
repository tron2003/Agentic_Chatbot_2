"""Alembic migrations (core/migrate.py) and HNSW search (services/vector_index.py).

The SQL-shape tests run anywhere; the rest need a throwaway Postgres with pgvector (TEST_DB_URI), as in CI."""

from __future__ import annotations

import os
import time
import uuid

import pytest
from langchain_core.embeddings import DeterministicFakeEmbedding

from agentic_chatbot.core import migrate
from agentic_chatbot.services import vector_index

TEST_DB_URI = os.environ.get("TEST_DB_URI", "")
needs_pg = pytest.mark.skipif(not TEST_DB_URI, reason="set TEST_DB_URI to a throwaway Postgres database")
CID = "5b4a1b55-6f0e-4c1e-9a7e-0f6a3f1d2c3b"


# ── anywhere ───────────────────────────────────────────────────────────────

def test_migrations_form_one_line_ending_at_head():
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory(str(migrate.SCRIPTS))
    assert scripts.get_heads() == [migrate.head()], "one head: no branches to merge"
    assert [r.revision for r in scripts.walk_revisions()][::-1][:2] == ["0001", "0002"]


def test_index_and_search_sql_use_the_same_expression_and_a_literal_collection():
    index = vector_index.index_sql(CID, 768)
    search = vector_index.search_sql(CID, 768, filtered=True)
    expression = "(embedding::vector(768))"
    assert expression in index and f"ORDER BY {expression} <=>" in search, "the index serves the ORDER BY"
    assert f"collection_id = '{CID}'" in index and f"collection_id = '{CID}'" in search, \
        "the partial index's condition is in the query as a literal, not a parameter"
    assert "CONCURRENTLY" in index and "vector_cosine_ops" in index
    assert "= ANY(:doc_ids)" in search and "= ANY" not in vector_index.search_sql(CID, 768, filtered=False)


def test_only_uuids_reach_the_sql():
    with pytest.raises(ValueError):
        vector_index.index_sql("x'; DROP TABLE chatbot_users; --", 768)


def test_in_memory_store_and_switched_off_use_the_store_itself(monkeypatch):
    class Memory:
        pass

    store = Memory()
    assert vector_index.searcher(store) is store
    monkeypatch.setattr(vector_index, "settings", lambda: {"enabled": False})

    class Pg:
        collection_name = "x"

    pg = Pg()
    assert vector_index.searcher(pg) is pg


# ── real Postgres ──────────────────────────────────────────────────────────

@pytest.fixture
def pg_store():
    from langchain_core.documents import Document
    from langchain_postgres import PGVector

    from agentic_chatbot.core.settings import sqlalchemy_uri

    migrate.upgrade(TEST_DB_URI)
    name = f"test_hnsw_{uuid.uuid4().hex[:8]}"
    store = PGVector(embeddings=DeterministicFakeEmbedding(size=32), collection_name=name,
                     connection=sqlalchemy_uri(TEST_DB_URI), use_jsonb=True)
    docs = [Document(page_content=f"passage {i} about topic {i % 7}", metadata={"doc_id": f"d{i % 10}", "chunk": i})
            for i in range(300)]
    store.add_documents(docs, ids=[f"c{i}" for i in range(300)])
    vector_index.forget()
    yield store
    vector_index.forget()
    store.delete_collection()


@needs_pg
def test_postgres_migrations_are_idempotent_and_recorded():
    assert migrate.upgrade(TEST_DB_URI) == migrate.head()
    assert migrate.upgrade(TEST_DB_URI) == migrate.head(), "running again changes nothing"
    assert migrate.current(TEST_DB_URI) == migrate.head()


@needs_pg
def test_postgres_hnsw_builds_in_the_background_and_matches_exact_search(pg_store):
    assert vector_index.searcher(pg_store) is pg_store, "first search: PGVector's own, while the index builds"
    for _ in range(100):
        target = vector_index.searcher(pg_store)
        if target is not pg_store:
            break
        time.sleep(0.1)
    assert isinstance(target, vector_index.HnswSearch), "the index got built"

    query = pg_store.embeddings.embed_query("passage 42 about topic 0")
    ids = [d.id for d, _, _ in target.nearest(query, 10, None)]
    exact = [d.id for d in pg_store.similarity_search_by_vector(query, k=10)]
    assert len(set(ids) & set(exact)) >= 9, "recall@10 against PGVector's exact search"

    only = target.nearest(query, 10, ["d3", "d7"])
    assert only and {d.metadata["doc_id"] for d, _, _ in only} <= {"d3", "d7"}, "the document filter holds"
    assert len(only) == 10, "iterative scan finds enough rows that pass the filter"

    found = target.max_marginal_relevance_search("passage 42", k=4, fetch_k=12, filter={"doc_id": {"$in": ["d2"]}})
    assert len(found) == 4 and all(d.metadata["doc_id"] == "d2" for d in found)


@needs_pg
def test_postgres_query_plan_uses_the_index(pg_store):
    from sqlalchemy import text

    for _ in range(100):
        target = vector_index.searcher(pg_store)
        if target is not pg_store:
            break
        time.sleep(0.1)
    sql = vector_index.search_sql(target.collection_id, target.dims, filtered=False)
    with vector_index._engine(pg_store).connect() as conn:
        # 300 rows: sorting them is cheaper than the index, so the planner rightly sorts. Ruling sorts out shows the
        # index can serve this exact query (same expression, literal collection); scripts/bench_hnsw.py measures
        # when the planner picks it on its own.
        conn.execute(text("SET LOCAL enable_sort = off"))
        plan = "\n".join(r[0] for r in conn.execute(text("EXPLAIN " + sql), {"q": str([0.1] * 32), "limit": 5}))
        conn.rollback()
    assert vector_index.index_name(target.collection_id) in plan, plan


@needs_pg
def test_postgres_closest_is_a_similarity_not_a_distance(pg_store, monkeypatch):
    """Routing compares it with rag.route_similarity: 1 is the same text. PGVector itself returns a distance."""
    import asyncio

    from agentic_chatbot.services import knowledge_base

    kb = knowledge_base.KnowledgeBase()

    async def documents():
        return [{"id": "d2"}]

    monkeypatch.setattr(kb, "documents", documents)
    monkeypatch.setattr(knowledge_base, "get_vector_store", lambda: pg_store)
    score, _ = asyncio.run(kb.closest("passage 42 about topic 0"))
    assert score == pytest.approx(1.0, abs=1e-4)
    other, _ = asyncio.run(kb.closest("passage 43 about topic 1"))  # the same text exists, but in document d3
    assert other < 0.99
