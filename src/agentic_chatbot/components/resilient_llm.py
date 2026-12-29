"""
A chat model that survives rate limits and provider outages.

``FallbackChatModel`` wraps an ordered list of real chat models ("candidates",
for example OpenRouter free → Groq free → Gemini free) and looks like one
model to the rest of the app: nodes call ``ainvoke``, ``bind_tools`` and
streaming exactly as before.

For each call it walks the candidates in order and skips the ones that can't
answer right now:

* **Circuit breaker, per provider.** A 429 opens the breaker for the provider's
  ``Retry-After`` (else 60 s); a rejected key or missing model for 10 minutes;
  three timeouts or server errors in a row for 30 s, doubling up to 5 minutes.
  While open, the provider is skipped without spending a request on it. After
  the cooldown one call is let through ("half-open"): success closes it.
* **Shared daily budget, per provider** (``LLM_DAILY_LIMITS``). Calls on the
  server's own keys are counted per UTC day in Postgres (``chatbot_usage``,
  user id ``provider:<name>``), so a provider is skipped once its free tier is
  used up instead of answering 429 all evening. Users' own keys don't count.
* **Timeouts.** Every call has the provider's request timeout; a stream that
  shows the user nothing within ``LLM_FIRST_TOKEN_TIMEOUT_SECONDS`` (15) moves on: an empty opening chunk
  or hidden reasoning doesn't count, only answer text outside <think> or a tool call.
* **Retries with backoff.** Model calls have no side effects, so retrying them
  is safe. Rather than retrying one busy provider, the chain moves to the next
  one at once; only when every candidate failed for a temporary reason does it
  wait (1 s, 2 s…) and go round again, ``LLM_FALLBACK_ROUNDS`` times in all.
  Tools are never retried here: they run outside the model call.
* **Streaming.** A provider that fails before its first token is skipped like
  any other. One that fails mid-answer can't be swapped without repeating text,
  so the turn ends with ``ModelStreamInterrupted`` and keeps the partial answer.

When nothing can answer, ``ModelsBusyError`` (HTTP 503) tells the user when to
try again and that their own API key avoids the shared limits. Errors that
aren't temporary (a request too long for any model) are re-raised as they are.

Breaker state is per process: with one instance on Render that is all of it;
with several, each instance learns about an outage on its own first failure,
which costs one request each. The daily budget is shared through Postgres.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableBinding
from pydantic import ConfigDict

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.exception.exception import LLMConfigError, ModelsBusyError, ModelStreamInterrupted

logger = logging.getLogger(__name__)

# The provider's client is called with no callbacks of its own. Inside a LangGraph node the run config lives
# in a context variable, and without this the client inherits the turn's callbacks: every token then reached
# the UI twice (once from the client, once from this model) and every call was counted twice for quotas.
# This model reports the call once, as one model run.
_QUIET: dict[str, Any] = {"callbacks": []}


def _unbound(runnable: Any, kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The model inside ``bind_tools()``, and the arguments of the call with the bound ones (the tools) added.

    ``_QUIET`` doesn't work on a bound model: RunnableBinding merges its own config with the one passed in, and
    fills its own from the turn's context variable, callbacks included. Every answer with tools (Deep research)
    then showed each word twice, and its tokens counted twice."""
    while isinstance(runnable, RunnableBinding):
        kwargs = {**runnable.kwargs, **kwargs}
        runnable = runnable.bound
    return runnable, kwargs


TRANSIENT = {"rate_limit", "timeout", "unavailable"}         # worth another round after a pause
PROVIDER_PROBLEMS = TRANSIENT | {"auth", "missing_model"}    # the provider, not the request: say "busy"


# ── classifying failures ─────────────────────────────────────────────────────

