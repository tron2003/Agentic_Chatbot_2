"""Test setup: every test runs against the scripted demo model, fake embeddings,
in-memory stores and no MCP servers, so the suite needs no keys or services."""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

os.environ.update(
    {
        "ENVIRONMENT": "development",
        "LLM_PROVIDER": "demo",
        "ROUTER_PROVIDER": "",
        "EMBEDDING_PROVIDER": "fake",
        "ENABLE_MCP": "false",
        "SERVE_FRONTEND": "false",
        "DB_URI": "",
        "VECTOR_DB_URI": "",
        "TAVILY_API_KEY": "",
        "WEB_SEARCH_PROVIDER": "off",  # never reach the internet from tests
        "OLLAMA_AUTOSTART": "false",   # never start processes from tests
        "RAG_RERANK": "false",
        "HEALTHCHECK_ON_START": "false",  # no health table printed by every test app         # never download reranker models from tests (tests switch it on with a fake)
        "API_KEYS": "",
        "AUTH_ENABLED": "false",       # accounts off unless a test turns them on (a developer's .env may say true)
        "RATE_LIMIT_PER_MINUTE": "1000",
        "DEMO_TOKEN_DELAY": "0",
        "HOLD_ANSWER_DRAFTS": "false",
        "LOG_LEVEL": "WARNING",
        "INTEGRATIONS_CONFIG_PATH": str(ROOT / "tests" / "_no_integrations.yaml"),
        # Never send real email or touch a real bucket, whatever a developer's .env holds. Set here, before .env
        # loads, so .env never "owns" them: owned variables are refreshed from the file, also in subprocesses
        # such as scripts/measure.py, which then wrote to the real Supabase bucket (11 Dec).
        "BREVO_API_KEY": "",
        "SMTP_HOST": "",
        "FILE_STORAGE": "local",
        "SUPABASE_URL": "",
        "SUPABASE_SERVICE_KEY": "",
        # Never send traces from tests (tests switch tracing on with a recording tracer instead).
        "TRACING": "off",
        "LANGSMITH_API_KEY": "",
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
    }
)


@pytest.fixture(autouse=True)
def _fresh_state(tmp_path, monkeypatch):
    """Isolate settings caches, stores, vector store and rate limiter per test."""
    from agentic_chatbot.api.security import limiter
    from agentic_chatbot.components.embedding_runtime import reset_warm_state
    from agentic_chatbot.components.llm_loader import reset_llm_cache
    from agentic_chatbot.components.reranker import reset_reranker
    from agentic_chatbot.components.vector_store_loader import reset_vector_store
    from agentic_chatbot.core.db import reset_postgres_check
    from agentic_chatbot.core.settings import reset_caches
    from agentic_chatbot.integrations.config import reset_integrations
    from agentic_chatbot.mcp.mcp_manager import mcp_manager
    from agentic_chatbot.services import app_settings, knowledge_base, long_term_memory, store
    from agentic_chatbot.services.file_storage import reset_file_storage
    from agentic_chatbot.services.ingest_jobs import reset_ingest_jobs
    from agentic_chatbot.services.spreadsheets import reset_sync_state

    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    # Never touch a real Supabase bucket from tests, whatever .env says.
    monkeypatch.setenv("FILE_STORAGE", "local")
    reset_file_storage()
    reset_sync_state()
    app_settings.set_backend(None)  # also clears the settings cache
    from agentic_chatbot.api.middleware import reset_security_headers

    reset_security_headers()
    from agentic_chatbot.core import tracing

    tracing.reset()
    # Never read or write the real model picker choice from tests.
    monkeypatch.setenv("MODEL_SELECTION_PATH", str(tmp_path / "model_selection.json"))
    monkeypatch.setenv("CONNECTIONS_PATH", str(tmp_path / "connections.json"))
    reset_caches()
    reset_integrations()
    reset_llm_cache()
    reset_vector_store()
    reset_postgres_check()
    limiter.reset()
    reset_reranker()
    reset_warm_state()
    reset_ingest_jobs()
    mcp_manager.servers.clear()
    store.set_store(None)
    long_term_memory.set_memory_store(None)
    knowledge_base.get_knowledge_base()._invalidate()
    yield
    reset_caches()
    reset_integrations()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from agentic_chatbot.api.app import create_app

    with TestClient(create_app()) as c:
        yield c


def parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        if data:
            events.append(json.loads(data))
    return events


@pytest.fixture
def stream(client):
    def _stream(body: dict, headers: dict | None = None) -> list[dict]:
        with client.stream("POST", "/api/chat/stream", json=body, headers=headers or {}) as res:
            assert res.status_code == 200, res.read()
            assert res.headers["content-type"].startswith("text/event-stream")
            return parse_sse(res.read().decode())

    return _stream
