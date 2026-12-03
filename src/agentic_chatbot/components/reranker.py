"""
Rerank retrieved passages with a small cross-encoder (``rag.rerank: true``).

Vector search ranks passages by how close their embeddings are to the query's,
which misses passages that answer the question in different words and ranks
near-duplicates high. A cross-encoder reads the question and each passage
together and scores how well the passage answers it: slower per passage, so it
only re-orders the ~20 candidates the vector search found.

Two backends (``rag.rerank_backend``):

* ``flashrank`` (default): ONNX models that run on the CPU without PyTorch
  (``pip install flashrank``). ``ms-marco-MiniLM-L-12-v2`` is ~34 MB and scores
  20 passages in well under a second on a laptop; ``ms-marco-TinyBERT-L-2-v2``
  is ~4 MB and faster still. The model downloads once into ``workspace/models``.
* ``cross-encoder``: sentence-transformers models (pulls in PyTorch), for
  example ``cross-encoder/ms-marco-MiniLM-L-6-v2``.

If the backend isn't installed or the model can't be loaded, reranking is
skipped with one warning and the vector-search order is kept.
"""

from __future__ import annotations

import logging
import threading
import time
from functools import lru_cache
from typing import Any

from langchain_core.documents import Document

from agentic_chatbot.core.flags import as_flag
from agentic_chatbot.core.settings import config_section, get_settings

logger = logging.getLogger(__name__)

DEFAULT_FLASHRANK_MODEL = "ms-marco-MiniLM-L-12-v2"
DEFAULT_CROSS_ENCODER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
MAX_PASSAGE_CHARS = 2000  # the models read ~512 tokens; longer text is truncated anyway


class Reranker:
    backend = "none"

    def __init__(self, model_name: str):
        self.model_name = model_name
        self._lock = threading.Lock()  # ONNX/PyTorch sessions are shared; score one request at a time

    def scores(self, query: str, texts: list[str]) -> list[float]:  # pragma: no cover - overridden
        raise NotImplementedError

    def rerank(self, query: str, docs: list[Document], top_k: int = 4) -> list[Document]:
        """The ``top_k`` best passages for ``query``, best first, each with ``metadata['rerank_score']``."""
        if not docs:
            return docs
        texts = [d.page_content[:MAX_PASSAGE_CHARS] for d in docs]
        with self._lock:
            scores = self.scores(query, texts)
        ranked = sorted(zip(docs, scores, strict=True), key=lambda pair: pair[1], reverse=True)
        out = []
        for doc, score in ranked[:top_k]:
            doc.metadata["rerank_score"] = round(float(score), 4)
            out.append(doc)
        return out


class FlashRankReranker(Reranker):
    backend = "flashrank"

    def __init__(self, model_name: str = DEFAULT_FLASHRANK_MODEL):
        super().__init__(model_name)
        from flashrank import Ranker  # type: ignore[import-not-found]

        cache = get_settings().workspace_dir / "models" / "flashrank"
        cache.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        self._ranker = Ranker(model_name=model_name, cache_dir=str(cache), log_level="WARNING")
        logger.info("Reranker ready: flashrank %s (%.1f s)", model_name, time.monotonic() - started)

    def scores(self, query: str, texts: list[str]) -> list[float]:
        from flashrank import RerankRequest  # type: ignore[import-not-found]

        passages = [{"id": i, "text": t} for i, t in enumerate(texts)]
        results = self._ranker.rerank(RerankRequest(query=query, passages=passages))
        by_id = {int(r["id"]): float(r["score"]) for r in results}
        return [by_id.get(i, float("-inf")) for i in range(len(texts))]


class CrossEncoderReranker(Reranker):
    backend = "cross-encoder"

    def __init__(self, model_name: str = DEFAULT_CROSS_ENCODER_MODEL):
        super().__init__(model_name)
        from sentence_transformers import CrossEncoder  # type: ignore[import-not-found]

        self.model = CrossEncoder(model_name)
        logger.info("Reranker ready: cross-encoder %s", model_name)

    def scores(self, query: str, texts: list[str]) -> list[float]:
        return [float(s) for s in self.model.predict([(query, t) for t in texts])]


def rerank_settings() -> dict[str, Any]:
    cfg = config_section("rag")
    backend = str(cfg.get("rerank_backend") or "flashrank").strip().lower()
    model = str(cfg.get("rerank_model") or "").strip()
    if backend == "flashrank" and (not model or "/" in model):
        model = DEFAULT_FLASHRANK_MODEL       # a sentence-transformers name left over from the old config
    if backend == "cross-encoder" and (not model or "/" not in model):
        model = DEFAULT_CROSS_ENCODER_MODEL
    return {"enabled": as_flag(cfg.get("rerank"), default=False), "backend": backend, "model": model}


@lru_cache(maxsize=4)
def _load(backend: str, model_name: str) -> Reranker | None:
    try:
        if backend == "flashrank":
            return FlashRankReranker(model_name)
        if backend in {"cross-encoder", "cross_encoder", "sentence-transformers"}:
            return CrossEncoderReranker(model_name)
        logger.warning("Unknown rag.rerank_backend %r; use flashrank or cross-encoder. Skipping rerank.", backend)
    except ImportError:
        package = "flashrank" if backend == "flashrank" else "sentence-transformers"
        logger.warning("rag.rerank is on but %s isn't installed (pip install %s); skipping rerank", package, package)
    except Exception as exc:  # noqa: BLE001 - a missing model must not break document Q&A
        logger.warning("Couldn't load reranker %s (%s): %s; skipping rerank", model_name, backend, exc)
    return None


def get_reranker(model_name: str | None = None, backend: str | None = None) -> Reranker | None:
    """The configured reranker, loaded once; None when it's off or can't be loaded."""
    cfg = rerank_settings()
    return _load((backend or cfg["backend"]).lower(), model_name or cfg["model"])


def reset_reranker() -> None:
    _load.cache_clear()


def describe() -> dict[str, Any]:
    """For /api/meta."""
    cfg = rerank_settings()
    loaded = _load.cache_info().currsize > 0
    return {**cfg, "loaded": loaded}
