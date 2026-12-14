"""Phase 2 runtime: the embedding cache, small connection pools, lazy imports and the settings cache race."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from langchain_core.embeddings import Embeddings

from agentic_chatbot.components import embedding_cache
from agentic_chatbot.components.embedding_cache import CachedEmbeddings, CacheStats, MemoryLayer, PostgresLayer

ROOT = Path(__file__).resolve().parents[1]


class CountingEmbeddings(Embeddings):
    """Returns a vector derived from the text and counts what reached the 'model'."""

    def __init__(self) -> None:
        self.doc_calls: list[list[str]] = []
        self.query_calls: list[str] = []

    @staticmethod
    def _vec(text: str, task: str) -> list[float]:
        return [float(len(text)), float(sum(map(ord, text)) % 97), 1.0 if task == "q" else 0.0]

    def embed_documents(self, texts):
        self.doc_calls.append(list(texts))
        return [self._vec(t, "d") for t in texts]

    def embed_query(self, text):
        self.query_calls.append(text)
        return self._vec(text, "q")


class FakeDb:
    """Stands in for the Postgres layer."""

    def __init__(self) -> None:
        self.rows: dict = {}
        self.lookups = 0

    def get_many(self, keys):
        self.lookups += 1
        return {k: self.rows[k] for k in keys if k in self.rows}

    def put_many(self, items):
        self.rows.update(items)


def _cached(inner, *, db=None, items=100, signature="gemini:gemini-embedding-001:768"):
    return CachedEmbeddings(inner, signature, memory=MemoryLayer(items), db=db, stats=CacheStats())


# --- embedding cache ------------------------------------------------------------------------------------

def test_the_same_question_is_embedded_once():
    inner = CountingEmbeddings()
    emb = _cached(inner)
    first = emb.embed_query("What is the Kestrel limit?")
    assert emb.embed_query("What is the Kestrel limit?") == pytest.approx(first)
    assert inner.query_calls == ["What is the Kestrel limit?"]
    assert emb.stats.snapshot()["hit_rate"] == 0.5 and emb.stats.calls_saved == 1


def test_a_batch_only_sends_what_is_new_and_keeps_the_order():
    inner = CountingEmbeddings()
    emb = _cached(inner)
    emb.embed_documents(["alpha", "beta"])
    out = emb.embed_documents(["gamma", "alpha", "beta", "gamma"])
    assert inner.doc_calls == [["alpha", "beta"], ["gamma"]]          # duplicates sent once
    assert out[1] == pytest.approx(CountingEmbeddings._vec("alpha", "d"))
    assert out[0] == pytest.approx(out[3])


def test_passages_and_questions_are_cached_separately():
    """Gemini embeds a passage and a question differently: the same text must not share a vector."""
    inner = CountingEmbeddings()
    emb = _cached(inner)
    doc = emb.embed_documents(["Kestrel"])[0]
    query = emb.embed_query("Kestrel")
    assert doc != query and inner.query_calls == ["Kestrel"]


def test_a_new_model_or_size_never_reuses_old_vectors():
    keys = {embedding_cache.cache_key(sig, "doc", "same text")
            for sig in ("gemini:gemini-embedding-001:768", "gemini:gemini-embedding-001:1536", "ollama:qwen3-embedding:0.6b")}
    assert len(keys) == 3


def test_the_shared_layer_survives_a_restart():
    db = FakeDb()
    first = CountingEmbeddings()
    _cached(first, db=db).embed_documents(["one", "two"])
    restarted = CountingEmbeddings()                                   # new process: empty memory
    emb = _cached(restarted, db=db)
    one, two = emb.embed_documents(["one", "two"])
    assert one == pytest.approx(CountingEmbeddings._vec("one", "d")) and two == pytest.approx(CountingEmbeddings._vec("two", "d"))
    assert restarted.doc_calls == [] and emb.stats.db_hits == 2


def test_memory_layer_is_bounded_and_vectors_are_compact():
    layer = MemoryLayer(2)
    for i in range(5):
        layer.put(str(i), embedding_cache._pack([0.1] * 768))
    assert len(layer) == 2 and layer.get("0") is None and layer.get("4") is not None
    assert layer.get("4").itemsize * len(layer.get("4")) == 768 * 4    # 3 KB, not a Python list


def test_a_broken_database_never_breaks_embedding(monkeypatch):
    layer = PostgresLayer("postgresql://nobody@127.0.0.1:1/none", days=30)

    def boom():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(layer, "_conn", boom)
    inner = CountingEmbeddings()
    emb = _cached(inner, db=layer)
    assert len(emb.embed_documents(["a", "b"])) == 2                   # embedded anyway
    assert not layer.available                                         # and the layer rests for a minute
    emb.embed_documents(["c"])
    assert inner.doc_calls == [["a", "b"], ["c"]]


def test_cache_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(embedding_cache, "cache_settings", lambda: {"enabled": False, "memory_items": 0, "days": 30})
    inner = CountingEmbeddings()
    assert embedding_cache.wrap(inner, "x") is inner


def test_meta_reports_the_hit_rate(client):
    cache = client.get("/api/meta").json()["knowledge_base"]["embeddings"]["cache"]
    assert cache["enabled"] is True and cache["layers"] == ["memory"]   # no database in tests
    assert set(cache) >= {"memory_hits", "db_hits", "misses", "calls_saved", "hit_rate"}


# --- connection pools -------------------------------------------------------------------------------------

def test_pools_are_small_and_shared(monkeypatch):
    from agentic_chatbot.core import db
    from agentic_chatbot.core.settings import reset_caches

    reset_caches()
    opts = db.psycopg_pool_options()
    assert opts["max_size"] == 4 and opts["min_size"] == 1 and opts["check"] is not None
    sa = db.sqlalchemy_pool_options()
    assert sa["pool_size"] + sa["max_overflow"] == 4 and sa["pool_pre_ping"] is True
    assert db.max_connections() == 12

    monkeypatch.setenv("DB_POOL_SIZE", "2")
    monkeypatch.setenv("DB_POOL_MIN", "5")                             # can't keep more than the maximum
    reset_caches()
    assert db.psycopg_pool_options()["min_size"] == 2 and db.max_connections() == 6


def test_chat_store_and_memory_use_the_shared_limits(monkeypatch):
    import langgraph.checkpoint.postgres.aio  # noqa: F401 - it uses the real pool class at import time
    import psycopg_pool

    captured = []

    class FakePool:
        check_connection = psycopg_pool.AsyncConnectionPool.check_connection

        def __init__(self, *args, **kwargs):
            captured.append(kwargs)
            raise RuntimeError("stop here")

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    import asyncio

    from agentic_chatbot.components.memory import MemoryLoader
    from agentic_chatbot.exception.exception import DatabaseException
    from agentic_chatbot.services.store import PostgresStore

    with pytest.raises(DatabaseException):
        asyncio.run(PostgresStore("postgresql://u:p@localhost:1/db").init())
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(MemoryLoader()._postgres("postgresql://u:p@localhost:1/db"))
    assert [c["max_size"] for c in captured] == [4, 4] and all(c["min_size"] == 1 for c in captured)
    assert {c["name"] for c in captured} == {"chat-store", "langgraph-memory"}


# --- lazy imports -----------------------------------------------------------------------------------------

def test_importing_the_app_loads_no_heavy_libraries():
    """pandas, DuckDB, numpy and the reranker load on first use, not at start (measured: scripts/measure.py)."""
    code = ("import sys, agentic_chatbot.api.app as a; a.create_app(); "
            "heavy = [m for m in ('pandas','duckdb','numpy','flashrank','onnxruntime','torch','sentence_transformers',"
            "'fpdf','openpyxl','sqlalchemy','langchain_postgres') if m in sys.modules]; print(','.join(heavy))")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    loaded = (out.stdout.strip().splitlines() or [""])[-1]
    assert loaded == "", f"loaded at start: {loaded}"


# --- settings cache race ----------------------------------------------------------------------------------

def test_a_slow_settings_read_cannot_undo_a_reset(monkeypatch):
    """A thread that started reading settings before a reset used to store its stale copy after it."""
    from agentic_chatbot.core import settings as s

    started, release = threading.Event(), threading.Event()
    real = s.Settings

    class SlowSettings(real):  # type: ignore[misc, valid-type]
        def __init__(self, **kw):
            super().__init__(**kw)
            if threading.current_thread().name == "slow-reader":
                started.set()
                release.wait(5)

    monkeypatch.setattr(s, "Settings", SlowSettings)
    monkeypatch.setenv("LLM_PROVIDER", "demo")
    s.reset_caches()
    reader = threading.Thread(target=s.get_settings, name="slow-reader")
    reader.start()
    started.wait(5)                                   # the slow read has the old environment
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    s.reset_caches()
    assert s.get_settings().llm_provider == "claude"
    release.set()
    reader.join(5)
    time.sleep(0.01)
    assert s.get_settings().llm_provider == "claude"  # the late, stale result didn't win


# --- measure.py ------------------------------------------------------------------------------------------

def test_measure_script_reports_every_stage(tmp_path):
    out = tmp_path / f"m-{uuid.uuid4().hex[:6]}.json"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "measure.py"), "--runs", "1", "--json", str(out)],
                          env=env, cwd=ROOT, capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-2000:]
    import json

    data = json.loads(out.read_text(encoding="utf-8"))
    for stage in ("import", "create_app", "startup", "first_use"):
        assert data[stage]["rss_mb"] > 0 and data[stage]["s"] >= 0
    assert "pandas" not in data["startup"]["loaded"] and "pandas" in data["first_use"]["loaded"]


def test_measure_overrides_win_over_dotenv_in_the_child(monkeypatch):
    """The child reloads .env and refreshes the variables marked as coming from it: the profile's own values
    (FILE_STORAGE=local for the offline run) must not be in that mark, or a developer's .env undoes them."""
    import importlib.util

    from agentic_chatbot.core import settings as s

    spec = importlib.util.spec_from_file_location("measure_script", ROOT / "scripts" / "measure.py")
    measure = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(measure)
    assert measure._OWNED_ENV == s._OWNED_ENV

    seen: dict = {}

    def fake_run(cmd, env=None, **kwargs):
        seen.update(env)
        raise SystemExit("stop after capturing the environment")

    monkeypatch.setenv(s._OWNED_ENV, "FILE_STORAGE,SUPABASE_URL,OPENROUTER_API_KEY")
    monkeypatch.setattr(measure.subprocess, "run", fake_run)
    with pytest.raises(SystemExit):
        measure.run_local(1, "offline")
    assert seen["FILE_STORAGE"] == "local"
    owned = seen[s._OWNED_ENV].split(",")
    assert "FILE_STORAGE" not in owned
    assert "SUPABASE_URL" in owned and "OPENROUTER_API_KEY" in owned  # untouched keys still refresh from .env


