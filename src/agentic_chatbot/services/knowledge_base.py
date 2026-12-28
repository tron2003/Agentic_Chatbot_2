"""
Knowledge base: ingest files into the vector store, search them, delete them.

Every chunk gets a deterministic ID (``<doc_id>:<n>``) that is recorded in the
document registry, so a single document can be removed from the vector store
later. Blocking work (parsing, embedding, similarity search) runs in a worker
thread so it never stalls the event loop.

Indexing embeds passages in batches (``embeddings.batch_size``), each with a
time limit (components/embedding_runtime.py), and reports progress after every
batch; if a batch fails, the passages already added are removed again.
Searching can take several queries (the question and its rewritten form),
merges their candidates and reranks them with a small cross-encoder
(components/reranker.py).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from langchain_core.documents import Document

from agentic_chatbot.components.embedding_loader import embedding_provider
from agentic_chatbot.components.embedding_runtime import EmbeddingTimeout, run_embedding
from agentic_chatbot.components.ollama_service import ensure_ollama
from agentic_chatbot.components.reranker import get_reranker, rerank_settings
from agentic_chatbot.components.vector_store_loader import get_vector_store, vector_backend
from agentic_chatbot.core.scope import Scope, current_scope
from agentic_chatbot.core.settings import config_section
from agentic_chatbot.core.tenancy import ALL_USERS, LOCAL_USER, as_user, owner_filter
from agentic_chatbot.exception.exception import FileProcessingException, VectorStoreException
from agentic_chatbot.integrations.webhooks import emit_event
from agentic_chatbot.services import vector_index
from agentic_chatbot.services.doc_keywords import KEYWORDS_VERSION, extract_keywords
from agentic_chatbot.services.file_storage import StorageError
from agentic_chatbot.services.image_reader import is_image, read_image
from agentic_chatbot.services.spreadsheets import is_spreadsheet, remove_copies, save_copy, warm_cache
from agentic_chatbot.services.store import get_store
from agentic_chatbot.services.untrusted import screen_chunks
from agentic_chatbot.utils.document_formats import FormatError
from agentic_chatbot.utils.document_loader import DocumentLoader, without_heading
from agentic_chatbot.utils.file_sniff import sniff_problem

logger = logging.getLogger(__name__)

# progress(stage, done, total): stage is "parsing", "embedding" or "saving"; done/total count passages.
Progress = Callable[[str, int, int], None]


def _embedding_hint(exc: Exception, fallback: str) -> str:
    """Turn the most common embedding failures into a message that says what to do."""
    text = str(exc).lower()
    provider = embedding_provider()
    # pgvector's words: "different vector dimensions 1024 and 768" / "expected 1024 dimensions, not 768"
    if "different vector dimensions" in text or ("expected" in text and "dimensions, not" in text):
        # pgvector refuses to compare vectors of different sizes: the library was indexed with another model.
        return ("Your documents were indexed with a different embedding model. Set RAG_COLLECTION to a new name "
                "and move them with: python scripts/reindex.py --from-collection <old name> (or add them again).")
    if provider == "gemini" and str(exc).startswith("Gemini"):
        return str(exc)  # GeminiEmbeddingError messages already say what to do
    if provider == "ollama":
        block = config_section("embeddings").get("ollama") or {}
        model = block.get("model", "qwen3-embedding:0.6b")
        base_url = block.get("base_url", "http://127.0.0.1:11434")
        if "not found" in text or "status code: 404" in text or "try pulling" in text:
            return f"The embedding model '{model}' isn't installed in Ollama. Run: ollama pull {model}"
        if any(s in text for s in ("failed to connect", "connection refused", "connecterror", "timed out")):
            return f"Couldn't reach Ollama at {base_url}. Start Ollama (or fix OLLAMA_BASE_URL) and try again."
    if provider == "openai" and ("401" in text or "api key" in text):
        return "OpenAI rejected the embeddings request. Check OPENAI_API_KEY in .env."
    return fallback


async def ensure_embeddings_ready() -> None:
    """Start a local Ollama if it isn't running (development only); a no-op for other providers."""
    if embedding_provider() != "ollama":
        return
    block = config_section("embeddings").get("ollama") or {}
    await asyncio.to_thread(ensure_ollama, block.get("base_url", "http://127.0.0.1:11434"))


