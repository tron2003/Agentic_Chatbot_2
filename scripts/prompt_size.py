"""
How big is an agent request? Groq's free tier refuses any single request over 8,000 tokens (a 413), so this
prints what the agent route sends, in the same 4-characters-a-token estimate the fallback chain uses
(components/resilient_llm.py: request_tokens), for the setup in .env or the one on Render.

    python scripts/prompt_size.py               # this machine's setup (.env, local MCP servers if enabled)
    python scripts/prompt_size.py --render      # as on Render: no local MCP servers, web search on
    python scripts/prompt_size.py --json workspace/prompt-size.json

Rows: the system prompt (rules, memory, the spreadsheet schema when sheets exist), the tool definitions
(largest first), and the request after one and two rounds of web searches at their size limit
(``agent.max_tool_output_chars``). Nothing is sent to any model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _tokens(chars: int) -> int:
    return chars // 4


async def measure(render: bool) -> dict:
    if render:
        os.environ.update({"ENABLE_MCP": "false", "SERVE_FRONTEND": "false"})
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from agentic_chatbot.components.llm_loader import request_limit
    from agentic_chatbot.components.resilient_llm import request_tokens
    from agentic_chatbot.core.settings import config_section
    from agentic_chatbot.prompts.agent_prompt import build_agent_prompt
    from agentic_chatbot.tools.mcp_tools import get_agent_tools

    tools = get_agent_tools(include_kb=True)
    if asyncio.iscoroutine(tools):
        tools = await tools
    names = [t.name for t in tools]
    schemas = [convert_to_openai_tool(t) for t in tools]
    per_tool = sorted(((s["function"]["name"], _tokens(len(json.dumps(s)))) for s in schemas), key=lambda x: -x[1])
    system = build_agent_prompt(names, summary=None, user_memories=None)

    class _Bound:  # what request_tokens reads from a model with tools bound
        kwargs = {"tools": schemas}

    question = HumanMessage(content="Look up today's top technology news headline and summarise it in two sentences.")
    base = [SystemMessage(content=system), question]
    cap = int(config_section("agent").get("max_tool_output_chars", 12000))
    per_round = int(config_section("agent").get("web_results", 5))
    rounds = []
    messages = list(base)
    for n in (1, 2):
        call = {"name": "web_search", "args": {"query": f"query {n}"}, "id": f"c{n}"}
        messages += [AIMessage(content="", tool_calls=[call]),
                     ToolMessage(content="x" * cap, tool_call_id=f"c{n}", name="web_search")]
        rounds.append({"round": n, "tokens": request_tokens(messages, _Bound())})
    return {
        "setup": "render" if render else "this machine",
        "tools": len(tools),
        "system_prompt_tokens": _tokens(len(system)),
        "tool_definitions_tokens": sum(t for _, t in per_tool),
        "largest_tools": per_tool[:8],
        "first_request_tokens": request_tokens(base, _Bound()),
        "after_search_rounds": rounds,
        "tool_output_cap_chars": cap,
        "web_results_per_search": per_round,
        "groq_limit": request_limit("groq"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--render", action="store_true", help="measure as on Render: no local MCP servers")
    parser.add_argument("--json", default="", help="also save the numbers here")
    args = parser.parse_args()
    result = asyncio.run(measure(args.render))
    limit = result["groq_limit"] or None
    print(f"Agent request size ({result['setup']}), about 4 characters a token")
    print(f"  tools: {result['tools']}, definitions {result['tool_definitions_tokens']:,} tokens")
    for name, tokens in result["largest_tools"]:
        print(f"    {name:<32} {tokens:>6,}")
    print(f"  system prompt: {result['system_prompt_tokens']:,} tokens")
    print(f"  first request: {result['first_request_tokens']:,} tokens")
    for r in result["after_search_rounds"]:
        print(f"  after {r['round']} search round(s) at the {result['tool_output_cap_chars']:,}-character cap: "
              f"{r['tokens']:,} tokens")
    if limit:
        over = [r["round"] for r in result["after_search_rounds"] if r["tokens"] > limit]
        first = "over" if result["first_request_tokens"] > limit else "within"
        print(f"  Groq limit here: {limit:,}. First request {first} it"
              + (f"; over it after round {over[0]}." if over else "."))
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"Saved {args.json}")


if __name__ == "__main__":
    main()
