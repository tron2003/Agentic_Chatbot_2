"""App state in the database: model choice, connections and upload-job progress.

Most tests use an in-memory stand-in for the chatbot_settings table and the
in-memory store. The last group runs against a real Postgres when TEST_DB_URI is
set (a throwaway database: the tests create and empty their own tables' rows).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

import pytest

from agentic_chatbot.core.tenancy import as_user
from agentic_chatbot.services import app_settings, connections, ingest_jobs, model_selection
from agentic_chatbot.services.ingest_jobs import RESTARTED, IngestJob, IngestJobs
from agentic_chatbot.services.store import MemoryStore, set_store

MAIN = {"provider": "groq", "model": "openai/gpt-oss-120b"}


class FakeTable:
    """Stands in for chatbot_settings: (get, put, delete) like app_settings' backend."""

    def __init__(self) -> None:
        self.rows: dict[str, object] = {}
        self.reads = 0

    def get(self, uri, key):
        self.reads += 1
        return json.loads(json.dumps(self.rows[key])) if key in self.rows else None

    def put(self, uri, key, value):
        self.rows[key] = json.loads(json.dumps(value))

    def delete(self, uri, key):
        return self.rows.pop(key, None) is not None


@pytest.fixture
def table(monkeypatch) -> FakeTable:
    fake = FakeTable()
    monkeypatch.setattr(app_settings, "database_uri", lambda: "postgresql://fake/db")
    app_settings.set_backend((fake.get, fake.put, fake.delete))
    yield fake
    app_settings.set_backend(None)


# --- which backend ------------------------------------------------------------------------------------

def test_without_a_database_the_json_files_are_used():
    assert not app_settings.uses_database()
    model_selection.save_selection(MAIN, None)
    assert model_selection.selection_path().is_file()
    assert model_selection.load_selection()["main"] == MAIN


def test_production_never_silently_falls_back_to_files(monkeypatch):
    from agentic_chatbot.core import db
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("DB_URI", "postgresql://u:p@unreachable.invalid:5432/x")
    monkeypatch.setenv("ENVIRONMENT", "production")
    reset_caches()
    monkeypatch.setattr(app_settings, "check_postgres", lambda uri: "unreachable")
    assert app_settings.database_uri() is not None      # production: use it, and fail loudly
    monkeypatch.setenv("ENVIRONMENT", "development")
    reset_caches()
    assert app_settings.database_uri() is None          # development: fall back to the files
    db.reset_postgres_check()


# --- model choice ---------------------------------------------------------------------------------------

def test_model_choice_lives_in_the_table_not_a_file(table):
    model_selection.save_selection(MAIN, None)
    assert not model_selection.selection_path().exists()
    assert table.rows["model_selection"]["main"] == MAIN
    app_settings.reset_cache()                          # a restarted server, or another copy of the app
    assert model_selection.load_selection()["main"] == MAIN


def test_an_existing_json_choice_is_copied_in_once(table):
    path = model_selection.selection_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"main": MAIN, "router": None, "env_provider": "demo"}), encoding="utf-8")
    assert model_selection.load_selection()["main"] == MAIN
    assert table.rows["model_selection"]["main"] == MAIN


def test_reset_removes_the_row_and_the_old_file(table):
    path = model_selection.selection_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"main": MAIN, "router": None}), encoding="utf-8")
    model_selection.load_selection()
    assert model_selection.clear_selection() is True
    assert "model_selection" not in table.rows and not path.exists()
    app_settings.reset_cache()
    assert model_selection.load_selection() is None     # the old file doesn't come back


def test_reads_are_cached_and_refreshed_in_the_background(table, monkeypatch):
    model_selection.save_selection(MAIN, None)
    reads = table.reads
    for _ in range(50):
        model_selection.load_selection()
    assert table.reads == reads                         # 50 chat turns, no database reads

    # Another copy of the app changes the model.
    table.rows["model_selection"] = {"main": {"provider": "gemini", "model": "gemini-2.5-flash"}, "router": None,
                                     "env_provider": "demo"}
    monkeypatch.setattr(app_settings, "CACHE_SECONDS", 0.0)
    assert model_selection.load_selection()["main"] == MAIN   # stale value at once, refresh started
    deadline = time.monotonic() + 2
    while model_selection.load_selection()["main"]["provider"] != "gemini" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert model_selection.load_selection()["main"]["provider"] == "gemini"


