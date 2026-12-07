"""Today's usage against the per-user limits (services/quotas.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from agentic_chatbot.api.auth import authenticate
from agentic_chatbot.services.quotas import usage_summary

router = APIRouter(prefix="/api", tags=["usage"], dependencies=[Depends(authenticate)])


@router.get("/usage")
async def get_usage() -> dict[str, Any]:
    """Messages, tokens, uploads, documents and storage used today. ``limit`` is null when there is none
    (accounts off, or the admin)."""
    return await usage_summary()
