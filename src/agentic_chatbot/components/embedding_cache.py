"""
A cache in front of the embedding model, so the same text is never embedded twice.

Why: Gemini's free tier allows about 1,000 embedding requests a day. The same
texts come back often: a question asked again, its rewritten form, a file
uploaded twice, a re-index, the eval harness running the same questions. Each
hit saves a request (and ~0.4 s) and keeps the daily allowance for new text.

Two layers, checked in order:

1. **Memory** (per process): an LRU of the most recent vectors, stored as
   float32 arrays (768 numbers = 3 KB, not the ~24 KB of a Python list).
2. **Postgres** (shared, survives restarts), when ``DB_URI`` is reachable: table
   ``chatbot_embedding_cache(key, vector BYTEA, created_at)``. One round trip
   looks up a whole batch; misses are embedded in one call and written back.

The key is a SHA-256 of the model signature (provider, model, size), the task
(passage or question: Gemini embeds them differently) and the text, so a new
model or size never reuses old vectors. Rows older than ``EMBED_CACHE_DAYS``
are pruned. If Postgres misbehaves, that layer switches off for a minute and
embedding carries on without it: a cache must never break uploads or search.

Sync on purpose: LangChain calls ``embed_documents`` / ``embed_query`` from
worker threads (components/embedding_runtime.py).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from array import array
from collections import OrderedDict
from typing import Any

from langchain_core.embeddings import Embeddings

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS chatbot_embedding_cache (
    key         TEXT PRIMARY KEY,
    vector      BYTEA NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
)"""
DOWN_SECONDS = 60.0


def cache_key(signature: str, task: str, text: str) -> str:
    return hashlib.sha256(f"{signature}\0{task}\0{text}".encode()).hexdigest()


def _pack(vector: list[float]) -> array:
    return array("f", vector)


def _unpack(packed: array) -> list[float]:
    return packed.tolist()


class MemoryLayer:
    """A thread-safe LRU of packed vectors."""

    def __init__(self, max_items: int) -> None:
        self.max_items = max(0, int(max_items))
        self._items: OrderedDict[str, array] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> array | None:
        with self._lock:
            packed = self._items.get(key)
            if packed is not None:
                self._items.move_to_end(key)
            return packed

    def put(self, key: str, packed: array) -> None:
        if not self.max_items:
            return
        with self._lock:
            self._items[key] = packed
            self._items.move_to_end(key)
            while len(self._items) > self.max_items:
                self._items.popitem(last=False)

    def delete(self, keys: list[str]) -> None:
        with self._lock:
            for key in keys:
                self._items.pop(key, None)

    def __len__(self) -> int:
        return len(self._items)


class PostgresLayer:
    """The shared table, through a tiny pool of its own (at most 2 connections)."""

    def __init__(self, uri: str, days: int) -> None:
        self.uri = uri
        self.days = max(1, int(days))
        self._pool: Any = None
        self._lock = threading.Lock()
        self._down_until = 0.0
        self._pruned = False

    def _conn(self) -> Any:
        if self._pool is None:
            with self._lock:
                if self._pool is None:
                    from psycopg_pool import ConnectionPool

                    from agentic_chatbot.core.settings import pg_conninfo

                    pool = ConnectionPool(pg_conninfo(self.uri), min_size=0, max_size=2, max_idle=300,
                                          check=ConnectionPool.check_connection, open=False, name="embedding-cache",
                                          kwargs={"autocommit": True, "prepare_threshold": 0, "connect_timeout": 5})
                    pool.open(wait=False)
                    with pool.connection() as conn:
                        conn.execute(SCHEMA)
                    self._pool = pool
        return self._pool.connection()

    @property
    def available(self) -> bool:
        return time.monotonic() >= self._down_until

    def _trip(self, what: str, exc: Exception) -> None:
        self._down_until = time.monotonic() + DOWN_SECONDS
        logger.warning("Embedding cache: Postgres %s failed (%s); skipping it for %.0f s", what, exc, DOWN_SECONDS)

    def get_many(self, keys: list[str]) -> dict[str, array]:
        if not keys or not self.available:
            return {}
        try:
            with self._conn() as conn:
                rows = conn.execute("SELECT key, vector FROM chatbot_embedding_cache WHERE key = ANY(%s)",
                                    (keys,)).fetchall()
        except Exception as exc:  # noqa: BLE001 - never break embedding over the cache
            self._trip("lookup", exc)
            return {}
        found = {}
        for key, blob in rows:
            packed = array("f")
            packed.frombytes(bytes(blob))
            found[key] = packed
        return found

    def put_many(self, items: dict[str, array]) -> None:
        if not items or not self.available:
            return
        try:
            with self._conn() as conn, conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO chatbot_embedding_cache (key, vector) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                    [(k, v.tobytes()) for k, v in items.items()])
                if not self._pruned:
                    self._pruned = True
                    cur.execute("DELETE FROM chatbot_embedding_cache WHERE created_at < NOW() - make_interval(days => %s)",
                                (self.days,))
        except Exception as exc:  # noqa: BLE001
            self._trip("write", exc)

    def delete_many(self, keys: list[str]) -> None:
        """Forget these vectors (a deleted document's passages). Errors are logged, not raised."""
        if not keys:
            return
        try:
            with self._conn() as conn:
                conn.execute("DELETE FROM chatbot_embedding_cache WHERE key = ANY(%s)", (keys,))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Embedding cache: couldn't forget %d vectors: %s", len(keys), exc)

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None


