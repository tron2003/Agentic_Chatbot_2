"""RAG route: retrieve passages from the knowledge base, answer with citations.

Retrieval (services/retrieval.py) rewrites a follow-up into a standalone query
first ("its limits" → "limitations of MuRAG"), searches, and reranks.
"""

from __future__ import annotations

import logging

from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from agentic_chatbot.components.llm_loader import get_llm
from agentic_chatbot.entity.chat_state import Chatbot
from agentic_chatbot.exception.exception import VectorStoreException
from agentic_chatbot.logging.logging_utils import ExecutionTimer
from agentic_chatbot.nodes.answer_guard import finish_answer
from agentic_chatbot.nodes.events import emit, step
from agentic_chatbot.nodes.plain_call import answer_without_tools
from agentic_chatbot.prompts.rag_prompt import build_rag_prompt, passages_block
from agentic_chatbot.services.prompt_guard import asks_for_prompt, with_reminder
from agentic_chatbot.services.retrieval import retrieve
from agentic_chatbot.services.untrusted import report, with_data
from agentic_chatbot.utils.message_builder import context_window, latest_user_text, message_text, strip_think

logger = logging.getLogger(__name__)


async def rag_node(state: Chatbot, config: RunnableConfig) -> dict:
    with ExecutionTimer("rag_node", logger_instance=logger):
        question = latest_user_text(state.messages)
        step_id = "retrieval"
        step("retrieval", "Searching your documents", question[:160], step_id=step_id, status="running")

        failed = False
        search_query = question
        try:
            result = await retrieve(question, state.messages, state.summary, config=config)
            docs, search_query = result.docs, result.search_query
            if result.rewritten:
                step("retrieval", "Searching your documents", f"Searching for: {search_query[:160]}",
                     step_id=step_id, status="running")
        except VectorStoreException as exc:
            logger.error("Retrieval failed: %s", exc)
            step("retrieval", "Document search failed", exc.public_message, step_id=step_id, status="error")
            docs, failed = [], True

        sources = []
        for i, doc in enumerate(docs, start=1):
            name = doc.metadata.get("source_name", "document")
            page = doc.metadata.get("page")
            sources.append({
                "kind": "doc",
                "index": i,
                "title": name,
                "page": page,
                "doc_id": doc.metadata.get("doc_id"),
                "chunk": doc.metadata.get("chunk"),
                "snippet": doc.page_content.strip()[:280],
            })

        files = sorted({s["title"] for s in sources})
        if docs:
            found = f"Found {len(docs)} passage{'s' if len(docs) != 1 else ''} in {len(files)} document{'s' if len(files) != 1 else ''}"
            detail = ", ".join(files)
            if search_query != question:
                detail = f"Searched for: {search_query[:160]} · {detail}"
            step("retrieval", found, detail, step_id=step_id)
            emit({"type": "sources", "items": sources})
        elif not failed:
            step("retrieval", "No matching passages", "Answering with what the model knows.", step_id=step_id)

        # The passages go into the user turn, fenced as data (services/untrusted.py), not into the system prompt.
        block, flagged = passages_block(docs)
        report(flagged, step_id="safety-rag")
        messages = [SystemMessage(content=with_reminder(build_rag_prompt(state.summary, state.user_memories), question)),
                    *with_data(context_window(state.messages), block)]
        quiet = asks_for_prompt(question)
        call_config = {**config, "tags": [*config.get("tags", []), "nostream"]} if quiet else config
        response = await answer_without_tools(get_llm("main"), messages, call_config)
        answer, meta = finish_answer(strip_think(message_text(response.content)), response, question,
                                     streamed=not quiet, route="rag")
        return {"messages": [AIMessage(content=answer, id=response.id, response_metadata=meta)]}