def test_a_failed_refresh_keeps_serving_the_last_value(table, monkeypatch):
    model_selection.save_selection(MAIN, None)

    def down(uri, key):
        raise RuntimeError("database down")

    app_settings._backend = (down, table.put, table.delete)
    monkeypatch.setattr(app_settings, "CACHE_SECONDS", 0.0)
    for _ in range(3):
        assert model_selection.load_selection()["main"] == MAIN
        time.sleep(0.02)


# --- connections ----------------------------------------------------------------------------------------

def _server(token: str) -> dict:
    return {"transport": "http", "url": "https://notes.example/mcp", "headers": {"Authorization": token},
            "enabled": True}


def test_connections_are_stored_encrypted(table):
    data = connections.load()
    data["servers"]["notes"] = _server("Bearer s3cret-token")
    connections.save(data)
    stored = table.rows["connections"]
    assert set(stored) == {"sealed"} and "s3cret-token" not in json.dumps(stored)
    app_settings.reset_cache()
    assert connections.load()["servers"]["notes"]["headers"]["Authorization"] == "Bearer s3cret-token"


def test_tool_settings_round_trip_and_callers_cannot_corrupt_the_cache(table):
    connections.set_tool_setting("github/create_issue", "ask")
    mine = connections.load()
    mine["tools"]["github/create_issue"] = "auto"       # edited but never saved
    assert connections.tool_settings() == {"github/create_issue": "ask"}


def test_existing_connections_file_is_copied_in_encrypted(table):
    path = connections.connections_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"servers": {"notes": _server("Bearer old")}, "tools": {"x/y": "off"}}), encoding="utf-8")
    assert connections.load()["tools"] == {"x/y": "off"}
    assert "Bearer old" not in json.dumps(table.rows["connections"])


def test_unreadable_sealed_value_is_ignored_not_fatal(table, monkeypatch):
    connections.set_tool_setting("x/y", "off")
    from agentic_chatbot.services import user_keys

    monkeypatch.setattr(user_keys, "decrypt", lambda token: None)   # USER_KEYS_SECRET changed
    app_settings.reset_cache()
    assert connections.load() == {"servers": {}, "file_servers": {}, "tools": {}}


# --- upload jobs ----------------------------------------------------------------------------------------

@pytest.fixture
def mem_store():
    store = MemoryStore()
    set_store(store)
    yield store
    set_store(None)


def _run(coro):
    return asyncio.run(coro)


def test_another_copy_of_the_app_sees_the_job(mem_store, tmp_path):
    async def scenario():
        here = IngestJobs()
        path = tmp_path / "notes.md"
        path.write_text("# Notes\n\nKestrel limit is 7 MB.", encoding="utf-8")
        job = here.start(path, "notes.md", path.stat().st_size)
        await here.wait(job.id)
        await here.shutdown()
        there = IngestJobs()                            # the poll lands on another copy
        return job, await there.lookup(job.id)

    job, seen = _run(scenario())
    assert seen is not None and seen.status == "done" and seen.document["name"] == "notes.md"
    assert seen.percent == 100 and job.id == seen.id


def test_a_job_whose_server_died_is_reported_as_failed(mem_store):
    old = time.time() - ingest_jobs.STALE_SECONDS - 5
    _run(mem_store.save_job(IngestJob(id="j1", name="big.pdf", size_bytes=1, status="embedding", done=3,
                                      total=10, owner_id="local", updated_at=old).record()))
    seen = _run(IngestJobs().lookup("j1"))
    assert seen.status == "error" and seen.error == RESTARTED


def test_a_queued_job_waiting_its_turn_is_not_called_lost_too_early(mem_store):
    waited = time.time() - ingest_jobs.STALE_SECONDS - 5    # past the running limit, within the queued one
    _run(mem_store.save_job(IngestJob(id="j2", name="next.pdf", size_bytes=1, status="queued",
                                      owner_id="local", updated_at=waited).record()))
    assert _run(IngestJobs().lookup("j2")).status == "queued"


