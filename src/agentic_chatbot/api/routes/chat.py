"""Chat endpoints: streaming (SSE) and plain JSON."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from agentic_chatbot.api.auth import authenticate
from agentic_chatbot.api.schemas import ApproveRequest, ChatRequest, ChatResponse
from agentic_chatbot.api.security import rate_limit
from agentic_chatbot.core.context import get_request_id
from agentic_chatbot.services import connections
from agentic_chatbot.services.chat_service import ChatTurn, TurnError, prepare_resume, prepare_turn
from agentic_chatbot.services.store import get_store

router = APIRouter(tags=["chat"], dependencies=[Depends(authenticate)])


def _pipeline(request: Request):
    pipeline = getattr(request.app.state, "pipeline", None)
    if pipeline is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The assistant is still starting. Try again shortly.")
    return pipeline


async def _prepare_turn(body: ChatRequest, request: Request) -> ChatTurn:
    try:
        return await prepare_turn(
            _pipeline(request),
            get_store(),
            conversation_id=body.conversation_id,
            message=body.message,
            regenerate=body.regenerate,
            attachments=[a.model_dump() for a in body.attachments],
            mode=body.mode,
            project_id=body.project_id,
        )
    except TurnError as exc:
        raise HTTPException(exc.status, exc.message, headers=exc.headers)


async def _sse(turn: ChatTurn) -> AsyncIterator[str]:
    yield "retry: 3000\n\n"
    async for event in turn.events():
        if event["type"] == "ping":
            yield ": ping\n\n"
        else:
            yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


_SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


@router.post("/api/chat/stream", dependencies=[Depends(rate_limit)])
async def chat_stream(body: ChatRequest, request: Request) -> StreamingResponse:
    """Stream a reply as Server-Sent Events (route, reasoning steps, tokens, sources, done)."""
    turn = await _prepare_turn(body, request)
    return StreamingResponse(_sse(turn), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/api/chat/approve", dependencies=[Depends(rate_limit)])
async def chat_approve(body: ApproveRequest, request: Request) -> StreamingResponse:
    """Approve or decline the actions a paused answer is waiting on, then stream the rest of it.

    The rest streams into the same assistant message (``meta.resumed`` is true).
    """
    try:
        turn = await prepare_resume(_pipeline(request), get_store(), conversation_id=body.conversation_id,
                                    message_id=body.message_id, decisions=dict(body.decisions))
    except TurnError as exc:
        raise HTTPException(exc.status, exc.message, headers=exc.headers)
    for key in body.always_allow:
        if "/" in key and len(key) <= 200:
            connections.set_tool_setting(key, "auto")
    return StreamingResponse(_sse(turn), media_type="text/event-stream", headers=_SSE_HEADERS)


@router.post("/api/chat", response_model=ChatResponse, dependencies=[Depends(rate_limit)])
async def chat(body: ChatRequest, request: Request) -> ChatResponse:
    """Non-streaming reply. Same pipeline as the stream, returned in one JSON object."""
    turn = await _prepare_turn(body, request)
    title: str | None = None
    async for event in turn.events():
        if event["type"] == "title":
            title = event["title"]
        elif event["type"] == "error":
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"{event['message']} (request {get_request_id()})")
        elif event["type"] == "done":
            msg = event["message"]
            return ChatResponse(
                conversation_id=turn.conversation_id,
                title=title,
                message=msg,
                response=msg["content"],
                message_id=msg["id"],
                timestamp=msg["created_at"],
            )
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "No answer was produced.")


# Legacy paths used by the previous frontend and scripts.
router.add_api_route("/chat", chat, methods=["POST"], include_in_schema=False,
                     response_model=ChatResponse, dependencies=[Depends(rate_limit)])
router.add_api_route("/chat/stream", chat_stream, methods=["POST"], include_in_schema=False,
                     dependencies=[Depends(rate_limit)])
