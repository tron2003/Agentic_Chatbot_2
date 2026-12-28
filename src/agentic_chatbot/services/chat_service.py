"""
One chat turn: persist the question, stream the pipeline, persist the answer.

``ChatTurn.events()`` is shared by the SSE endpoint and the JSON endpoint, so
both behave identically. Protocol events added at this layer:

    {"type": "meta", "conversation_id", "message_id", "user_message_id", "is_new"}
    {"type": "title", "conversation_id", "title"}
    {"type": "done", "message": {...stored assistant message...}}
    {"type": "error", "code", "message", "request_id"}
    {"type": "ping"}                             # heartbeat for proxies

Approval step: when the agent pauses before an act tool, the pipeline sends
``approval_required``; the turn stores the message with ``metadata.pending_approval``
and ends with ``done``. ``prepare_resume()`` continues it: the rest of the answer
streams into the same message, and ``metadata.approvals`` records each decision.
Only web turns pause (``interactive``); the OpenAI-compatible API and the MCP server
have nobody to approve, so act tools are declined there.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from anyio import CancelScope
from langchain_core.messages import HumanMessage

from agentic_chatbot.components.llm_loader import describe_llm, get_llm
from agentic_chatbot.core import tracing
from agentic_chatbot.core.context import get_request_id
from agentic_chatbot.core.scope import build_scope
from agentic_chatbot.core.tenancy import current_user_id
from agentic_chatbot.exception.exception import CustomException
from agentic_chatbot.integrations.webhooks import emit_event
from agentic_chatbot.pipelines.chatbot_pipeline import ChatbotPipeline
from agentic_chatbot.prompts.summary_prompt import TITLE_PROMPT
from agentic_chatbot.services import quotas, user_keys
from agentic_chatbot.services.identity_guard import ROUTERS
from agentic_chatbot.services.store import ChatStore
from agentic_chatbot.utils.message_builder import message_text, strip_think

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 15.0
_background: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    """Run work that must finish even if the client disconnects (outside the request's cancel scope)."""
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def fallback_title(text: str) -> str:
    text = " ".join(text.split())
    return (text[:57] + "…") if len(text) > 58 else (text or "New chat")


async def generate_title(message: str) -> str:
    try:
        response = await asyncio.wait_for(
            get_llm("router").ainvoke([HumanMessage(content=TITLE_PROMPT.format(message=message[:1500]))]),
            timeout=12,
        )
        title = strip_think(message_text(response.content)).strip().strip("\"'`.").splitlines()[0]
        title = re.sub(r"^(title:\s*)", "", title, flags=re.I).strip()
        return title[:80] if title else fallback_title(message)
    except Exception as exc:
        logger.info("Title generation failed (%s); using fallback", exc)
        return fallback_title(message)


def public_error(exc: BaseException) -> dict[str, str]:
    """Map an exception to a user-facing message. Internal details stay in the logs."""
    if isinstance(exc, CustomException):
        return {"code": exc.error_code, "message": exc.public_message}
    name = type(exc).__name__
    text = str(exc).lower()
    if "AuthenticationError" in name or "PermissionDenied" in name or "401" in text and "auth" in text:
        return {"code": "LLM_AUTH", "message": "The model provider rejected the API key. Check the key in .env."}
    if "RateLimit" in name or "429" in text or "overloaded" in text:
        return {"code": "LLM_RATE_LIMIT", "message": "The model provider is busy or rate limiting. Wait a moment and try again."}
    if "NotFound" in name and "model" in text:
        return {"code": "LLM_MODEL_NOT_FOUND", "message": "The configured model wasn't found. Check model_name in config/config.yaml."}
    if "Connect" in name or "Timeout" in name or isinstance(exc, (ConnectionError, TimeoutError)):
        return {"code": "LLM_UNREACHABLE", "message": "Couldn't reach the model provider. Check the network, or OLLAMA_BASE_URL for local models."}
    if "BadRequest" in name and ("context" in text or "too long" in text or "tokens" in text):
        return {"code": "LLM_CONTEXT", "message": "The conversation is too long for the model. Start a new chat."}
    return {"code": "INTERNAL_ERROR", "message": "Something went wrong while generating the answer."}


class _Accumulator:
    def __init__(self) -> None:
        self.draft = ""
        self.answer: str | None = None
        self.route: str | None = None
        self.route_reason: str | None = None
        self.steps: dict[str, dict] = {}
        self.sources: list[dict] = []
        self.pending: list[dict] | None = None  # actions waiting for approval
        self.served_model: str | None = None  # the model a router (openrouter/free) picked for this answer
        # After a fallback: the provider that stood in, and the ones that couldn't answer (components/resilient_llm.py)
        self.served_provider: str | None = None
        self.fallback_from: list[str] = []
        self.fallback_why: list[str] = []  # "groq: rate_limit": why each one didn't answer
        self.claim_check: dict | None = None  # Deep research: figures checked against their sources

    @classmethod
    def from_message(cls, message: dict) -> _Accumulator:
        """Carry on from a stored (paused) message: keep its route, timeline and sources."""
        acc = cls()
        meta = message.get("metadata") or {}
        acc.route, acc.route_reason = meta.get("route"), meta.get("route_reason")
        acc.steps = {s["id"]: s for s in meta.get("steps") or [] if isinstance(s, dict) and s.get("id")}
        acc.sources = list(meta.get("sources") or [])
        return acc

    def apply(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "token":
            self.draft += ev.get("text", "")
        elif kind == "draft_reset":
            self.draft = ""
        elif kind == "route":
            self.route, self.route_reason = ev.get("route"), ev.get("reason")
        elif kind == "step":
            s = ev["step"]
            self.steps[s["id"]] = {**self.steps.get(s["id"], {}), **s}
        elif kind == "sources":
            self.sources = list(ev.get("items") or [])
        elif kind == "claim_check":
            self.claim_check = {k: v for k, v in ev.items() if k != "type"}
        elif kind == "answer":
            self.answer = ev.get("content") or ""
            self.route = self.route or ev.get("route")
            self.served_model = ev.get("served_model") or self.served_model
            if ev.get("fallback_from"):
                self.served_provider = ev.get("served_provider")
                self.fallback_from = list(ev["fallback_from"])
                self.fallback_why = list(ev.get("fallback_why") or [])
        elif kind == "approval_required":
            self.pending = list(ev.get("actions") or [])
            for action in self.pending:
                if action.get("id") in self.steps:
                    self.steps[action["id"]]["status"] = "waiting"

    @property
    def content(self) -> str:
        return self.answer if self.answer is not None else self.draft


class ChatTurn:
    def __init__(self, pipeline: ChatbotPipeline, store: ChatStore, *, conversation_id: str, is_new: bool,
                 message: str | None, model_message: str | None, user_message_id: str | None,
                 checkpoint_id: str | None = None, source: str = "web", mode: str = "auto",
                 replacing_id: str | None = None, previous_head: dict[str, Any] | None = None,
                 user_id: str | None = None, resume: dict[str, str] | None = None, prior: dict | None = None,
                 project_id: str | None = None, own_keys: tuple[user_keys.UserKey, ...] = ()):
        self.pipeline = pipeline
        self.store = store
        self.conversation_id = conversation_id
        self.is_new = is_new
        self.message = message
        self.model_message = model_message
        self.user_message_id = user_message_id
        self.checkpoint_id = checkpoint_id
        self.replacing_id = replacing_id
        self.previous_head = previous_head
        self.source = source
        self.mode = mode
        self.user_id = user_id
        self.resume = resume
        self.prior = prior
        self.project_id = project_id
        self.interactive = source == "web"
        self.assistant_id = prior["id"] if prior else f"msg_{uuid.uuid4().hex[:20]}"
        # Who pays for this turn's tokens: captured now, since the stream may finish in another task.
        self.owner_id = current_user_id()
        # The user's own API keys, if any: set again when the stream starts, since it may run in another task.
        self.own_keys = own_keys
        self.usage = quotas.UsageCounter()
        self._usage_recorded = False
        self.trace: tracing.TurnTrace | None = None  # set when the turn starts, if this turn is traced

    def _approvals(self) -> list[dict]:
        """Decisions so far for this message: earlier ones plus the ones being resumed now."""
        meta = (self.prior or {}).get("metadata") or {}
        log = list(meta.get("approvals") or [])
        if self.resume is not None:
            for action in (meta.get("pending_approval") or {}).get("actions") or []:
                log.append({k: action.get(k) for k in ("id", "tool", "title", "server", "args")}
                           | {"decision": self.resume.get(action.get("id"), "decline")})
        return log

    def _metadata(self, acc: _Accumulator, started: float, **extra: Any) -> dict[str, Any]:
        llm = describe_llm()
        prior_meta = (self.prior or {}).get("metadata") or {}
        elapsed = int((time.perf_counter() - started) * 1000) + int(prior_meta.get("elapsed_ms") or 0)
        approvals = self._approvals()
        return {
            "route": acc.route,
            "route_reason": acc.route_reason,
            "steps": [s for s in acc.steps.values() if s.get("kind") != "route"],
            "sources": acc.sources,
            "elapsed_ms": elapsed,
            "model": llm["main"]["model"],
            # Routers pick the model per message, and the fallback chain may hand it to another provider:
            # keep the one that wrote this answer.
            **({"served_model": acc.served_model}
               if acc.served_model and (llm["main"]["model"].lower() in ROUTERS or acc.fallback_from) else {}),
            **({"served_provider": acc.served_provider, "fallback_from": acc.fallback_from,
                **({"fallback_why": acc.fallback_why} if acc.fallback_why else {})}
               if acc.fallback_from else {}),
            # Tokens the providers reported for this turn, with the share their prompt caches served.
            **({"usage": usage} if (usage := self.usage.summary()) else {}),
            **({"claim_check": acc.claim_check} if acc.claim_check else {}),
            "request_id": get_request_id(),
            # The LangSmith trace of this answer (core/tracing.py): search the project for this run id.
            **({"trace_id": self.trace.run_id} if self.trace else {}),
            "source": self.source,
            **({"mode": self.mode} if self.mode != "auto" else {}),
            **({"approvals": approvals} if approvals else {}),
            **({"pending_approval": {"actions": acc.pending}} if acc.pending else {}),
            **extra,
        }

    async def _restore_regeneration(self) -> None:
        if not self.previous_head or not self.replacing_id:
            return
        try:
            history = await self.store.get_messages(self.conversation_id)
            if history and history[-1]["id"] == self.replacing_id:
                await self.pipeline.restore_regeneration(self.conversation_id, self.previous_head, self.assistant_id)
        except Exception:
            logger.exception("Could not restore conversation memory after regeneration")

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        user_keys.set_user_keys(self.own_keys)  # before the pipeline and title tasks copy this context
        self.trace = tracing.start_turn(conversation_id=self.conversation_id, source=self.source, mode=self.mode,
                                        user_id=self.owner_id, resumed=self.resume is not None,
                                        regenerated=self.message is None and self.resume is None)
        started = time.perf_counter()
        acc = _Accumulator.from_message(self.prior) if self.prior else _Accumulator()
        queue: asyncio.Queue = asyncio.Queue()
        sentinel = object()
        settled = False

        yield {
            "type": "meta",
            "conversation_id": self.conversation_id,
            "message_id": self.assistant_id,
            "user_message_id": self.user_message_id,
            "is_new": self.is_new,
            **({"resumed": True} if self.resume is not None else {}),
        }

        async def produce() -> None:
            try:
                scope = await build_scope(self.project_id)
                async for ev in self.pipeline.stream(self.conversation_id, self.model_message, self.checkpoint_id,
                                                     mode=self.mode, user_id=self.user_id,
                                                     interactive=self.interactive, resume=self.resume, scope=scope,
                                                     callbacks=[self.usage], trace=self.trace,
                                                     regeneration_id=self.assistant_id if self.replacing_id else None):
                    await queue.put(ev)
                await queue.put(sentinel)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await queue.put(exc)

        producer = asyncio.create_task(produce())
        title_task = asyncio.create_task(generate_title(self.message)) if self.is_new and self.message else None

        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield {"type": "ping"}
                    continue
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    logger.error("Chat turn failed", exc_info=item)
                    err = public_error(item)
                    if self.replacing_id:
                        await self._restore_regeneration()
                    elif acc.content.strip():
                        await self._persist(acc, started, failed=True)
                    settled = True
                    yield {"type": "error", **err, "request_id": get_request_id()}
                    return
                acc.apply(item)
                if item.get("type") != "answer":
                    yield item

            title: str | None = None
            if title_task:
                try:
                    title = await asyncio.wait_for(title_task, timeout=12)
                except Exception:
                    title = fallback_title(self.message or "")
                await self.store.rename_conversation(self.conversation_id, title)
                yield {"type": "title", "conversation_id": self.conversation_id, "title": title}
                emit_event("conversation.created", {"conversation_id": self.conversation_id, "title": title,
                                                    "source": self.source})

            if self.replacing_id:
                if not (acc.answer or "").strip() and not acc.pending:
                    await self._restore_regeneration()
                    settled = True
                    yield {"type": "error", "code": "EMPTY_ANSWER", "message": "No new answer was produced."}
                    return
                stored = await self.store.replace_last_assistant(
                    self.conversation_id, self.replacing_id, self.assistant_id, acc.content.strip(), self._metadata(acc, started)
                )
                if stored is None:
                    settled = True  # A newer turn owns the conversation.
                    yield {"type": "error", "code": "STALE_TURN", "message": "The conversation changed. Please reopen it."}
                    return
            else:
                stored = await self._persist(acc, started)
            settled = True
            await self._record_usage()
            yield {"type": "done", "message": stored}
            if acc.pending:
                return  # answer.completed fires once the paused answer is finished
            if title is None:
                conv = await self.store.get_conversation(self.conversation_id)
                title = conv["title"] if conv else None
            emit_event("answer.completed", {
                "conversation_id": self.conversation_id,
                "message_id": stored["id"],
                "title": title,
                "question": self.message,
                "route": acc.route,
                "content": stored["content"],
                "sources": acc.sources,
                "elapsed_ms": stored["metadata"].get("elapsed_ms"),
                "source": self.source,
            })
        finally:
            if not producer.done():
                producer.cancel()
            if title_task and not title_task.done():
                title_task.cancel()
            if self.replacing_id and not settled:
                # Finish cancellation writes before recovery, even on an SSE disconnect.
                with CancelScope(shield=True):
                    await asyncio.gather(producer, return_exceptions=True)
                    await self._restore_regeneration()
            elif not settled and acc.content.strip():
                # Client stopped the generation: keep what was produced so far.
                _spawn(self._persist(acc, started, stopped=True))
            if self.usage.tokens and not self._usage_recorded:
                self._usage_recorded = True
                _spawn(quotas.record_tokens(self.owner_id, self.usage.tokens))

    async def _record_usage(self) -> None:
        if self.usage.tokens and not self._usage_recorded:
            self._usage_recorded = True
            await quotas.record_tokens(self.owner_id, self.usage.tokens)

    async def _persist(self, acc: _Accumulator, started: float, **flags: Any) -> dict:
        content = acc.content.strip() or ("" if acc.pending else "_No answer was produced._")
        return await self.store.add_message(
            self.conversation_id, self.assistant_id, "assistant", content, self._metadata(acc, started, **flags)
        )


class TurnError(Exception):
    """A request that can't start a turn (maps to an HTTP status in the API layer)."""

    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers


async def _own_keys() -> tuple[user_keys.UserKey, ...]:
    """The caller's own API keys, decrypted for this turn only, and set for the model factory."""
    keys = await user_keys.load_keys(current_user_id())
    user_keys.set_user_keys(keys)
    return keys


async def _check_quota(new_message: bool = True, own_key: bool = False) -> None:
    try:
        await quotas.check_chat(new_message=new_message, own_key=own_key)
    except quotas.QuotaExceeded as exc:
        raise TurnError(429, exc.message, {"Retry-After": str(exc.retry_after)}) from None


async def prepare_turn(pipeline: ChatbotPipeline, store: ChatStore, *, conversation_id: str | None,
                       message: str | None, regenerate: bool = False,
                       attachments: list[dict] | None = None, source: str = "web",
                       title: str | None = None, mode: str = "auto", user_id: str | None = None,
                       project_id: str | None = None) -> ChatTurn:
    """Create/continue a conversation, store the user message and return a ready ChatTurn."""
    conversation_id = conversation_id or f"c_{uuid.uuid4().hex[:20]}"
    existing = await store.get_conversation(conversation_id)
    keys = await _own_keys()

    if regenerate:
        if not existing:
            raise TurnError(404, "Conversation not found.")
        history = await store.get_messages(conversation_id)
        checkpoints = await pipeline.regeneration_checkpoints(conversation_id)
        if not checkpoints:
            raise TurnError(409, "There is no answer to regenerate in this conversation.")
        checkpoint_id, previous_head = checkpoints
        await _check_quota(own_key=bool(keys))
        replacing_id = history[-1]["id"] if history and history[-1]["role"] == "assistant" else None
        await quotas.record_message(current_user_id())
        return ChatTurn(pipeline, store, conversation_id=conversation_id, is_new=False, message=None,
                        model_message=None, user_message_id=None, checkpoint_id=checkpoint_id, source=source,
                        replacing_id=replacing_id, previous_head=previous_head,
                        user_id=user_id, project_id=existing.get("project_id"), own_keys=keys)

    if not message:
        raise TurnError(422, "Message cannot be empty")
    await _check_quota(own_key=bool(keys))
    if not existing:
        if project_id and not await store.get_project(project_id):
            raise TurnError(404, "That project doesn't exist anymore.")
        await store.create_conversation(conversation_id, title or fallback_title(message), project_id)
    else:
        project_id = existing.get("project_id")  # a conversation never changes project mid-way
        await drop_pending_approval(pipeline, store, conversation_id)

    model_message = message
    metadata: dict[str, Any] = {"source": source} if source != "web" else {}
    if mode == "deep_research":
        metadata["mode"] = mode
    if attachments:
        names = ", ".join(a["name"] for a in attachments)
        model_message += f"\n\n[The user attached these files, now in the knowledge base: {names}]"
        metadata["attachments"] = attachments

    user_message_id = f"msg_{uuid.uuid4().hex[:20]}"
    await store.add_message(conversation_id, user_message_id, "user", message, metadata)
    await quotas.record_message(current_user_id())
    return ChatTurn(pipeline, store, conversation_id=conversation_id, is_new=not existing,
                    message=message, model_message=model_message, user_message_id=user_message_id, source=source,
                    mode=mode, user_id=user_id, project_id=project_id, own_keys=keys)


DROPPED_NOTE = "_Not run: a new message was sent before this action was approved._"


async def _paused_message(store: ChatStore, conversation_id: str, message_id: str | None = None) -> dict | None:
    for msg in reversed(await store.get_messages(conversation_id)):
        if msg["role"] != "assistant":
            continue
        if (msg.get("metadata") or {}).get("pending_approval") and (message_id is None or msg["id"] == message_id):
            return msg
    return None


async def drop_pending_approval(pipeline: ChatbotPipeline, store: ChatStore, conversation_id: str) -> None:
    """A new message on a paused chat counts as declining: mark the stored message so the UI shows it."""
    msg = await _paused_message(store, conversation_id)
    if not msg:
        return
    meta = dict(msg.get("metadata") or {})
    actions = (meta.pop("pending_approval", None) or {}).get("actions") or []
    meta["approvals"] = [*(meta.get("approvals") or []),
                         *({k: a.get(k) for k in ("id", "tool", "title", "server", "args")} | {"decision": "dropped"}
                           for a in actions)]
    for s in meta.get("steps") or []:
        if s.get("status") == "waiting":
            s["status"], s["result"] = "declined", "Not approved"
    content = (msg.get("content") or "").strip()
    await store.add_message(conversation_id, msg["id"], "assistant",
                            f"{content}\n\n{DROPPED_NOTE}".strip(), meta)


async def prepare_resume(pipeline: ChatbotPipeline, store: ChatStore, *, conversation_id: str, message_id: str,
                         decisions: dict[str, str], user_id: str | None = None) -> ChatTurn:
    """Continue a paused answer with the user's decisions ({call id: "approve" | "decline"})."""
    conv = await store.get_conversation(conversation_id)
    if not conv:
        raise TurnError(404, "Conversation not found.")
    waiting = await pipeline.pending_approval(conversation_id)
    msg = await _paused_message(store, conversation_id, message_id)
    if not waiting or not msg:
        raise TurnError(409, "Nothing in this conversation is waiting for approval. It may have been answered already.")
    keys = await _own_keys()
    # Finishing a paused answer isn't a new message, but uses tokens.
    await _check_quota(new_message=False, own_key=bool(keys))
    ids = {a["id"] for a in waiting}
    clean = {i: ("approve" if str(decisions.get(i, "")).lower() == "approve" else "decline") for i in ids}
    return ChatTurn(pipeline, store, conversation_id=conversation_id, is_new=False, message=None,
                    model_message=None, user_message_id=None, source="web", user_id=user_id,
                    resume=clean, prior=msg, project_id=conv.get("project_id"), own_keys=keys)
