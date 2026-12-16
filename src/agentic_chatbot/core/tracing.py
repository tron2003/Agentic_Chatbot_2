"""
LangSmith tracing: one trace per chat turn, so a slow or wrong answer can be opened and read step by step.

A trace holds the whole LangGraph run of the turn: recall, router, the answering node, retrieval, every model
call (with its tokens, its time and, with the fallback chain, which provider answered), every tool call, and
the memory upkeep after the answer. Turns of one conversation are grouped as a LangSmith thread.

Switched on with ``TRACING=langsmith`` and ``LANGSMITH_API_KEY``; everything else is optional:

- ``TRACE_SAMPLE_RATE`` (0–1): share of turns traced. The free plan keeps 5,000 traces a month.
- ``TRACE_HIDE_CONTENT=true``: keep timings, token counts and model names, drop every piece of text.
- ``LANGSMITH_PROJECT`` (default ``reittia``) and ``LANGSMITH_ENDPOINT`` (EU region).

Privacy, always on:

- API keys, bearer tokens, connection-string passwords, email addresses and card-like numbers are replaced
  before anything leaves the server (``redact``), in inputs, outputs and metadata.
- The account id is never sent: traces carry a short one-way hash of it (``user_ref``), enough to filter one
  user's turns and to find them again from the id, but not to read the id back.

The tracer is passed explicitly as a callback to chat turns only, rather than switched on for the whole process
with LANGSMITH_TRACING, so evals, scripts and health checks are never traced by accident. Sending happens on
LangSmith's background thread; a LangSmith outage costs traces, never answers.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from agentic_chatbot.core.context import get_request_id
from agentic_chatbot.core.settings import get_settings

logger = logging.getLogger(__name__)

RUN_NAME = "chat_turn"

# ── redaction ─────────────────────────────────────────────────────────────────

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Provider keys: OpenAI/OpenRouter/Anthropic (sk-…), Groq (gsk_), Google (AIza), Supabase, Brevo, LangSmith,
    # GitHub, Tavily. Before the generic patterns, so the label says what was removed.
    (re.compile(r"\b(?:sk-(?:or-v1-|ant-|proj-)?[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_\-]{30,}"
                r"|sb_(?:secret|publishable)_[A-Za-z0-9_\-]{10,}|xkeysib-[A-Za-z0-9\-]{20,}|lsv2_[A-Za-z0-9_]{20,}"
                r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|tvly-[A-Za-z0-9\-]{16,})"),
     "[key removed]"),
    (re.compile(r"(?i)\b(bearer|token|api[_-]?key|secret|password)(\s*[:=]\s*|\s+)([A-Za-z0-9._~+/\-]{16,}=*)"),
     r"\1\2[removed]"),
    (re.compile(r"(?i)\b((?:postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?)://[^:/\s@]+:)[^@\s]+@"), r"\1[removed]@"),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[email]"),
    # 13–19 digits, optionally in groups: card numbers, account numbers.
    (re.compile(r"(?<![\w.])(?:\d[ \-]?){12,18}\d(?![\w.])"), "[number removed]"),
]

# A string under a key like these is a secret whatever it looks like ({"api_key": "abc"}).
_SECRET_KEY = re.compile(r"(?i)(?:^|_|-)(?:api_?key|secret|password|passwd|authorization|access_token|refresh_token"
                         r"|session_token|cookie)$|^(?:token|key|auth)$")

# Values kept as they are when content is hidden: what a trace is read for besides the text.
_STRUCTURE_KEYS = frozenset({
    "id", "type", "role", "name", "lc", "model", "model_name", "model_provider", "ls_provider", "ls_model_name",
    "ls_model_type", "finish_reason", "stop_reason", "served_by", "served_provider", "served_model",
    "fallback_from", "fallback_why", "system_fingerprint",
    "langgraph_node", "langgraph_step", "langgraph_triggers", "langgraph_path", "langgraph_checkpoint_ns",
    "checkpoint_ns", "thread_id", "user_ref", "request_id", "source", "mode", "route", "label", "status",
    "tool_call_id", "environment", "app_version", "commit", "provider",
})


def _redact_text(text: str) -> str:
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any, *, hide: bool = False, key: str | None = None, _depth: int = 0) -> Any:
    """A copy of ``value`` safe to send: secrets and personal details replaced, or with ``hide`` all text.

    Numbers and booleans are always kept (token counts, timings, scores), and with ``hide`` so are the short
    structural strings in ``_STRUCTURE_KEYS`` (message types, model names, node names)."""
    if _depth > 40:
        return "[too deep]"
    if isinstance(value, str):
        if key and value and _SECRET_KEY.search(key):
            return "[removed]"
        if hide and key not in _STRUCTURE_KEYS:
            return f"[{len(value)} characters hidden]" if value else value
        return _redact_text(value)
    if isinstance(value, dict):
        return {k: redact(v, hide=hide, key=k if isinstance(k, str) else None, _depth=_depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, hide=hide, key=key, _depth=_depth + 1) for v in value]
    dump = getattr(value, "model_dump", None)  # a pydantic object (a LangChain message) not yet serialised
    if callable(dump):
        try:
            return redact(dump(), hide=hide, key=key, _depth=_depth + 1)
        except Exception:  # noqa: BLE001 - never let tracing break on an odd object
            return f"[{type(value).__name__}]"
    return value


def user_ref(user_id: str | None) -> str:
    """Short one-way hash of an account id, for traces. The same id always gives the same ref."""
    if not user_id:
        return "anonymous"
    return "u_" + hashlib.sha256(f"reittia-trace:{user_id}".encode()).hexdigest()[:16]


def _redact_metadata(metadata: dict) -> dict:
    """LangGraph copies the run's ``configurable`` into each node's metadata, account id included: hash it."""
    clean = dict(metadata)
    if "user_id" in clean:
        clean["user_id"] = user_ref(str(clean["user_id"]) if clean["user_id"] else None)
    return redact(clean)


# ── client and tracer ─────────────────────────────────────────────────────────

_lock = threading.Lock()
_clients: dict[tuple[str, str, bool], Any] = {}
_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def enabled() -> bool:
    s = get_settings()
    if (s.tracing or "off").strip().lower() != "langsmith":
        return False
    if not s.langsmith_api_key.strip():
        _warn_once("no-key", "TRACING=langsmith but LANGSMITH_API_KEY is empty: tracing is off")
        return False
    return True


def sample_rate() -> float:
    try:
        return min(1.0, max(0.0, float(get_settings().trace_sample_rate)))
    except (TypeError, ValueError):
        return 1.0


def _on_send_error(exc: Exception) -> None:
    _warn_once(f"send:{type(exc).__name__}", "LangSmith didn't accept a trace (%s); answers are unaffected",
               str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__)


def get_client() -> Any:
    """The LangSmith client for the current settings (one per key, endpoint and hide mode)."""
    s = get_settings()
    hide = bool(s.trace_hide_content)
    key = (s.langsmith_api_key.strip(), s.langsmith_endpoint.strip(), hide)
    with _lock:
        client = _clients.get(key)
        if client is None:
            from langsmith import Client

            kwargs: dict[str, Any] = {
                "api_key": key[0],
                "hide_inputs": lambda inputs: redact(inputs, hide=hide),
                "hide_outputs": lambda outputs: redact(outputs, hide=hide),
                "hide_metadata": _redact_metadata,
                "tracing_error_callback": _on_send_error,
            }
            if key[1]:
                kwargs["api_url"] = key[1]
            client = Client(**kwargs)
            _clients[key] = client
        return client


def _tracer_class() -> type:
    from langchain_core.tracers.langchain import LangChainTracer

    class _Tracer(LangChainTracer):
        """LangChainTracer that keeps the first streamed token's time but, when hiding content, not its text."""

        hide_tokens = False

        def _llm_run_with_token_event(self, token: Any, run_id: Any, chunk: Any = None,
                                      parent_run_id: Any = None) -> Any:
            if self.hide_tokens:
                token = ""
            return super()._llm_run_with_token_event(token, run_id, chunk=chunk, parent_run_id=parent_run_id)

    return _Tracer


