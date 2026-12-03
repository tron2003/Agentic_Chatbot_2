"""Routing questions that name something from the user's documents to document search."""

import asyncio
from pathlib import Path

from agentic_chatbot.entity.router import Router
from agentic_chatbot.nodes.router_node import apply_document_intent, heuristic_route
from agentic_chatbot.services.doc_keywords import KEYWORDS_VERSION, extract_keywords, mentioned_keywords

SAMPLE = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "sample" / "docs"


def test_keywords_are_names_and_codes_not_ordinary_words():
    kestrel = extract_keywords([(SAMPLE / "kestrel-handbook.md").read_text(encoding="utf-8")], "kestrel-handbook.md")
    assert kestrel[0] == "Kestrel" and "KQ-429" in kestrel
    assert not {"Messages", "Retention", "Producers", "Handbook", "Queue", "TLS", "UTC"} & set(kestrel)
    ledger = extract_keywords([(SAMPLE / "ledgerline-billing-guide.md").read_text(encoding="utf-8")], "ledgerline-billing-guide.md")
    assert "Ledgerline" in ledger and "Billing" not in ledger

    paper = extract_keywords(["MuRAG retrieves images. We compare MuRAG with REALM on WebQA. REALM is text-only. "
                              "Results on WebQA improve, and MuRAG wins."], "murag.pdf")
    assert {"MuRAG", "WebQA", "REALM"} <= set(paper)
    assert extract_keywords(["The cat sat. The cat ran. Cats are fine."]) == []

    form = extract_keywords(["Applicant Name: A City: Pune. Fill the Name and City, the Name and City again. "
                             "Use GET and POST, GET again and POST again. Write to the GATE office about the GATE score."],
                            "ApplicationForm.pdf")
    assert "GATE" in form and not {"Name", "City", "GET", "POST", "Application", "Form"} & set(form)


def test_mentioned_keywords_match_whole_words_only():
    docs = [{"name": "kestrel-handbook.md", "keywords": ["Kestrel", "KQ-429"]}]
    assert mentioned_keywords("what does kestrel do with KQ-429?", docs)[0] == ("Kestrel", "kestrel-handbook.md")
    assert mentioned_keywords("tell me about kestrels in the wild", docs) == []
    assert mentioned_keywords("anything", [{"name": "x", "keywords": []}]) == []


def test_document_intent_only_overrides_chat():
    docs = [{"name": "kestrel-handbook.md", "keywords": ["Kestrel"]}]
    chat = Router(route="chat", reason="general")
    moved = apply_document_intent(chat, "What is the maximum Kestrel message size?", docs)
    assert moved.route == "rag" and "kestrel-handbook.md" in moved.reason
    assert apply_document_intent(chat, "What's the capital of France?", docs).route == "chat"
    agent = Router(route="agent", reason="current")
    assert apply_document_intent(agent, "latest Kestrel release news", docs).route == "agent"
    assert heuristic_route("max Kestrel message size", True, docs).route == "rag"
    assert heuristic_route("max Kestrel message size", False, docs).route == "chat"


def test_upload_stores_keywords_and_routes_by_them(client, stream):
    body = (SAMPLE / "kestrel-handbook.md").read_bytes()
    doc = client.post("/api/documents", files=[("files", ("kestrel-handbook.md", body, "text/markdown"))]).json()
    assert "Kestrel" in doc["results"][0]["document"]["keywords"]
    assert "Kestrel" in client.get("/api/documents").json()[0]["keywords"]

    # The demo router knows nothing about Kestrel and says chat; the document term moves it to documents.
    events = stream({"message": "What is the maximum Kestrel message size?"})
    route = next(e for e in events if e["type"] == "route")
    assert route["route"] == "rag" and "Kestrel" in route["reason"]
    assert next(e for e in stream({"message": "What's the capital of France?"}) if e["type"] == "route")["route"] == "chat"


def test_router_prompt_lists_document_terms():
    from agentic_chatbot.prompts.router_prompt import build_router_prompt

    prompt = build_router_prompt(["kestrel-handbook.md"], [], None, {"kestrel-handbook.md": ["Kestrel", "KQ-429"]})
    assert "kestrel-handbook.md (mentions Kestrel, KQ-429)" in prompt


def test_backfill_adds_keywords_to_older_documents(client):
    from agentic_chatbot.services.knowledge_base import get_knowledge_base
    from agentic_chatbot.services.store import get_store

    body = (SAMPLE / "ledgerline-billing-guide.md").read_bytes()
    doc_id = client.post("/api/documents", files=[("files", ("ledgerline.md", body, "text/markdown"))]).json()["results"][0]["document"]["id"]

    async def go():
        await get_store().set_document_keywords(doc_id, ["City", "Name"], 1)  # keyworded by older rules
        n = await get_knowledge_base().backfill_keywords()
        again = await get_knowledge_base().backfill_keywords()  # nothing left to do
        return n, again, await get_store().get_document(doc_id)

    n, again, doc = asyncio.run(go())
    assert n == 1 and again == 0
    assert "Ledgerline" in doc["keywords"] and "City" not in doc["keywords"]
    assert doc["keywords_version"] == KEYWORDS_VERSION
