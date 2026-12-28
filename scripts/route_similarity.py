"""
How similar are document questions and general questions to the nearest passage? Use it to set
``rag.route_similarity`` in config/config.yaml for an embedding model.

    python scripts/route_similarity.py gemini     # about 130 embedding requests
    python scripts/route_similarity.py ollama

Indexes the golden2 documents in memory (no database is touched) and prints every question, most similar first:
"DOC" is a document question that names no document, "doc+kw" one that does (routed by its keyword anyway), and
"general" one that belongs in chat. The threshold goes just above the closest "general" ones.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "evals")]

GENERAL = [
    # Near the documents' subjects, but not about them.
    "What is a message queue?", "How does exponential backoff work?", "Explain what a TLS certificate is.",
    "What is the difference between a snapshot and a backup?", "How do I write a leave request email to my manager?",
    "What is a dead-letter queue in general?", "How do truck drivers stay awake at night?", "What does an SLA mean?",
    "Write a Python function that retries a request three times.", "How do I free up disk space on Windows?",
    "What is idempotency?", "How do I ask a customer for a late payment politely?", "Explain HTTP status code 429.",
    "How many holidays do people in Finland get?", "What should I do after a car accident?",
    "How do credit card refunds work?",
    # Nothing to do with them.
    "hi dude", "Tell me a joke", "How do I learn Python fast?", "What is RAG?", "Fix this code: print('hi'",
    "I feel tired today", "Give me a workout plan", "Explain photosynthesis", "What's my name?",
    "Translate 'thank you' to Japanese", "Explain in two sentences what a message queue is.",
    "How do I kill a process that uses port 8000 on Linux?",
    "Explain SQL injection and how to protect a FastAPI app against it.", "Write a cover letter for a data analyst job",
]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    provider = sys.argv[1]
    import ci_gate

    with tempfile.TemporaryDirectory(prefix="reittia-route-", ignore_cleanup_errors=True) as ws:
        local = provider == "ollama"  # the laptop: reranker on, so smaller passages, and Ollama may need starting
        os.environ.update({**ci_gate.ISOLATED, "EMBEDDING_PROVIDER": provider, "WORKSPACE_DIR": ws,
                           "MODEL_SELECTION_PATH": str(Path(ws) / "ms.json"), "CONNECTIONS_PATH": str(Path(ws) / "conn.json"),
                           "RAG_RERANK": str(local).lower(), "OLLAMA_AUTOSTART": str(local).lower()})
        if local and (ROOT / "workspace" / "models").exists():
            shutil.copytree(ROOT / "workspace" / "models", Path(ws) / "models")

        from fastapi.testclient import TestClient

        from agentic_chatbot.api.app import create_app
        from agentic_chatbot.components.vector_store_loader import get_vector_store
        from agentic_chatbot.evals.client import EvalClient
        from agentic_chatbot.services.doc_keywords import mentioned_keywords

        dataset = ROOT / "evals" / "datasets" / "golden2"
        cases = [json.loads(line) for line in (dataset / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        rows = []
        with TestClient(create_app()) as http:
            client = EvalClient(http)
            project = client.project("Route similarity")
            for path in sorted((dataset / "docs").iterdir()):
                client.upload(path, project)
            docs = client.documents(project)
            store = get_vector_store()

            def nearest(question: str) -> float:
                return store.similarity_search_with_score(question, k=1)[0][1]

            for case in cases:
                question = case["question"]
                if case["expected_route"] == "rag" and not case.get("history"):
                    rows.append((nearest(question), "doc+kw" if mentioned_keywords(question, docs) else "DOC", question))
                elif case["expected_route"] == "chat":
                    rows.append((nearest(question), "general", question))
            rows += [(nearest(q), "general", q) for q in GENERAL]
    for score, kind, question in sorted(rows, reverse=True):
        print(f"{score:.3f}  {kind:8} {question[:110]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