def make_tracer() -> Any:
    """A tracer for one turn. Tests replace this with a recording callback."""
    s = get_settings()
    tracer = _tracer_class()(project_name=s.langsmith_project.strip() or "reittia", client=get_client())
    tracer.hide_tokens = bool(s.trace_hide_content)
    return tracer


# ── one turn ──────────────────────────────────────────────────────────────────

@dataclass
class TurnTrace:
    """How one chat turn is traced: added to the LangGraph run config by ``ChatbotPipeline.stream``."""

    run_id: str
    callbacks: list[Any]
    tags: list[str]
    metadata: dict[str, Any] = field(default_factory=dict)
    run_name: str = RUN_NAME

    def apply(self, config: dict[str, Any]) -> dict[str, Any]:
        config["callbacks"] = [*(config.get("callbacks") or []), *self.callbacks]
        config["run_id"] = uuid.UUID(self.run_id)
        config["run_name"] = self.run_name
        config["tags"] = [*(config.get("tags") or []), *self.tags]
        config["metadata"] = {**(config.get("metadata") or {}), **self.metadata}
        return config


def _model_metadata() -> dict[str, str]:
    try:
        from agentic_chatbot.components.llm_loader import active_model

        provider, model = active_model("main")
        return {"provider": provider, "model": model}
    except Exception:  # noqa: BLE001 - a model problem shows up in the trace itself
        return {}


