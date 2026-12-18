"""
HNSW search over pgvector, used by document search when the vector store is Postgres (``rag.hnsw``).

Why not just ``CREATE INDEX ... USING hnsw (embedding ...)``: langchain-postgres stores every collection (one per
embedding model: Gemini's 768 numbers on Render, Ollama's on the laptop) in one ``langchain_pg_embedding``
table with an untyped ``vector`` column, and pgvector can only index a column of one known size. So each
collection gets a partial index on a cast:

    CREATE INDEX ... USING hnsw ((embedding::vector(768)) vector_cosine_ops) WHERE collection_id = '<uuid>'

and a search only uses it if it orders by the same expression, with the collection id written into the SQL
(a bound parameter would hide it from the planner once Postgres switches to a generic plan). PGVector's own
search orders by ``embedding <=> ...``, which this index can't serve, so this module runs the search itself:
nearest ``fetch_k`` by the index, then the same maximal marginal relevance step PGVector does.

Searches are limited to some documents (the user's, or the project's). An approximate index returns its
nearest candidates first and filters afterwards, so a small user's documents could all be filtered out;
pgvector 0.8's iterative scan (``hnsw.iterative_scan = relaxed_order``) keeps scanning until enough rows pass.
Migration 0002's ``(collection_id, doc_id)`` index lets the planner choose an exact sort of the few chunks a
small library has instead; ``EXPLAIN ANALYZE`` numbers for both are in scripts/bench_hnsw.py.

The index is built in the background the first time a collection with vectors is searched (``CREATE INDEX
CONCURRENTLY``, so uploads and searches keep working while it builds; until it's ready they use PGVector's
own exact search). Anything that goes wrong here falls back to PGVector's own search.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from typing import Any

from langchain_core.documents import Document

from agentic_chatbot.core.settings import config_section

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_ready: dict[str, tuple[str, int] | None] = {}  # collection name -> (collection uuid, dimensions); None = not usable


def settings() -> dict[str, Any]:
    cfg = config_section("rag")
    return {
        "enabled": str(cfg.get("hnsw", True)).strip().lower() not in {"0", "false", "no", "off"},
        "m": int(cfg.get("hnsw_m", 16)),
        "ef_construction": int(cfg.get("hnsw_ef_construction", 64)),
        "ef_search": int(cfg.get("hnsw_ef_search", 100)),
    }


def index_name(collection_id: str) -> str:
    return f"ix_hnsw_{uuid.UUID(collection_id).hex[:16]}"


def index_sql(collection_id: str, dims: int, m: int = 16, ef_construction: int = 64) -> str:
    cid = str(uuid.UUID(collection_id))  # validated: it goes into the SQL text
    return (f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name(cid)} ON langchain_pg_embedding "
            f"USING hnsw ((embedding::vector({int(dims)})) vector_cosine_ops) "
            f"WITH (m = {int(m)}, ef_construction = {int(ef_construction)}) WHERE collection_id = '{cid}'")


def search_sql(collection_id: str, dims: int, filtered: bool) -> str:
    cid, d = str(uuid.UUID(collection_id)), int(dims)
    where = f"collection_id = '{cid}'" + (" AND cmetadata->>'doc_id' = ANY(:doc_ids)" if filtered else "")
    return (f"SELECT id, document, cmetadata, embedding::text AS embedding, "
            f"(embedding::vector({d})) <=> CAST(:q AS vector({d})) AS distance "
            f"FROM langchain_pg_embedding WHERE {where} "
            f"ORDER BY (embedding::vector({d})) <=> CAST(:q AS vector({d})) LIMIT :limit")


def _engine(store: Any) -> Any:
    return getattr(store, "_engine", None) or store.session_maker.kw["bind"]


def _inspect(store: Any) -> tuple[str, int, bool | None] | None:
    """(collection uuid, dimensions, index state: True valid / False invalid / None missing), or None when the
    collection has no vectors yet (its size isn't known until the first upload)."""
    from sqlalchemy import text

    with _engine(store).connect() as conn:
        cid = conn.execute(text("SELECT uuid::text FROM langchain_pg_collection WHERE name = :n"),
                           {"n": store.collection_name}).scalar()
        if cid is None:
            return None
        dims = conn.execute(text("SELECT vector_dims(embedding) FROM langchain_pg_embedding "
                                 "WHERE collection_id = CAST(:c AS uuid) LIMIT 1"), {"c": cid}).scalar()
        if not dims:
            return None
        valid = conn.execute(text("SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                                  "WHERE c.relname = :ix"), {"ix": index_name(cid)}).scalar()
    return cid, int(dims), valid


def build(store: Any, collection_id: str, dims: int) -> None:
    """Create the collection's HNSW index (and migration 0002's doc index, for a database that got its vector
    table after migrating). CONCURRENTLY: uploads and searches go on while it builds."""
    from sqlalchemy import text

    cfg = settings()
    name = store.collection_name
    logger.info("Building the HNSW index for collection %s (%d dimensions)…", name, dims)
    with _engine(store).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_langchain_pg_embedding_doc "
                          "ON langchain_pg_embedding (collection_id, (cmetadata->>'doc_id'))"))
        conn.execute(text(index_sql(collection_id, dims, cfg["m"], cfg["ef_construction"])))
    logger.info("HNSW index %s ready", index_name(collection_id))


def _build_in_background(store: Any, collection_id: str, dims: int) -> None:
    name = store.collection_name

    def run() -> None:
        try:
            build(store, collection_id, dims)
            with _lock:
                _ready[name] = (collection_id, dims)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Couldn't build the HNSW index for %s; searches stay exact: %s", name, exc)
            with _lock:
                _ready[name] = None
        finally:
            with _lock:
                _building.discard(name)

    threading.Thread(target=run, name=f"hnsw-{name}", daemon=True).start()


_building: set[str] = set()


def searcher(store: Any) -> Any:
    """``store`` itself, or an HNSW searcher with the same ``max_marginal_relevance_search`` signature.

    Blocking (a few small queries the first time per collection): call from a worker thread. While a
    collection's index is missing it starts building it in the background and returns ``store``, so
    searches keep working (exactly, and slower on a big library) until the index is ready."""
    if not hasattr(store, "collection_name") or not settings()["enabled"]:
        return store  # the in-memory store, or switched off
    name = store.collection_name
    with _lock:
        if name in _ready:
            ready = _ready[name]
            return HnswSearch(store, *ready) if ready else store
        if name in _building:
            return store
    try:
        found = _inspect(store)
    except Exception as exc:  # noqa: BLE001 - never worse than PGVector's own search
        logger.warning("HNSW search unavailable for %s, using PGVector's: %s", name, exc)
        with _lock:
            _ready[name] = None
        return store
    if found is None:
        return store  # nothing uploaded yet: look again next time
    cid, dims, valid = found
    if valid is False:  # a CONCURRENTLY build that failed leaves an invalid index behind
        logger.warning("HNSW index %s is invalid (an earlier build failed); searches stay exact. "
                       "To rebuild: DROP INDEX %s; the next search builds it again.", index_name(cid), index_name(cid))
        with _lock:
            _ready[name] = None
        return store
    if valid:
        with _lock:
            _ready[name] = (cid, dims)
        return HnswSearch(store, cid, dims)
    with _lock:
        if name in _building:
            return store
        _building.add(name)
    _build_in_background(store, cid, dims)
    return store


def forget(collection_name: str | None = None) -> None:
    """Look at the database again on the next search (tests; after reindexing into a new collection)."""
    with _lock:
        if collection_name is None:
            _ready.clear()
        else:
            _ready.pop(collection_name, None)


class HnswSearch:
    def __init__(self, store: Any, collection_id: str, dims: int) -> None:
        self.store, self.collection_id, self.dims = store, collection_id, dims

    def nearest(self, embedding: list[float], limit: int, doc_ids: list[str] | None) -> list[tuple[Document, float, list[float]]]:
        from sqlalchemy import text

        if len(embedding) != self.dims:
            raise ValueError(f"query has {len(embedding)} dimensions, the index {self.dims}")
        params: dict[str, Any] = {"q": json.dumps(embedding), "limit": int(limit)}
        if doc_ids is not None:
            params["doc_ids"] = list(doc_ids)
        with _engine(self.store).connect() as conn:
            # Both SETs are LOCAL: they end with this transaction, so pooled connections stay as they were.
            conn.execute(text(f"SET LOCAL hnsw.ef_search = {max(int(limit), settings()['ef_search'])}"))
            conn.execute(text("SET LOCAL hnsw.iterative_scan = relaxed_order"))
            rows = conn.execute(text(search_sql(self.collection_id, self.dims, doc_ids is not None)), params).all()
            conn.rollback()
        out = []
        for row in sorted(rows, key=lambda r: r.distance):  # relaxed_order: nearly sorted, so sort
            meta = row.cmetadata if isinstance(row.cmetadata, dict) else json.loads(row.cmetadata or "{}")
            out.append((Document(id=row.id, page_content=row.document or "", metadata=meta),
                        float(row.distance), json.loads(row.embedding)))
        return out

    def max_marginal_relevance_search(self, query: str, k: int = 4, fetch_k: int = 20, lambda_mult: float = 0.5,
                                      filter: dict | None = None, **_: Any) -> list[Document]:
        import numpy as np
        from langchain_core.vectorstores.utils import maximal_marginal_relevance

        doc_ids = None
        if filter:
            spec = filter.get("doc_id")
            doc_ids = list(spec.get("$in", [])) if isinstance(spec, dict) else [spec]
        embedding = self.store.embeddings.embed_query(query)
        found = self.nearest(embedding, fetch_k, doc_ids)
        if not found:
            return []
        picked = maximal_marginal_relevance(np.array(embedding, dtype=np.float32), [f[2] for f in found],
                                            k=k, lambda_mult=lambda_mult)
        return [found[i][0] for i in picked]
