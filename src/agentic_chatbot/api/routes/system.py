"""Health, readiness and capability metadata."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from agentic_chatbot.api.auth import authenticate, authenticate_if_accounts, require_admin
from agentic_chatbot.components.embedding_runtime import status as embedding_status
from agentic_chatbot.components.llm_loader import describe_llm
from agentic_chatbot.components.reranker import describe as describe_reranker
from agentic_chatbot.core import tracing
from agentic_chatbot.core.healthcheck import run_checks
from agentic_chatbot.core.healthcheck import summary as health_summary
from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import current_user_id
from agentic_chatbot.integrations.registry import describe as describe_integrations
from agentic_chatbot.integrations.registry import probe_agents
from agentic_chatbot.mcp.mcp_manager import mcp_manager
from agentic_chatbot.services import user_keys
from agentic_chatbot.services.knowledge_base import get_knowledge_base
from agentic_chatbot.services.long_term_memory import long_term_enabled, memory_backend
from agentic_chatbot.services.query_rewriter import rewrite_enabled
from agentic_chatbot.services.store import get_store
from agentic_chatbot.tools.mcp_tools import get_agent_tools
from agentic_chatbot.tools.web_tool import web_search_available, web_search_provider_label

router = APIRouter(tags=["system"])


@router.get("/health")
async def health():
    """Liveness: the process is up."""
    return {"status": "ok", "time": datetime.now(UTC).isoformat()}


@router.get("/ready")
async def ready(request: Request):
    """Readiness: dependencies are usable. Returns 503 when the app can't answer."""
    llm = describe_llm()
    store_ok = await get_store().ping()
    pipeline_ok = getattr(request.app.state, "pipeline", None) is not None
    checks = {
        "pipeline": pipeline_ok,
        "llm": llm["configured"],
        "store": store_ok,
    }
    body = {
        "status": "ready" if all(checks.values()) else "degraded",
        "checks": checks,
        "llm_error": llm["error"],
        "memory_backend": getattr(request.app.state, "memory_backend", "unknown"),
        "long_term_memory_backend": memory_backend(),
        "store_backend": get_store().backend,
        "vector_backend": get_knowledge_base().backend,
        "mcp": mcp_manager.status,
    }
    return JSONResponse(body, status_code=200 if all(checks.values()) else 503)


@router.get("/api/health/services", dependencies=[Depends(authenticate), Depends(require_admin)])
async def health_services(deep: bool = False):
    """Every service the backend needs (the same checks as ``python run.py --check``).
    ``?deep=true`` also calls each model once. 503 when a required service is down."""
    results = await asyncio.to_thread(run_checks, deep, False)
    body = health_summary(results)
    return JSONResponse(body, status_code=503 if body["status"] == "fail" else 200)


@router.get("/api/meta", dependencies=[Depends(authenticate_if_accounts)])
async def meta(request: Request):
    """What this deployment can do; used by the UI. Contains no secrets."""
    settings = get_settings()
    # A user with their own API keys is answered by those, so report that model, not the server's.
    with user_keys.use_user_keys(await user_keys.load_keys(current_user_id())):
        llm = describe_llm()
    kb = get_knowledge_base()
    return {
        "app_name": settings.app_name,
        "version": settings.app_version,
        "model": llm["main"],
        "router_model": llm["router"],
        "model_source": llm["source"],  # "ui" = chosen in the model picker, "env" = from .env / config.yaml
        "model_fallback": llm["fallback"],  # providers tried next when the main one is busy (LLM_FALLBACK)
        "llm_ready": llm["configured"],
        "llm_error": llm["error"],
        "auth_required": bool(settings.api_key_set),
        "accounts": settings.accounts_enabled,
        "web_search": web_search_available(),
        "web_search_provider": web_search_provider_label(),
        "tools": [t.name for t in get_agent_tools()],
        "knowledge_base": {
            "backend": kb.backend,
            "documents": len(await kb.document_names()),
            "embeddings": embedding_status(),   # is the embedding model loaded, time limits
            "rerank": describe_reranker(),       # small cross-encoder that re-orders the passages
            "rewrite_query": rewrite_enabled(),  # follow-ups rewritten into standalone search queries
        },
        "persistence": get_store().backend,
        "memory": {
            # short-term: the conversation thread (LangGraph checkpointer); long-term: facts across chats (store)
            "short_term": getattr(request.app.state, "memory_backend", "unknown"),
            "long_term": memory_backend() if long_term_enabled() else "off",
        },
        "deep_research": web_search_available() or bool(await kb.document_names()),
        "limits": {"max_upload_mb": settings.max_upload_mb, "max_message_chars": settings.max_message_chars},
        "integrations": describe_integrations(),
        "tracing": tracing.describe(),  # LangSmith on/off, project, sample rate (core/tracing.py)
    }


@router.get("/api/integrations", dependencies=[Depends(authenticate), Depends(require_admin)])
async def integrations(refresh: bool = False):
    """Status of optional integrations. ``?refresh=true`` re-checks external agents."""
    if refresh:
        await probe_agents()
    return describe_integrations()