def test_other_users_jobs_stay_invisible(mem_store):
    _run(mem_store.save_job(IngestJob(id="j3", name="ann.pdf", size_bytes=1, owner_id="ann").record()))

    async def as_bob():
        with as_user("bob"):
            return await IngestJobs().lookup("j3")

    assert _run(as_bob()) is None


def test_failed_before_start_is_recorded_too(mem_store):
    async def scenario():
        jobs = IngestJobs()
        job = jobs.failed("virus.exe", 10, ".exe isn't supported.")
        await jobs.shutdown()                           # waits for the background write
        return job

    job = _run(scenario())
    assert _run(mem_store.get_job(job.id))["status"] == "error"


def test_old_finished_jobs_are_pruned(mem_store):
    _run(mem_store.save_job(IngestJob(id="old", name="a", size_bytes=1, status="done",
                                      updated_at=time.time() - 7200).record()))
    _run(mem_store.save_job(IngestJob(id="new", name="b", size_bytes=1, status="done").record()))
    assert _run(mem_store.delete_jobs_before(time.time() - ingest_jobs.KEEP_FINISHED_SECONDS)) == 1
    assert _run(mem_store.get_job("new")) is not None


def test_status_api_falls_back_to_the_store(client):
    job = client.post("/api/documents/jobs",
                      files=[("files", ("notes.md", b"# Notes\n\nKestrel limit is 7 MB.", "text/markdown"))]).json()["jobs"][0]
    for _ in range(200):
        status = client.get("/api/documents/jobs", params={"ids": job["id"]}).json()["jobs"]
        if status and status[0]["status"] == "done":
            break
        time.sleep(0.02)
    ingest_jobs.reset_ingest_jobs()                     # this copy forgot it (a restart, or another copy)
    again = client.get("/api/documents/jobs", params={"ids": job["id"]}).json()
    assert again["missing"] == [] and again["jobs"][0]["status"] == "done"


# --- real Postgres (TEST_DB_URI) --------------------------------------------------------------------------

TEST_DB_URI = os.environ.get("TEST_DB_URI", "")
needs_pg = pytest.mark.skipif(not TEST_DB_URI, reason="set TEST_DB_URI to a throwaway Postgres database")


@needs_pg
def test_postgres_settings_round_trip():
    key = f"test_{uuid.uuid4().hex[:8]}"
    value = {"main": MAIN, "router": None, "note": "ünïcode ✓"}
    app_settings._db_put(TEST_DB_URI, key, value)
    assert app_settings._db_get(TEST_DB_URI, key) == value
    app_settings._db_put(TEST_DB_URI, key, {"v": 2})                 # upsert
    assert app_settings._db_get(TEST_DB_URI, key) == {"v": 2}
    assert app_settings._db_delete(TEST_DB_URI, key) is True
    assert app_settings._db_get(TEST_DB_URI, key) is None


@needs_pg
def test_postgres_jobs_round_trip():
    from agentic_chatbot.services.store import PostgresStore

    async def scenario():
        store = PostgresStore(TEST_DB_URI)
        await store.init()
        try:
            job = IngestJob(id=uuid.uuid4().hex[:12], name="ü.pdf", size_bytes=5, status="embedding",
                            done=2, total=8, owner_id="ann", updated_at=time.time() - 7200)
            await store.save_job(job.record())
            back = await store.get_job(job.id)
            job.status, job.updated_at = "done", time.time()
            await store.save_job(job.record())
            after = await store.get_job(job.id)
            pruned = await store.delete_jobs_before(time.time() - 3600)
            kept = await store.get_job(job.id)
            await store.delete_user("ann")
            gone = await store.get_job(job.id)
            return back, after, pruned, kept, gone
        finally:
            await store.close()

    # psycopg's async mode needs the selector loop on Windows (the app sets the same policy).
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        back, after, pruned, kept, gone = runner.run(scenario())
    assert back["name"] == "ü.pdf" and back["done"] == 2
    assert after["status"] == "done"
    assert kept is not None                    # updated an hour later than the cutoff
    assert gone is None                        # account deletion takes its jobs too
    assert pruned >= 0