def _status(exc: BaseException) -> int | None:
    for obj in (exc, getattr(exc, "response", None)):
        code = getattr(obj, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def _retry_after(exc: BaseException) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        value = headers.get("retry-after") or headers.get("Retry-After")
        return max(1.0, float(value)) if value else None
    except (TypeError, ValueError):
        return None


_TOO_LARGE = ("request too large", "request entity too large", "context_length_exceeded",
              "maximum context length", "reduce your message size", "prompt is too long")


def called_a_missing_tool(exc: BaseException) -> bool:
    """Groq's error when the model calls a tool in a request that has none (nodes/plain_call.py asks again)."""
    return "tool choice is none" in str(exc).lower()


def classify(exc: BaseException) -> tuple[str, float | None]:
    """(kind, retry-after seconds). Kinds: rate_limit, timeout, unavailable, auth, missing_model,
    too_large, bad_request, error. The first three are temporary.

    too_large: this request is bigger than the provider takes (Groq's free tier answers 413 "Request too large
    ... tokens per minute (TPM): Limit 8000, Requested 31903"). Checked before rate_limit because Groq's body
    says rate_limit_exceeded too, but waiting never helps: the same request is just as big in a minute.
    Like bad_request it's the request, not the provider, so the provider's breaker isn't touched."""
    name = type(exc).__name__
    status = _status(exc)
    text = str(exc).lower()
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "Timeout" in name:
        return "timeout", None
    if called_a_missing_tool(exc):  # the model's mistake, not an outage: three of these paused Groq for everyone
        return "bad_request", None
    if status == 413 or any(s in text for s in _TOO_LARGE):
        return "too_large", None
    if status == 429 or "RateLimit" in name or "rate limit" in text:
        return "rate_limit", _retry_after(exc)
    if status in (401, 403) or "Authentication" in name or "PermissionDenied" in name:
        return "auth", None
    if status == 404 or ("NotFound" in name and "model" in text):
        return "missing_model", None
    if (status is not None and status >= 500) or any(
            s in name for s in ("InternalServer", "ServiceUnavailable", "APIConnection", "Connect")):
        return "unavailable", None
    if isinstance(exc, (ConnectionError, OSError)):
        return "unavailable", None
    if status == 400 or "BadRequest" in name:
        return "bad_request", None
    return "error", None


# ── circuit breaker ──────────────────────────────────────────────────────────

@dataclass
class _Breaker:
    failures: int = 0
    open_until: float = 0.0
    cooldown: float = 0.0
    last_kind: str = ""


class CircuitBreakers:
    """Per-provider breakers (per process). ``clock`` is injectable for tests."""

    FAILURES_TO_OPEN = 3
    BASE_COOLDOWN, MAX_COOLDOWN = 30.0, 300.0
    RATE_LIMIT_COOLDOWN, CONFIG_COOLDOWN = 60.0, 600.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._state: dict[str, _Breaker] = {}

    def wait_seconds(self, key: str) -> float:
        """0 when calls may go through (closed, or half-open after the cooldown)."""
        b = self._state.get(key)
        return max(0.0, b.open_until - self._clock()) if b else 0.0

    def success(self, key: str) -> None:
        self._state.pop(key, None)

    def failure(self, key: str, kind: str, retry_after: float | None = None) -> None:
        b = self._state.setdefault(key, _Breaker())
        b.last_kind = kind
        now = self._clock()
        if kind == "rate_limit":
            b.open_until = now + (retry_after or self.RATE_LIMIT_COOLDOWN)
        elif kind in ("auth", "missing_model"):
            b.open_until = now + self.CONFIG_COOLDOWN
        elif kind in ("timeout", "unavailable", "error"):
            b.failures += 1
            if b.failures >= self.FAILURES_TO_OPEN:
                b.cooldown = min(self.MAX_COOLDOWN, b.cooldown * 2 if b.cooldown else self.BASE_COOLDOWN)
                b.open_until = now + b.cooldown
                b.failures = 0
        # bad_request: the request, not the provider, was the problem; no penalty.

    def last_kind(self, key: str) -> str:
        b = self._state.get(key)
        return b.last_kind if b else ""

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {k: {"open_for_s": round(self.wait_seconds(k)), "last": b.last_kind}
                for k, b in self._state.items() if self.wait_seconds(k) > 0}

    def reset(self) -> None:
        self._state.clear()


breakers = CircuitBreakers()


# ── shared daily budget ──────────────────────────────────────────────────────

def daily_limits() -> dict[str, int]:
    out: dict[str, int] = {}
    for part in get_settings().llm_daily_limits.split(","):
        name, _, value = part.partition("=")
        try:
            if name.strip() and int(value) > 0:
                out[name.strip().lower()] = int(value)
        except ValueError:
            logger.warning("Ignoring bad LLM_DAILY_LIMITS entry %r", part)
    return out


def _today() -> date:
    return datetime.now(UTC).date()


def seconds_to_midnight_utc() -> int:
    now = datetime.now(UTC)
    return max(60, 86400 - (now.hour * 3600 + now.minute * 60 + now.second))


class DailyBudget:
    """Counts calls on the server's keys per provider per UTC day, in the chat store.

    The count is kept in memory and read from the store once per provider per day, then every call is
    written through (fire and forget), so the check costs nothing on the hot path. Several instances may
    each overshoot by a few calls before they re-read; good enough for a free-tier guard.
    """

    def __init__(self) -> None:
        self._counts: dict[tuple[str, date], int] = {}

    @staticmethod
    def _store_id(provider: str) -> str:
        return f"provider:{provider}"

    async def used(self, provider: str) -> int:
        day = _today()
        if (provider, day) not in self._counts:
            try:
                from agentic_chatbot.services.store import get_store

                row = await get_store().get_usage(self._store_id(provider), day)
                self._counts[(provider, day)] = int(row.get("messages") or 0)
            except Exception as exc:  # noqa: BLE001 - never block an answer on the counter
                logger.warning("Couldn't read today's calls for %s: %s", provider, exc)
                self._counts[(provider, day)] = 0
        return self._counts[(provider, day)]

    async def allow(self, provider: str) -> bool:
        limit = daily_limits().get(provider)
        return not limit or await self.used(provider) < limit

    async def record(self, provider: str) -> None:
        if provider not in daily_limits():
            return
        day = _today()
        self._counts[(provider, day)] = await self.used(provider) + 1
        try:
            from agentic_chatbot.services.store import get_store

            await get_store().add_usage(self._store_id(provider), day, messages=1)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Couldn't record a call for %s: %s", provider, exc)

    def reset(self) -> None:
        self._counts.clear()


budget = DailyBudget()


# ── the model ────────────────────────────────────────────────────────────────

def request_tokens(messages: Sequence[BaseMessage], runnable: Any = None) -> int:
    """About how many tokens a request is: messages (LangChain's 4-characters-a-token estimate, which also
    counts tool calls) plus the JSON of any tools bound to ``runnable``. Also used by scripts/prompt_size.py."""
    import json

    from langchain_core.messages.utils import count_tokens_approximately

    size = count_tokens_approximately(list(messages)) if messages else 0
    tools = (getattr(runnable, "kwargs", None) or {}).get("tools") if runnable is not None else None
    if tools:
        size += len(json.dumps(tools, default=str)) // 4
    return size


@dataclass(frozen=True)
class Candidate:
    provider: str                 # openrouter | groq | gemini | claude | …
    model: str
    runnable: Any                 # a chat model, or one with tools bound
    breaker_key: str = ""         # defaults to the provider; users' keys get their own
    shared: bool = True           # on the server's keys: counts against the daily budget
    label: str = field(default="", compare=False)
    # Largest request (estimated prompt + tool tokens) this provider takes on the server's key; 0 = no limit.
    # Groq's free tier refuses anything over its 8,000 tokens a minute with a 413, so a bigger request
    # (an agent turn with many tools and search results) goes straight to the next provider.
    max_request_tokens: int = 0

    @property
    def key(self) -> str:
        # Per provider *and model*: a retired model ("model not found") mustn't block the provider's other
        # models, and picking another model in the settings works at once instead of after the cooldown.
        return self.breaker_key or f"{self.provider}:{self.model}"

    @property
    def name(self) -> str:
        return self.label or f"{self.provider}:{self.model}"


class _Outcome:
    """What happened to each candidate in one call, for the log line and the final error."""

    def __init__(self, chosen: str = "") -> None:
        self.chosen = chosen           # the first provider in the chain: answers from any other are a fallback
        self.tried: list[str] = []
        self.skipped: list[str] = []
        self.passed_over: list[str] = []  # providers not asked because they're cooling down or out of budget
        self.transient = False         # this round: a temporary failure, so another round may help
        self.provider_problem = False  # any round: a provider (not the request) failed
        self.budget_out = False
        self.last: BaseException | None = None
        self.reasons: list[tuple[Candidate, str]] = []  # why each provider couldn't answer, for the message

    def summary(self) -> str:
        return f"tried {self.tried or 'none'}, skipped {self.skipped or 'none'}"


class FallbackChatModel(BaseChatModel):
    """One chat model on the outside, an ordered list of providers on the inside (see module docstring)."""

    candidates: list[Any]
    own_keys: bool = False  # the user's own keys: the busy message says so
    model_config = ConfigDict(arbitrary_types_allowed=True)

    @property
    def _llm_type(self) -> str:
        return "fallback-chain"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"chain": [c.name for c in self.candidates]}

    @property
    def model_name(self) -> str:  # what the UI shows as "the model": the first choice
        return self.candidates[0].model if self.candidates else ""

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> FallbackChatModel:  # type: ignore[override]
        bound = [replace(c, runnable=c.runnable.bind_tools(tools, **kwargs)) for c in self.candidates]
        return FallbackChatModel(candidates=bound, own_keys=self.own_keys)

    # ── choosing ──
    def _request_size(self, messages: list[BaseMessage]) -> int:
        """Estimated tokens of a request: the messages plus the tool definitions bound to the model
        (about 4 characters a token; only worked out when some provider has a size limit)."""
        if not any(c.max_request_tokens for c in self.candidates):
            return 0
        return request_tokens(messages, self.candidates[0].runnable)

    def _fits(self, c: Candidate, size: int, out: _Outcome) -> bool:
        """False when the request is over the provider's size limit (only ever on the server's keys)."""
        if not c.max_request_tokens or not c.shared or size <= c.max_request_tokens:
            return True
        out.skipped.append(f"{c.provider} (request about {size:,} tokens, limit {c.max_request_tokens:,})")
        out.passed_over.append(c.provider)
        out.reasons.append((c, "too_large"))
        logger.info("Skipping %s: request about %d tokens, over its %d limit", c.name, size, c.max_request_tokens)
        return False

    async def _usable(self, c: Candidate, out: _Outcome, size: int = 0) -> bool:
        if not self._fits(c, size, out):
            return False
        if breakers.wait_seconds(c.key) > 0:
            kind = breakers.last_kind(c.key)
            out.skipped.append(f"{c.provider} (cooling down after {kind or 'errors'})")
            out.passed_over.append(c.provider)
            out.reasons.append((c, kind))
            out.provider_problem = True
            return False
        if c.shared and not await budget.allow(c.provider):
            out.skipped.append(f"{c.provider} (daily budget used)")
            out.passed_over.append(c.provider)
            out.budget_out = True
            return False
        return True

    def _failed(self, c: Candidate, exc: BaseException, out: _Outcome) -> None:
        kind, retry_after = classify(exc)
        breakers.failure(c.key, kind, retry_after)
        out.last = exc
        out.transient = out.transient or kind in TRANSIENT
        out.provider_problem = out.provider_problem or kind in PROVIDER_PROBLEMS
        out.reasons.append((c, kind))
        logger.warning("Model call failed on %s (%s): %s", c.name, kind, str(exc)[:200])
        if kind == "missing_model" and c.shared:
            _retired_model(c, exc)

    def _give_up(self, out: _Outcome) -> BaseException:
        logger.error("No model could answer: %s", out.summary())
        if out.last is not None and not out.provider_problem and not out.budget_out:
            return out.last  # not a capacity problem (e.g. too long for every model): report it as it is
        waits = [breakers.wait_seconds(c.key) for c in self.candidates]
        retry = int(min(waits)) if any(waits) else 60
        if not out.tried and out.reasons and all(kind == "too_large" for _, kind in out.reasons):
            message = ("This question needs more text than the free models on this server accept. Start a new chat "
                       "or ask something narrower, or add your own API key in Settings → Model.")
        elif out.budget_out and not out.tried:
            retry = seconds_to_midnight_utc()
            message = ("Today's free model allowance on this server is used up. It resets at midnight UTC. "
                       "Add your own API key in Settings → Model to keep chatting now.")
        elif self.own_keys:
            message = _own_key_message(out.reasons, retry)
        else:
            message = None  # ModelsBusyError's default text
        return ModelsBusyError(f"All models failed: {out.summary()}", retry_after=max(1, retry),
                               public_message=message)

    async def _rounds(self) -> AsyncIterator[tuple[int, _Outcome]]:
        rounds = max(1, int(get_settings().llm_fallback_rounds))
        out = _Outcome(self.candidates[0].provider if self.candidates else "")
        for n in range(rounds):
            yield n, out
            if not out.transient or n == rounds - 1:
                return
            await _backoff(min(4.0, 2.0 ** n))  # 1 s, 2 s, 4 s

    # ── calling ──
    async def _agenerate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                         run_manager: AsyncCallbackManagerForLLMRun | None = None, **kwargs: Any) -> ChatResult:
        call_kwargs = {**kwargs, **({"stop": stop} if stop else {})}
        timeout = _call_timeout()
        prompts = _Prompts(messages)
        size = self._request_size(messages)
        async for _, out in self._rounds():
            out.transient = False
            for c in self.candidates:
                if not await self._usable(c, out, size):
                    continue
                out.tried.append(c.provider)
                if c.shared:
                    await budget.record(c.provider)
                model, model_kwargs = _unbound(c.runnable, call_kwargs)
                try:
                    message = await asyncio.wait_for(
                        model.ainvoke(prompts.for_candidate(c), _QUIET, **model_kwargs), timeout)
                except asyncio.CancelledError:
                    raise
                except LLMConfigError:
                    raise
                except Exception as exc:  # noqa: BLE001 - classified and moved past
                    self._failed(c, exc, out)
                    continue
                breakers.success(c.key)
                return ChatResult(generations=[ChatGeneration(message=_mark(message, c, out))])
        raise self._give_up(out)

    async def _astream(self, messages: list[BaseMessage], stop: list[str] | None = None,
                       run_manager: AsyncCallbackManagerForLLMRun | None = None,
                       **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        call_kwargs = {**kwargs, **({"stop": stop} if stop else {})}
        first_timeout = max(1.0, float(get_settings().llm_first_token_timeout_seconds))
        prompts = _Prompts(messages)
        size = self._request_size(messages)
        async for _, out in self._rounds():
            out.transient = False
            for c in self.candidates:
                if not await self._usable(c, out, size):
                    continue
                out.tried.append(c.provider)
                if c.shared:
                    await budget.record(c.provider)
                model, model_kwargs = _unbound(c.runnable, call_kwargs)
                stream = model.astream(prompts.for_candidate(c), _QUIET, **model_kwargs)
                sent = False
                try:
                    # Wait for something the user will SEE: an empty opening chunk or hidden reasoning
                    # doesn't count, or a provider that "answered" at once could keep the screen blank for a
                    # minute (16 Dec: 80 s on a free OpenRouter model). Held chunks go out in order after.
                    held, more = await _first_visible(stream, first_timeout)
                    for i, chunk in enumerate(held):
                        sent = True
                        yield ChatGenerationChunk(message=_chunk(chunk, c, out, first=i == 0))
                    if more:
                        async for chunk in stream:
                            yield ChatGenerationChunk(message=_chunk(chunk, c, out))
                except asyncio.CancelledError:
                    raise
                except LLMConfigError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._failed(c, exc, out)
                    if sent:
                        raise ModelStreamInterrupted(f"{c.name} failed mid-stream: {exc}") from exc
                    continue
                finally:
                    await _close(stream)
                breakers.success(c.key)
                return
        raise self._give_up(out)

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                  run_manager: CallbackManagerForLLMRun | None = None, **kwargs: Any) -> ChatResult:
        """Synchronous calls (rare: scripts, the health check). Same order and breakers; no shared budget
        bookkeeping, which needs the event loop."""
        call_kwargs = {**kwargs, **({"stop": stop} if stop else {})}
        out = _Outcome(self.candidates[0].provider if self.candidates else "")
        prompts = _Prompts(messages)
        for c in self.candidates:
            if breakers.wait_seconds(c.key) > 0:
                out.skipped.append(c.provider)
                continue
            out.tried.append(c.provider)
            model, model_kwargs = _unbound(c.runnable, call_kwargs)
            try:
                message = model.invoke(prompts.for_candidate(c), _QUIET, **model_kwargs)
            except LLMConfigError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._failed(c, exc, out)
                continue
            breakers.success(c.key)
            return ChatResult(generations=[ChatGeneration(message=_mark(message, c, out))])
        raise self._give_up(out)

    def _stream(self, *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        """Synchronous streaming: one chunk with the whole answer (text only; tool calls use ainvoke)."""
        msg = self._generate(*args, **kwargs).generations[0].message
        yield ChatGenerationChunk(message=AIMessageChunk(content=msg.content, response_metadata=msg.response_metadata))


LABELS = {"openrouter": "OpenRouter", "groq": "Groq", "gemini": "Google Gemini"}


def _own_key_message(reasons: list[tuple[Candidate, str]], retry: int) -> str:
    """What went wrong with the user's own keys, in their words: one sentence per provider."""
    lines = []
    for c, kind in reasons:
        name = LABELS.get(c.provider, c.provider)
        if kind == "missing_model":
            lines.append(f'{name} doesn\'t have the model "{c.model}" for your key. '
                         f"Choose another model for {name} in Settings → Model.")
        elif kind == "auth":
            lines.append(f"{name} rejected your API key. Replace it in Settings → Model.")
        elif kind == "rate_limit":
            lines.append(f"{name} is rate limiting your key; it can be used again in about {max(1, retry)} s.")
        elif kind in ("timeout", "unavailable"):
            lines.append(f"{name} isn't answering right now. Try again in a minute.")
        else:
            lines.append(f"{name} couldn't answer with your key.")
    unique = list(dict.fromkeys(lines))
    return " ".join(unique) or "Your API keys couldn't answer right now. Check them in Settings → Model."


def _shows_something(text: str, chunk: Any) -> bool:
    """True once a stream has given the user something to see: answer text outside <think> or a tool call."""
    if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
        return True
    from agentic_chatbot.utils.message_builder import strip_think

    shown = strip_think(text)
    return bool(shown) and not "<think>".startswith(shown)  # "<thi" may be a tag split across chunks


async def _first_visible(stream: Any, timeout: float) -> tuple[list[Any], bool]:
    """Read ``stream`` up to and including its first visible chunk, within ``timeout`` seconds in all.

    Returns (the chunks read, whether the stream has more). A stream that ends without showing anything
    returns what it had (an empty answer is the caller's to handle). Past the deadline: TimeoutError,
    which the chain classifies as a timeout and hands over to the next provider."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    held: list[Any] = []
    text = ""
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise TimeoutError(f"nothing visible within {timeout:.0f} s")
        try:
            chunk = await asyncio.wait_for(stream.__anext__(), remaining)
        except StopAsyncIteration:
            return held, False
        except TimeoutError:
            raise TimeoutError(f"nothing visible within {timeout:.0f} s") from None
        held.append(chunk)
        content = getattr(chunk, "content", "")
        text += content if isinstance(content, str) else "".join(
            b.get("text", "") for b in content if isinstance(b, dict))
        if _shows_something(text, chunk):
            return held, True


async def _backoff(seconds: float) -> None:
    """The wait between rounds (its own function so tests can skip it)."""
    await asyncio.sleep(seconds)


def _call_timeout() -> float:
    from agentic_chatbot.core.settings import config_section

    return float(config_section("llm").get("request_timeout_seconds", 120)) + 5  # the client's own timeout first


_MODEL_SETTING = {"openrouter": "OPENROUTER_MODEL", "groq": "GROQ_MODEL / GROQ_ROUTER_MODEL",
                  "gemini": "GEMINI_MODEL / GEMINI_ROUTER_MODEL", "claude": "CLAUDE_MODEL", "openai": "OPENAI_MODEL"}
_retired_logged: set[str] = set()


def _retired_model(c: Candidate, exc: BaseException) -> None:
    """A model the provider no longer serves (free models get retired) won't come back by waiting: say so loudly,
    once per model, with the setting to change. The chain keeps answering through the next provider meanwhile."""
    if c.key in _retired_logged:
        return
    _retired_logged.add(c.key)
    logger.error("%s no longer serves the model %r (%s). Answers come from the fallback providers until it's "
                 "changed: set %s (Render: Environment, or OPENROUTER_MODEL in render.yaml) or pick another model "
                 "in Settings → Model.", c.provider, c.model, str(exc).splitlines()[0][:200],
                 _MODEL_SETTING.get(c.provider, f"{c.provider.upper()}_MODEL"))


class _Prompts:
    """The messages each candidate gets: the system prompt's "About you" section is written for the chosen
    model, so a fallback provider gets it rewritten to name itself (services/identity_guard.py). Without this,
    Groq answering for a busy OpenRouter would say it is OpenRouter's model."""

    def __init__(self, messages: list[BaseMessage]) -> None:
        self.messages = messages
        self._chosen: Any = None
        self._cache: dict[tuple[str, str], list[BaseMessage]] = {}
        self._has_identity = any(
            getattr(m, "type", "") == "system" and "About you" in str(getattr(m, "content", "")) for m in messages)

    def for_candidate(self, c: Candidate) -> list[BaseMessage]:
        if not self._has_identity:
            return self.messages
        key = (c.provider, c.model)
        if key not in self._cache:
            try:
                from agentic_chatbot.services.identity_guard import current_facts, retarget_prompt

                if self._chosen is None:
                    self._chosen = current_facts()
                self._cache[key] = retarget_prompt(self.messages, c.provider, c.model, chosen=self._chosen)
            except Exception:  # noqa: BLE001 - never lose an answer over the identity line
                logger.exception("Couldn't rewrite the identity section for %s; sending the prompt as is", c.name)
                self._cache[key] = self.messages
        return self._cache[key]


def _served(c: Candidate, out: _Outcome) -> dict[str, Any]:
    # served_provider / served_model: the candidate's own names, which the identity guard and the UI use
    # (a provider's "model_name" can differ in spelling, e.g. without a ":free" suffix).
    meta: dict[str, Any] = {"served_by": c.name, "served_provider": c.provider, "served_model": c.model}
    # A fallback is another provider standing in for the chosen one, whether the chosen one failed just now or
    # was skipped while its breaker cools down (after the first 404 every later call skips it). When the chosen
    # one answers itself, in a retry round after everyone failed ("openrouter, groq, openrouter"), it isn't.
    before = ([] if c.provider == out.chosen else
              list(dict.fromkeys(p for p in [*out.passed_over, *out.tried[:-1]] if p != c.provider)))
    if before:
        meta["fallback_from"] = before
        # Why each one didn't answer ("groq: rate_limit"), so a measurement says it without the server's logs.
        why = {p.provider: kind or "error" for p, kind in out.reasons if p.provider in before}
        meta["fallback_why"] = [f"{p}: {why.get(p, 'skipped')}" for p in before]
        logger.info("Answered by %s after %s", c.name, ", ".join(meta["fallback_why"]))
    return meta


def _mark(message: Any, c: Candidate, out: _Outcome) -> AIMessage:
    if not isinstance(message, AIMessage):
        message = AIMessage(content=getattr(message, "content", str(message)))
    message.response_metadata = {**(message.response_metadata or {}), **_served(c, out)}
    return message


def _chunk(chunk: Any, c: Candidate, out: _Outcome, first: bool = False) -> AIMessageChunk:
    if not isinstance(chunk, AIMessageChunk):
        chunk = AIMessageChunk(content=getattr(chunk, "content", str(chunk)))
    if first:
        chunk.response_metadata = {**(chunk.response_metadata or {}), **_served(c, out)}
    return chunk


async def _close(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # noqa: BLE001 - closing a failed stream
            pass
