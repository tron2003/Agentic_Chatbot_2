"""
Gemini embeddings (``gemini-embedding-001``) over Google's REST API.

Why a small client of our own instead of the OpenAI-compatible endpoint:

* **Task types.** Passages are embedded as ``RETRIEVAL_DOCUMENT`` and questions
  as ``RETRIEVAL_QUERY``. Google trains the model for that asymmetry, so search
  gets better at no cost. The OpenAI-compatible endpoint can't say which is which.
* **Smaller vectors.** ``outputDimensionality`` (768 by default here) cuts the
  vectors from 3072 numbers to 768: a quarter of the storage in Postgres and
  faster similarity search. Google asks callers to re-normalise vectors shorter
  than 3072, so every vector is scaled to length 1 before it is stored.
* **Free-tier limits.** The free tier allows about 100 requests a minute and
  1,000 a day. A sliding-window limiter keeps us under the per-minute limit
  (counting each text as one request, the cautious reading), 429/5xx answers are
  retried with Google's suggested delay, and a used-up daily quota fails at once
  with a clear message instead of retrying for minutes.

Blocking (httpx sync client): callers run it in a worker thread
(components/embedding_runtime.py does that, with a time limit).
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from langchain_core.embeddings import Embeddings

logger = logging.getLogger(__name__)

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-embedding-001"
FULL_DIMENSIONS = 3072
MAX_BATCH = 100            # texts per batchEmbedContents call (API limit)
MAX_RETRY_WAIT = 20.0      # longer suggested waits mean the quota is used up: fail instead of waiting
RETRY_STATUSES = {429, 500, 502, 503, 504}


class GeminiEmbeddingError(RuntimeError):
    """A failed embedding call, with a message that says what to do."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RateLimiter:
    """At most ``per_minute`` texts in any 60-second window (thread-safe)."""

    def __init__(self, per_minute: int, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.per_minute = max(1, int(per_minute))
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self, n: int) -> float:
        """Wait until ``n`` more texts fit in the window and record them. Returns the seconds waited."""
        n = max(1, min(int(n), self.per_minute))
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                while self._sent and now - self._sent[0] >= 60.0:
                    self._sent.popleft()
                over = len(self._sent) + n - self.per_minute
                if over <= 0:
                    self._sent.extend([now] * n)
                    return waited
                # The `over` oldest sends must leave the window first.
                wait = 60.0 - (now - self._sent[over - 1]) + 0.01
            self._sleep(wait)
            waited += wait


def _normalise(values: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return [float(v) / norm for v in values] if norm else [float(v) for v in values]


def _seconds(text: str) -> float | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*s?\s*", text or "")
    return float(match.group(1)) if match else None


def suggested_wait(resp: httpx.Response) -> float | None:
    """The delay the server asks for: a Retry-After header, or Google's RetryInfo detail ("37s")."""
    header = resp.headers.get("retry-after")
    if header and (value := _seconds(header)) is not None:
        return value
    try:
        details = (resp.json().get("error") or {}).get("details") or []
    except ValueError:
        return None
    for item in details:
        if isinstance(item, dict) and str(item.get("@type", "")).endswith("RetryInfo"):
            return _seconds(str(item.get("retryDelay", "")))
    return None


def _error_text(resp: httpx.Response) -> str:
    try:
        return str((resp.json().get("error") or {}).get("message") or resp.text)[:300]
    except ValueError:
        return resp.text[:300]


def describe_failure(resp: httpx.Response) -> str:
    """A message for the user; it keeps the status code so logs and hints can match on it."""
    status, detail = resp.status_code, _error_text(resp)
    if status in (400, 401, 403) and ("api key" in detail.lower() or status in (401, 403)):
        return f"Gemini rejected the embeddings request ({status}): check GEMINI_API_KEY in .env."
    if status == 429:
        return ("Gemini's embedding quota is used up for now (429; the free tier allows about 100 requests "
                "a minute and 1,000 a day). Try again later.")
    if status == 404:
        return f"Gemini doesn't know this embedding model (404): {detail}"
    return f"Gemini embeddings failed ({status}): {detail}"


class GeminiEmbeddings(Embeddings):
    """LangChain ``Embeddings`` for Gemini, with task types, smaller vectors and free-tier pacing."""

    def __init__(self, api_key: str, *, model: str = DEFAULT_MODEL, dimensions: int = 768,
                 per_minute: int = 100, timeout: float = 60.0, max_retries: int = 3,
                 client: httpx.Client | None = None, limiter: RateLimiter | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not api_key:
            raise ValueError("GeminiEmbeddings needs an API key")
        self.model = model.removeprefix("models/")
        self.dimensions = int(dimensions)
        self.max_retries = max(0, int(max_retries))
        self.limiter = limiter or RateLimiter(per_minute)
        self._key = api_key
        self._client = client or httpx.Client(timeout=timeout)
        self._sleep = sleep

    # LangChain interface -------------------------------------------------------------------------
    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed(list(texts), "RETRIEVAL_DOCUMENT")

    def embed_query(self, text: str) -> list[float]:
        return self._embed([text], "RETRIEVAL_QUERY")[0]

    # Internals -----------------------------------------------------------------------------------
    def _embed(self, texts: list[str], task: str) -> list[list[float]]:
        step = min(MAX_BATCH, self.limiter.per_minute)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), step):
            vectors.extend(self._batch(texts[start:start + step], task))
        return vectors

    def _request(self, text: str, task: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": f"models/{self.model}",
            # The API rejects empty content; a blank passage still needs a vector.
            "content": {"parts": [{"text": text if text and text.strip() else " "}]},
            "taskType": task,
        }
        if self.dimensions != FULL_DIMENSIONS:
            request["outputDimensionality"] = self.dimensions
        return request

    def _batch(self, texts: list[str], task: str) -> list[list[float]]:
        url = f"{API_BASE}/models/{self.model}:batchEmbedContents"
        body = {"requests": [self._request(t, task) for t in texts]}
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire(len(texts))
            try:
                resp = self._client.post(url, json=body, headers={"x-goog-api-key": self._key})
            except httpx.TimeoutException as exc:
                if attempt < self.max_retries:
                    self._sleep(min(2.0 * 2 ** attempt, MAX_RETRY_WAIT))
                    continue
                raise GeminiEmbeddingError(f"Gemini embeddings timed out: {exc}") from exc
            if resp.status_code == 200:
                embeddings = resp.json().get("embeddings") or []
                if len(embeddings) != len(texts):
                    raise GeminiEmbeddingError(
                        f"Gemini returned {len(embeddings)} vectors for {len(texts)} texts", status=200)
                return [_normalise(e.get("values") or []) for e in embeddings]
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                wait = suggested_wait(resp)
                if wait is not None and wait > MAX_RETRY_WAIT:
                    break  # a long wait means the daily/minute quota is gone: tell the user now
                wait = wait if wait is not None else min(2.0 * 2 ** attempt, MAX_RETRY_WAIT)
                logger.info("Gemini embeddings %s; retrying in %.1f s", resp.status_code, wait)
                self._sleep(wait)
                continue
            break
        raise GeminiEmbeddingError(describe_failure(resp), status=resp.status_code)
