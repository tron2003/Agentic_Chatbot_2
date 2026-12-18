"""Agent look-ups number their sources once per turn (nodes/agent_node.py: _Loop.number, renumber)."""

from langchain_core.messages import ToolMessage

from agentic_chatbot.nodes import agent_node
from agentic_chatbot.tools.web_tool import _format


def _web(urls):
    results = [{"title": f"Page {u}", "url": f"https://example.com/{u}", "content": f"text {u}"} for u in urls]
    text, sources = _format(None, results, "tavily")
    return ToolMessage(content=text, tool_call_id="c", name="web_search", artifact=sources)


def _docs(names):
    blocks = [f"[{i}] ({n}, page 1)\npassage {n}" for i, n in enumerate(names, start=1)]
    sources = [{"kind": "doc", "title": n, "page": 1, "doc_id": f"d-{n}", "chunk": 0} for n in names]
    return ToolMessage(content="\n\n".join(blocks), tool_call_id="k", name="search_knowledge_base", artifact=sources)


def test_two_searches_share_one_numbering_and_repeats_keep_their_number():
    loop = agent_node._Loop([])
    first, second, docs = _web(["a", "b"]), _web(["c", "a"]), _docs(["handbook.md"])
    loop.record({"id": "1", "name": "web_search", "args": {}}, first)
    loop.record({"id": "2", "name": "web_search", "args": {}}, second)
    loop.record({"id": "3", "name": "search_knowledge_base", "args": {}}, docs)

    assert [(s["index"], s.get("url") or s["title"]) for s in loop.sources] == [
        (1, "https://example.com/a"), (2, "https://example.com/b"), (3, "https://example.com/c"), (4, "handbook.md")]
    assert first.content.startswith("[1] Page a") and "\n\n[2] Page b" in first.content
    assert second.content.startswith("[3] Page c"), "the second search continues the numbering"
    assert "\n\n[1] Page a" in second.content, "a page found again keeps its first number"
    assert docs.content.startswith("[4] (handbook.md, page 1)")


def test_renumber_leaves_other_shapes_alone():
    assert agent_node.renumber("[2] starts at two\n[3] x", [5, 6]) == "[2] starts at two\n[3] x"
    assert agent_node.renumber("no markers", [1]) == "no markers"
    assert agent_node.renumber("[1] a\n[2] b\n[3] c", [7, 8]) == "[1] a\n[2] b\n[3] c", "more markers than sources"
    assert agent_node.renumber("[1] a\n[2] b", [7, 8, 9]) == "[7] a\n[8] b", "output cut short"
    assert agent_node.renumber("see [1] inline\n[1] block", [4]) == "see [1] inline\n[4] block"


def test_state_from_a_paused_turn_keeps_its_numbers():
    loop = agent_node._Loop([])
    loop.sources = [{"kind": "web", "title": "A", "url": "https://example.com/a", "index": 1}]
    message = _web(["b", "a"])
    loop.record({"id": "1", "name": "web_search", "args": {}}, message)
    assert message.content.startswith("[2] Page b") and "\n\n[1] Page a" in message.content
