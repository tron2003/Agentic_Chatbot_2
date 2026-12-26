"""A model call for the routes that have no tools (chat and documents).

gpt-oss sometimes calls a tool anyway, for example when a file request lands in chat because the router was rate
limited. Groq then refuses the whole answer: "Tool choice is none, but model called a tool". Asking once more, with
a note that there are no tools, gets the user an answer instead of an error.
"""

from __future__ import annotations

import logging

from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from agentic_chatbot.components.resilient_llm import called_a_missing_tool
from agentic_chatbot.nodes.events import emit

logger = logging.getLogger(__name__)

NO_TOOLS = ("\nYou have no tools for this reply: don't call any. Answer in plain text. If the request needs a file, the web "
            "or another tool, say so in one sentence and suggest switching on Deep research for it.\n")


async def answer_without_tools(llm, messages: list[BaseMessage], config: RunnableConfig) -> AIMessage:
    try:
        return await llm.ainvoke(messages, config=config)
    except Exception as exc:
        if not called_a_missing_tool(exc):
            raise
        logger.warning("The model called a tool on a route without tools; asking again")
        emit({"type": "draft_reset"})
        system, *rest = messages
        return await llm.ainvoke([SystemMessage(content=f"{system.content}{NO_TOOLS}"), *rest], config=config)