# --- real Postgres (TEST_DB_URI) --------------------------------------------------------------------------

TEST_DB_URI = os.environ.get("TEST_DB_URI", "")
needs_pg = pytest.mark.skipif(not TEST_DB_URI, reason="set TEST_DB_URI to a throwaway Postgres database")


@needs_pg
def test_postgres_embedding_cache_round_trip():
    layer = PostgresLayer(TEST_DB_URI, days=30)
    try:
        first = CountingEmbeddings()
        _cached(first, db=layer, signature=f"test:{uuid.uuid4().hex[:6]}").embed_documents(["ünïcode ✓", "plain"])
        sig = f"test:{uuid.uuid4().hex[:6]}"
        a = CountingEmbeddings()
        _cached(a, db=layer, signature=sig).embed_documents(["x", "y"])
        b = CountingEmbeddings()                                       # a restarted process, same table
        emb = _cached(b, db=layer, signature=sig)
        x, y = emb.embed_documents(["x", "y"])
        assert b.doc_calls == [] and emb.stats.db_hits == 2
        assert x == pytest.approx(CountingEmbeddings._vec("x", "d"))
    finally:
        layer.close()


@needs_pg
def test_postgres_pools_open_with_the_small_limits():
    import asyncio

    from agentic_chatbot.services.store import PostgresStore

    async def scenario():
        store = PostgresStore(TEST_DB_URI)
        await store.init()
        try:
            stats = store._pool.get_stats()
            ok = await store.ping()
            return stats, ok
        finally:
            await store.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        stats, ok = runner.run(scenario())
    assert ok and stats["pool_max"] == 4 and stats["pool_min"] == 1