class CacheStats:
    def __init__(self) -> None:
        self.memory_hits = 0
        self.db_hits = 0
        self.misses = 0
        self.calls_saved = 0     # embedding requests that didn't have to be made
        self._lock = threading.Lock()

    def add(self, *, memory: int = 0, db: int = 0, misses: int = 0, saved: int = 0) -> None:
        with self._lock:
            self.memory_hits += memory
            self.db_hits += db
            self.misses += misses
            self.calls_saved += saved

    def snapshot(self) -> dict[str, Any]:
        total = self.memory_hits + self.db_hits + self.misses
        return {"memory_hits": self.memory_hits, "db_hits": self.db_hits, "misses": self.misses,
                "calls_saved": self.calls_saved, "hit_rate": round((total - self.misses) / total, 3) if total else None}


STATS = CacheStats()


class CachedEmbeddings(Embeddings):
    """Wraps any LangChain ``Embeddings``; ``inner`` is the real model (health checks use it directly)."""

    def __init__(self, inner: Embeddings, signature: str, *, memory: MemoryLayer,
                 db: PostgresLayer | None = None, stats: CacheStats = STATS) -> None:
        self.inner = inner
        self.signature = signature
        self.memory = memory
        self.db = db
        self.stats = stats

    def _lookup(self, texts: list[str], task: str, embed: Any) -> list[list[float]]:
        keys = [cache_key(self.signature, task, t) for t in texts]
        found: dict[str, array] = {}
        for key in dict.fromkeys(keys):
            packed = self.memory.get(key)
            if packed is not None:
                found[key] = packed
        memory_hits = len(found)
        missing = [k for k in dict.fromkeys(keys) if k not in found]
        db_found = self.db.get_many(missing) if (self.db and missing) else {}
        for key, packed in db_found.items():
            self.memory.put(key, packed)
        found.update(db_found)

        todo = [(k, t) for k, t in dict(zip(keys, texts, strict=True)).items() if k not in found]
        if todo:
            vectors = embed([t for _, t in todo])
            fresh = {k: _pack(v) for (k, _), v in zip(todo, vectors, strict=True)}
            for key, packed in fresh.items():
                self.memory.put(key, packed)
            if self.db:
                self.db.put_many(fresh)
            found.update(fresh)
        self.stats.add(memory=memory_hits, db=len(db_found), misses=len(todo), saved=0 if todo else 1)
        return [_unpack(found[k]) for k in keys]

    def forget(self, texts: list[str], task: str = "doc") -> int:
        """Drop these texts' vectors from both layers (when their document is deleted).

        A vector isn't the text, but embeddings can be partly inverted back into text, so a deleted
        document shouldn't leave them behind. Questions aren't linked to any account; they expire
        with the rest of the cache (EMBED_CACHE_DAYS)."""
        keys = list(dict.fromkeys(cache_key(self.signature, task, t) for t in texts))
        self.memory.delete(keys)
        if self.db:
            self.db.delete_many(keys)
        return len(keys)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._lookup(list(texts), "doc", self.inner.embed_documents)

    def embed_query(self, text: str) -> list[float]:
        return self._lookup([text], "query", lambda batch: [self.inner.embed_query(batch[0])])[0]


def cache_settings() -> dict[str, Any]:
    from agentic_chatbot.core.flags import as_flag
    from agentic_chatbot.core.settings import config_section

    cfg = config_section("embeddings").get("cache") or {}
    return {"enabled": as_flag(cfg.get("enabled"), default=True),
            "memory_items": int(cfg.get("memory_items") or 2048),
            "days": int(cfg.get("days") or 30)}


_db_layer: PostgresLayer | None = None


def wrap(inner: Embeddings, signature: str) -> Embeddings:
    """The embeddings the app uses: cached unless EMBED_CACHE=false."""
    global _db_layer
    cfg = cache_settings()
    if not cfg["enabled"]:
        return inner
    from agentic_chatbot.services import app_settings

    uri = app_settings.database_uri()   # same rule as settings: production always, dev when reachable
    if uri and (_db_layer is None or _db_layer.uri != uri):
        _db_layer = PostgresLayer(uri, cfg["days"])
    return CachedEmbeddings(inner, signature, memory=MemoryLayer(cfg["memory_items"]),
                            db=_db_layer if uri else None)


def status() -> dict[str, Any]:
    cfg = cache_settings()
    layers = ["memory"] + (["postgres"] if _db_layer is not None else [])
    return {"enabled": cfg["enabled"], "layers": layers if cfg["enabled"] else [], **STATS.snapshot()}