def start_turn(*, conversation_id: str, source: str = "web", mode: str = "auto", user_id: str | None = None,
               resumed: bool = False, regenerated: bool = False) -> TurnTrace | None:
    """The trace for a new turn, or None when tracing is off or this turn isn't sampled."""
    try:
        if not enabled():
            return None
        rate = sample_rate()
        if rate <= 0 or (rate < 1 and random.random() >= rate):  # noqa: S311 - sampling, not security
            return None
        s = get_settings()
        environment = "production" if s.is_production else "development"
        commit = (os.getenv("RENDER_GIT_COMMIT") or os.getenv("GIT_COMMIT") or "")[:7]
        tags = ["reittia", f"env:{environment}", f"source:{source}"]
        if mode != "auto":
            tags.append(f"mode:{mode}")
        if resumed:
            tags.append("resumed")
        if regenerated:
            tags.append("regenerated")
        metadata: dict[str, Any] = {
            # LangSmith groups runs that share thread_id into one conversation view.
            "thread_id": conversation_id,
            "user_ref": user_ref(user_id),
            "request_id": get_request_id(),
            "source": source,
            "mode": mode,
            "environment": environment,
            "app_version": s.app_version,
            **({"commit": commit} if commit else {}),
            **_model_metadata(),
        }
        return TurnTrace(run_id=str(uuid.uuid4()), callbacks=[make_tracer()], tags=tags, metadata=metadata)
    except Exception:  # noqa: BLE001 - tracing must never stop a turn
        logger.exception("Couldn't start a trace; answering without one")
        return None


# ── status and shutdown ───────────────────────────────────────────────────────

def describe() -> dict[str, Any]:
    """For /api/meta and the health check. No secrets."""
    s = get_settings()
    on = enabled()
    return {
        "enabled": on,
        "provider": "langsmith" if on else None,
        "project": (s.langsmith_project.strip() or "reittia") if on else None,
        "sample_rate": sample_rate() if on else None,
        "hide_content": bool(s.trace_hide_content) if on else None,
    }


def flush(timeout: float = 10.0) -> None:
    """At shutdown: send what's queued, within ``timeout`` seconds, then stop LangSmith's background threads.

    Short enough to fit inside Render's default shutdown delay (the free plan can't lengthen it), so the last
    turns before a deploy still reach LangSmith; if LangSmith is down, the wait ends after ``timeout`` and those
    traces are dropped."""
    with _lock:
        clients = list(_clients.values())
        _clients.clear()
    if not clients:
        return
    deadline = time.monotonic() + timeout
    done = threading.Event()

    def _drain_tracers() -> None:  # LangChainTracer hands runs to the client from its own executor
        try:
            from langchain_core.tracers.langchain import wait_for_all_tracers

            wait_for_all_tracers()
        except Exception as exc:  # noqa: BLE001
            logger.info("Couldn't drain the tracers: %s", exc)
        finally:
            done.set()

    threading.Thread(target=_drain_tracers, name="trace-drain", daemon=True).start()
    done.wait(max(0.0, deadline - time.monotonic()))
    for client in clients:
        left = max(0.0, deadline - time.monotonic())
        try:
            client.cleanup(timeout=left)
        except Exception as exc:  # noqa: BLE001
            logger.info("Couldn't flush traces: %s", exc)
    if time.monotonic() >= deadline:
        logger.warning("Traces still unsent after %.0f s at shutdown; the rest are dropped", timeout)


def reset() -> None:
    """Tests: stop clients without waiting, and forget warnings."""
    with _lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        try:
            client.cleanup(timeout=0)
        except Exception:  # noqa: BLE001
            pass
    _warned.clear()
