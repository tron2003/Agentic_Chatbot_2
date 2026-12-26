"""Chat route: one model call with conversation memory. Tokens stream to the client.

Questions about the assistant itself ("what model are you?") are answered
without streaming, so the identity guardrail can correct a wrong claim before
anything is shown (services/identity_guard.py). So are requests for its
instructions (services/prompt_guard.py).
"""

from __future__ import annotations

import logging

from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from agentic_chatbot.components.llm_loader import get_llm
from agentic_chatbot.entity.chat_state import Chatbot
from agentic_chatbot.logging.logging_utils import ExecutionTimer
from agentic_chatbot.nodes.answer_guard import finish_answer
from agentic_chatbot.nodes.plain_call import answer_without_tools
from agentic_chatbot.prompts.prompt import build_chat_prompt
from agentic_chatbot.services.identity_guard import is_identity_question
from agentic_chatbot.services.prompt_guard import asks_for_prompt, with_reminder
from agentic_chatbot.utils.message_builder import context_window, latest_user_text, message_text, strip_think

logger = logging.getLogger(__name__)


async def chat_node(state: Chatbot, config: RunnableConfig) -> dict:
    with ExecutionTimer("chat_node", logger_instance=logger):
        question = latest_user_text(state.messages)
        quiet = is_identity_question(question) or asks_for_prompt(question)
        call_config = {**config, "tags": [*config.get("tags", []), "nostream"]} if quiet else config
        messages = [SystemMessage(content=with_reminder(build_chat_prompt(state.summary, state.user_memories), question))]
        messages.extend(context_window(state.messages))
        response = await answer_without_tools(get_llm("main"), messages, call_config)
        answer, meta = finish_answer(strip_think(message_text(response.content)), response, question,
                                     streamed=not quiet, route="chat")
        return {"messages": [AIMessage(content=answer, id=response.id, response_metadata=meta)]}
