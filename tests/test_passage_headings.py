"""Small passages start with the document title and section, so search can tell whose "14 days" it is."""

from __future__ import annotations

from langchain_core.documents import Document

from agentic_chatbot.services.doc_keywords import extract_keywords
from agentic_chatbot.utils.document_loader import DocumentLoader, without_heading

HANDBOOK = """# Kestrel Handbook

Kestrel moves events between services. It was built in 2019 by the platform team, who still own it today.

## Retention

Standard messages are kept for 7 days after they are written, and nobody can change that without approval.

Billing messages are kept for 400 days, because the finance audit policy asks for more than one full year.

```
# not a heading
```

After the block the section is still the same one, and this sentence is only here to fill the passage up.
"""


def _load(tmp_path, name, text, size=130, display=""):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return DocumentLoader(size, 0).load_documents(path, display)


def test_passages_name_their_document_and_section(tmp_path):
    chunks = _load(tmp_path, "h.md", HANDBOOK)
    by_text = {key: next(c for c in chunks if key in c.page_content) for key in ("400 days", "7 days", "still the same")}
    assert by_text["400 days"].page_content.startswith("Kestrel Handbook > Retention\nBilling")
    assert by_text["still the same"].page_content.startswith("Kestrel Handbook > Retention\n")
    assert by_text["7 days"].page_content.startswith("Kestrel Handbook\n## Retention")  # already says its section
    assert chunks[0].page_content.startswith("# Kestrel Handbook")                       # already says its title
    assert without_heading(by_text["400 days"]).startswith("Billing messages")
    assert not any("start_index" in c.metadata for c in chunks)


def test_without_headings_the_file_name_is_the_title(tmp_path):
    chunks = _load(tmp_path, "saved-copy.txt", "It is kept for 14 days.", display="Leave_policy-2026.txt")
    assert chunks[0].page_content == "Leave policy 2026\nIt is kept for 14 days."


def test_tables_keep_large_passages_and_code_gets_no_title(tmp_path):
    rows = "id,city\n" + "\n".join(f"{i},Oulu" for i in range(200))
    table = _load(tmp_path, "t.csv", rows)
    assert table[0].page_content.startswith("id,city") and len(table[0].page_content) > 900
    code = _load(tmp_path, "a.py", "# a comment\nprint(1)\n")
    assert code[0].page_content == "# a comment\nprint(1)"


def test_passage_size_and_count_follow_the_reranker(monkeypatch):
    from agentic_chatbot.core.settings import reset_caches
    from agentic_chatbot.services.knowledge_base import rag_config

    def sizes(cfg):
        return cfg["k"], cfg["chunk_size"], cfg["chunk_overlap"]

    monkeypatch.setenv("RAG_RERANK", "false")   # Render
    reset_caches()
    assert sizes(rag_config()) == (6, 600, 90)
    assert sizes(rag_config(reranked=True)) == (4, 400, 60)
    monkeypatch.setenv("RAG_RERANK", "true")    # the laptop
    reset_caches()
    assert sizes(rag_config()) == (4, 400, 60)
    assert sizes(rag_config(reranked=False)) == (6, 600, 90)  # the settings themselves weren't changed


def test_added_titles_do_not_become_keywords(tmp_path):
    chunks = _load(tmp_path, "h.md", HANDBOOK * 3)
    plain = [Document(page_content=without_heading(c)) for c in chunks]
    assert extract_keywords((without_heading(c) for c in chunks), "h.md") == extract_keywords(
        (c.page_content for c in plain), "h.md")