def _vector_filter(store: Any, doc_ids: frozenset[str]) -> Any:
    """Restrict a similarity search to these documents (PGVector takes a dict, the in-memory store a function)."""
    if hasattr(store, "collection_name"):  # PGVector
        return {"doc_id": {"$in": sorted(doc_ids)}}
    return lambda doc: doc.metadata.get("doc_id") in doc_ids


# This extra search is optional. Keep capacity for uploads and explicit document queries.
_ROUTING_SLOTS = threading.BoundedSemaphore(4)


class _RoutingBusy(Exception):
    """All optional searches are busy. Skip without marking the embedding model warm."""


def _closest_passage(store: Any, query: str, ids: frozenset[str]) -> tuple[float, str] | None:
    # A cancelled asyncio wait cannot stop a running thread. Hold the slot until that thread exits.
    if not _ROUTING_SLOTS.acquire(blocking=False):
        raise _RoutingBusy
    try:
        if hasattr(store, "collection_name"):
            embedding = store.embeddings.embed_query(query)
            target = vector_index.searcher(store)
            if target is not store:
                try:
                    matches = target.nearest(embedding, 1, sorted(ids))
                    if not matches:
                        return None
                    doc, distance, _ = matches[0]
                    return 1.0 - float(distance), doc.metadata.get("source_name", "a document")
                except Exception:
                    logger.warning("Indexed routing search failed; retrying exact search", exc_info=True)
                    vector_index.forget(store.collection_name)
            found = store.similarity_search_with_score_by_vector(embedding, k=1, filter=_vector_filter(store, ids))
            if not found:
                return None
            doc, distance = found[0]
            score = 1.0 - float(distance)
        else:
            found = store.similarity_search_with_score(query, k=1, filter=_vector_filter(store, ids))
            if not found:
                return None
            doc, score = found[0]
        return float(score), doc.metadata.get("source_name", "a document")
    finally:
        _ROUTING_SLOTS.release()


def rag_config(reranked: bool | None = None) -> dict[str, Any]:
    """The ``rag`` settings, with ``with_reranker`` applied when the reranker is on (``reranked`` overrides that).
    A reranker finds the right small passage among many; without one, larger and more passages are safer."""
    cfg = config_section("rag")
    if rerank_settings()["enabled"] if reranked is None else reranked:
        cfg.update(cfg.get("with_reranker") or {})
    return cfg