@needs_pg
def test_postgres_user_keys_and_account_deletion():
    """The Phase 1 SQL (own API keys, deleting a user) that had only run against the in-memory store."""
    from agentic_chatbot.services.store import PostgresStore

    user = f"u_{uuid.uuid4().hex[:8]}"

    async def scenario():
        store = PostgresStore(TEST_DB_URI)
        await store.init()
        try:
            await store.set_user_key(user, "groq", "cipher-1", "ab12", "openai/gpt-oss-120b")
            await store.set_user_key(user, "gemini", "cipher-2", "cd34", "gemini-2.5-flash")
            await store.set_user_key(user, "groq", "cipher-3", "ef56", "openai/gpt-oss-20b")   # replace
            keys = await store.list_user_keys(user)
            removed = await store.delete_user_key(user, "gemini")
            await store.add_usage(user, __import__("datetime").date(2026, 12, 9), messages=2, tokens=50)
            usage_rows = await store.delete_usage(user)
            had_row = await store.delete_user(user)       # no users row: keys still go, returns False
            left = await store.list_user_keys(user)
            return keys, removed, usage_rows, had_row, left
        finally:
            await store.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        keys, removed, usage_rows, had_row, left = runner.run(scenario())
    assert [(k["provider"], k["ciphertext"], k["model"]) for k in keys] == [
        ("groq", "cipher-3", "openai/gpt-oss-20b"), ("gemini", "cipher-2", "gemini-2.5-flash")]
    assert removed is True and usage_rows == 1 and had_row is False and left == []


@needs_pg
def test_postgres_failed_regeneration_restores_only_its_own_checkpoint(monkeypatch):
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    from agentic_chatbot.nodes import chat_node
    from agentic_chatbot.pipelines.chatbot_pipeline import ChatbotPipeline

    class BrokenWriter:
        async def ainvoke(self, messages, config):
            raise RuntimeError("interrupted model")

    async def scenario():
        conv = uuid.uuid4().hex
        config = {"configurable": {"thread_id": conv}}
        async with AsyncPostgresSaver.from_conn_string(TEST_DB_URI) as saver:
            await saver.setup()
            pipeline = ChatbotPipeline(checkpointer=saver)
            try:
                first = [e async for e in pipeline.stream(conv, "Hello")]
                original = next(e["content"] for e in first if e["type"] == "answer")
                checkpoint, head = await pipeline.regeneration_checkpoints(conv)
                monkeypatch.setattr(chat_node, "get_llm", lambda role: BrokenWriter())
                with pytest.raises(RuntimeError, match="interrupted model"):
                    async for _ in pipeline.stream(conv, checkpoint_id=checkpoint, regeneration_id="attempt"):
                        pass
                await pipeline.restore_regeneration(conv, head, "other")
                latest = await pipeline.workflow.aget_state(config)
                assert latest.metadata["regeneration_id"] == "attempt"
                await pipeline.restore_regeneration(conv, head, "attempt")
                restored = await pipeline.workflow.aget_state(config)
                assert [m.content for m in restored.values["messages"]] == ["Hello", original]
            finally:
                await saver.adelete_thread(conv)

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(scenario())


@needs_pg
def test_postgres_regeneration_replaces_only_the_expected_answer():
    from agentic_chatbot.services.store import PostgresStore

    async def scenario():
        store = PostgresStore(TEST_DB_URI)
        await store.init()
        conv, old, new = (uuid.uuid4().hex for _ in range(3))
        try:
            await store.create_conversation(conv, "Test")
            await store.add_message(conv, old, "assistant", "Previous")
            saved = await store.replace_last_assistant(conv, old, new, "Replacement", {"route": "chat"})
            assert saved["id"] == new and saved["content"] == "Replacement"
            assert await store.replace_last_assistant(conv, old, uuid.uuid4().hex, "Stale", {}) is None
            assert await store.get_messages(conv) == [saved]
        finally:
            await store.delete_conversation(conv)
            await store.close()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(scenario())
