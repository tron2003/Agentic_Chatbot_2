"""
Retrieval for one question: rewrite a follow-up into a standalone query, search
with both forms, rerank. Shared by the documents route of the graph
(nodes/rag_node.py), the search API the eval harness uses, and the agent's
knowledge-base tool (which writes its own standalone queries, so it skips the
rewrite).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from langchain_core.documents import Document
from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig

from agentic_chatbot.services.knowledge_base import get_knowledge_base
from agentic_chatbot.services.query_rewriter import rewrite_failure, rewrite_query


@dataclass
class Retrieval:
    query: str                 # the question as the user wrote it
    search_query: str          # what was searched first (the rewritten question, or the same text)
    docs: list[Document] = field(default_factory=list)
    rewrite_failed: str | None = None  # why a rewrite fell back to the question as typed (rate limit, timeout)

    @property
    def rewritten(self) -> bool:
        return self.search_query.strip() != self.query.strip()

    @property
    def reranked(self) -> bool:
        return any("rerank_score" in d.metadata for d in self.docs)


async def retrieve(question: str, messages: Sequence[BaseMessage] = (), summary: str | None = None, *,
                   rewrite: bool | None = None, rerank: bool | None = None, k: int | None = None,
                   config: RunnableConfig | None = None) -> Retrieval:
    search_query = await rewrite_query(messages, question, summary, config=config, enabled=rewrite)
    result = Retrieval(query=question, search_query=search_query, rewrite_failed=rewrite_failure())
    # Search the rewritten query first and the original as well: if the rewrite drifted, the
    # original's candidates are still there for the reranker (which scores against the rewrite).
    extra = [question] if result.rewritten else []
    result.docs = await get_knowledge_base().search(search_query, extra_queries=extra, rerank=rerank, k=k)
    return result