class KnowledgeBase:
    """The document library. Inside a chat turn everything is limited to the turn's project (core/scope.py)."""

    def __init__(self) -> None:
        self._docs_cache: list[dict] | None = None

    @property
    def backend(self) -> str:
        return vector_backend()

    def _invalidate(self) -> None:
        self._docs_cache = None

    async def documents(self) -> list[dict]:
        """Documents visible to the current turn: the current user's, limited to the turn's project if any.

        The cache holds every user's documents; each call filters to the current user, so one user's
        cached list is never served to another."""
        if self._docs_cache is None:
            with as_user(ALL_USERS):
                self._docs_cache = await get_store().list_documents()
        owner = owner_filter()
        scope = current_scope()
        return [d for d in self._docs_cache
                if (owner is None or (d.get("owner_id") or LOCAL_USER) == owner)
                and (scope is None or scope.allows(d["id"]))]

    async def document_names(self) -> list[str]:
        return [d["name"] for d in await self.documents()]

    async def has_documents(self) -> bool:
        return bool(await self.document_names())

    async def ingest_file(self, path: Path, display_name: str, size_bytes: int,
                          project_id: str | None = None, progress: Progress | None = None) -> dict[str, Any]:
        report = progress or (lambda stage, done, total: None)
        report("parsing", 0, 0)
        # The bytes must match the name before a parser opens them (utils/file_sniff.py).
        if problem := await asyncio.to_thread(sniff_problem, path, display_name):
            raise FileProcessingException(f"Rejected {display_name}: {problem}",
                                          public_message=f"{display_name} {problem}.")
        cfg = rag_config()
        loader = DocumentLoader(int(cfg.get("chunk_size", 1000)), int(cfg.get("chunk_overlap", 150)))
        try:
            if is_image(display_name):
                # Gemini reads the image once; its text and description are indexed like a page.
                chunks: list[Document] = loader.splitter.split_documents(await read_image(path, display_name))
            else:
                chunks = await asyncio.to_thread(loader.load_documents, path, display_name)
        except FileProcessingException:
            raise  # already says what went wrong (image reading)
        except FormatError as exc:
            raise FileProcessingException(f"Failed to parse {display_name}: {exc}",
                                          public_message=f"{display_name} {exc}.") from exc
        except Exception as exc:
            raise FileProcessingException(
                f"Failed to parse {display_name}: {exc}",
                public_message=f"Couldn't read {display_name}. Is it a valid, non-encrypted file?",
            ) from exc
        if not chunks:
            raise FileProcessingException(
                f"No text extracted from {display_name}",
                public_message=f"{display_name} has no extractable text (scanned PDFs need OCR first).",
            )

        warning = screen_chunks(chunks, display_name)

        doc_id = uuid.uuid4().hex[:12]
        ids = [f"{doc_id}:{i}" for i in range(len(chunks))]
        for i, chunk in enumerate(chunks):
            chunk.metadata.pop("start_index", None)  # image passages come straight from the splitter
            chunk.metadata.update({"doc_id": doc_id, "source_name": display_name, "chunk": i})

        await self._index(chunks, ids, display_name, report)
        report("saving", len(chunks), len(chunks))

        record = {
            "id": doc_id,
            "name": display_name,
            "file_type": path.suffix.lower() or "",
            "size_bytes": size_bytes,
            "chunks": len(chunks),
            "chunk_ids": ids,
            "project_id": project_id,
            # Names and codes from the file, so the router sends questions about them to document search.
            "keywords": extract_keywords((without_heading(c) for c in chunks), display_name),
            "keywords_version": KEYWORDS_VERSION,
        }
        await get_store().add_document(record)
        if is_spreadsheet(display_name):
            # Keep the file itself too, so the agent can calculate with it (services/spreadsheets.py).
            try:
                await asyncio.to_thread(save_copy, path, doc_id, display_name)
                await asyncio.to_thread(warm_cache)
            except (OSError, StorageError) as exc:
                # The document is still searchable as text; only calculations on it are unavailable.
                logger.warning("Couldn't keep a copy of %s for calculations: %s", display_name, exc)
        self._invalidate()
        emit_event("document.ingested", {k: v for k, v in record.items() if k != "chunk_ids"})
        logger.info("Ingested document", extra={"doc_id": doc_id, "chunks": len(chunks)})
        # Not stored with the document (it's checked again every time a passage is used); shown once, at upload.
        return {**record, "safety_warning": warning}

    async def _index(self, chunks: list[Document], ids: list[str], display_name: str, report: Progress) -> None:
        """Embed and store the passages in batches, with a time limit per batch and progress after each."""
        batch_size = max(1, int(config_section("embeddings").get("batch_size") or 16))
        total, added, attempted = len(chunks), 0, 0
        report("embedding", 0, total)
        store = None
        try:
            await ensure_embeddings_ready()
            # Opening the store can touch the database: keep it off the event loop.
            store = await asyncio.to_thread(get_vector_store)
            for start in range(0, total, batch_size):
                batch, batch_ids = chunks[start:start + batch_size], ids[start:start + batch_size]
                attempted = start + len(batch)
                await run_embedding(store.add_documents, batch, ids=batch_ids,
                                    what=f"indexing {display_name} ({start + len(batch)}/{total} passages)")
                added += len(batch)
                report("embedding", added, total)
        except Exception as exc:
            if store is not None and attempted:
                # Includes the batch that failed: a timed-out call may still finish in its worker thread.
                await self._remove_vectors(store, ids[:attempted])
            if isinstance(exc, VectorStoreException):
                raise
            raise VectorStoreException(
                f"Embedding/indexing failed for {display_name}: {exc}",
                public_message=_embedding_hint(
                    exc,
                    "Couldn't index the file. Check that the embedding model is reachable "
                    "(EMBEDDING_PROVIDER / OLLAMA_BASE_URL).",
                ),
            ) from exc

    @staticmethod
    async def _remove_vectors(store: Any, ids: list[str]) -> None:
        try:
            await asyncio.to_thread(store.delete, ids)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Couldn't remove %d half-indexed passages: %s", len(ids), exc)

    async def backfill_keywords(self) -> int:
        """(Re)compute keywords for documents indexed before keywords existed, or under older rules
        (``keywords_version``), from their stored passages. Returns how many were updated."""
        with as_user(ALL_USERS):  # a startup job over every user's documents
            all_docs = await get_store().list_documents()
        docs = [d for d in all_docs
                if int(d.get("keywords_version") or 0) < KEYWORDS_VERSION and d.get("chunk_ids")]
        if not docs:
            return 0
        store = await asyncio.to_thread(get_vector_store)
        done = 0
        for doc in docs:
            try:
                passages = await asyncio.to_thread(store.get_by_ids, list(doc["chunk_ids"]))
            except Exception as exc:  # noqa: BLE001 - best effort; routing still works without keywords
                logger.warning("Couldn't read passages of %s for keywords: %s", doc["name"], exc)
                continue
            keywords = extract_keywords((without_heading(p) for p in passages), doc["name"])
            await get_store().set_document_keywords(doc["id"], keywords, KEYWORDS_VERSION)
            done += 1
        self._invalidate()
        if done:
            logger.info("Updated routing keywords of %d document(s)", done)
        return done

    async def delete_document(self, doc_id: str) -> bool:
        record = await get_store().get_document(doc_id)
        if not record:
            return False
        ids = list(record.get("chunk_ids") or [])
        if ids:
            try:
                store = await asyncio.to_thread(get_vector_store)
                await asyncio.to_thread(self._forget_cached_vectors, store, ids)
                await asyncio.to_thread(store.delete, ids)
            except Exception as exc:
                logger.warning("Vector delete failed for %s: %s", doc_id, exc)
        await get_store().delete_document(doc_id)
        await asyncio.to_thread(remove_copies, doc_id)
        self._invalidate()
        emit_event("document.deleted", {"id": doc_id, "name": record["name"]})
        return True

    @staticmethod
    def _forget_cached_vectors(store: Any, ids: list[str]) -> None:
        """Remove the document's passages from the embedding cache too (blocking: run in a thread)."""
        from agentic_chatbot.components.embedding_loader import get_embeddings

        embeddings = get_embeddings()
        if not hasattr(embeddings, "forget"):
            return  # cache switched off
        try:
            passages = store.get_by_ids(ids)
            embeddings.forget([p.page_content for p in passages])
        except Exception as exc:  # noqa: BLE001 - the document is deleted either way
            logger.warning("Couldn't clear cached vectors of %d passages: %s", len(ids), exc)

    async def clear(self) -> int:
        docs = await get_store().list_documents()
        for doc in docs:
            await self.delete_document(doc["id"])
        self._invalidate()
        return len(docs)

    async def search(self, query: str, *, extra_queries: Sequence[str] = (), rerank: bool | None = None,
                     k: int | None = None) -> list[Document]:
        """The ``k`` passages that best answer ``query``, inside the current scope.

        ``extra_queries`` are searched too and their candidates merged in (for
        example the question as typed, next to its rewritten form). The
        candidates are then reranked against ``query`` when reranking is on
        (``rerank`` overrides ``rag.rerank``; the eval harness compares both).
        """
        rr = rerank_settings()
        use_rerank = rr["enabled"] if rerank is None else rerank
        cfg = rag_config(use_rerank)
        k = int(k or cfg.get("k", 6))
        scope = current_scope()
        if scope is None and owner_filter() is not None:
            # No project scope (scripts, MCP, the search API): still only the current user's documents.
            scope = Scope(doc_ids=frozenset(d["id"] for d in await self.documents()))
        if scope is not None and not scope.doc_ids:
            return []  # this project (or the general library) has no documents
        reranker = get_reranker() if use_rerank else None
        candidates = max(k, int(cfg.get("rerank_candidates", 20))) if reranker else k

        await ensure_embeddings_ready()
        store = await asyncio.to_thread(get_vector_store)
        # On Postgres, the collection's HNSW index (services/vector_index.py); else, or until it's built, PGVector.
        target = await asyncio.to_thread(vector_index.searcher, store)
        extra = {"filter": _vector_filter(store, scope.doc_ids)} if scope is not None else {}
        queries = list(dict.fromkeys(q.strip() for q in (query, *extra_queries) if q and q.strip()))
        results: list[list[Document]] = []
        search_args = dict(k=candidates, fetch_k=max(int(cfg.get("fetch_k", 24)), candidates * 2),
                           lambda_mult=float(cfg.get("lambda_mult", 0.6)), what="searching your documents", **extra)
        for q in queries:
            try:
                try:
                    results.append(await run_embedding(target.max_marginal_relevance_search, q, **search_args))
                except EmbeddingTimeout:
                    raise
                except Exception as exc:
                    if target is store:
                        raise
                    logger.warning("HNSW search failed (%s); using PGVector's search", exc)
                    vector_index.forget(store.collection_name)
                    target = store
                    results.append(await run_embedding(store.max_marginal_relevance_search, q, **search_args))
            except EmbeddingTimeout:
                raise
            except Exception as exc:
                raise VectorStoreException(
                    f"Similarity search failed: {exc}",
                    public_message=_embedding_hint(exc, "Searching your documents failed. Check the embedding model."),
                ) from exc

        docs = _merge(results)
        for rank, doc in enumerate(docs, start=1):
            doc.metadata["retrieval_rank"] = rank
        if reranker and docs:
            try:
                return await asyncio.to_thread(reranker.rerank, queries[0], docs, k)
            except Exception as exc:  # noqa: BLE001 - keep the vector order rather than fail the answer
                logger.warning("Rerank failed, keeping vector order: %s", exc)
        return docs[:k]

    async def closest(self, query: str) -> tuple[float, str] | None:
        """(cosine similarity, document name) of the passage nearest to ``query`` in the current scope, or None
        without documents. For routing: one embedding, no reranking."""
        docs = await self.documents()
        if not docs:
            return None
        await ensure_embeddings_ready()
        store = await asyncio.to_thread(get_vector_store)
        ids = frozenset(d["id"] for d in docs)
        try:
            return await run_embedding(_closest_passage, store, query, ids, what="checking your documents")
        except _RoutingBusy:
            return None

    async def get_passage(self, doc_id: str, chunk: int) -> Document | None:
        """One stored passage by document and position (``<doc_id>:<chunk>``), or None."""
        record = await get_store().get_document(doc_id)
        if not record or f"{doc_id}:{chunk}" not in set(record.get("chunk_ids") or []):
            return None
        store = await asyncio.to_thread(get_vector_store)
        try:
            found = await asyncio.to_thread(store.get_by_ids, [f"{doc_id}:{chunk}"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("Couldn't read passage %s:%s: %s", doc_id, chunk, exc)
            return None
        return found[0] if found else None


def _passage_key(doc: Document) -> tuple[Any, ...]:
    meta = doc.metadata
    if meta.get("doc_id") is not None and meta.get("chunk") is not None:
        return (meta["doc_id"], meta["chunk"])
    return (doc.page_content,)


def _merge(results: list[list[Document]]) -> list[Document]:
    """Interleave several ranked lists (1st of each, then 2nd of each…), dropping repeats."""
    seen: set[tuple[Any, ...]] = set()
    merged: list[Document] = []
    for row in range(max((len(r) for r in results), default=0)):
        for ranked in results:
            if row < len(ranked) and (key := _passage_key(ranked[row])) not in seen:
                seen.add(key)
                merged.append(ranked[row])
    return merged


_kb = KnowledgeBase()


def get_knowledge_base() -> KnowledgeBase:
    return _kb
