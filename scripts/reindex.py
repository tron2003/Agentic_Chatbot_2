"""
Move the document library to a new embedding model without uploading the files again.

Vectors from different models can't be compared (qwen3-embedding makes 1024
numbers, gemini-embedding-001 768), so each model gets its own pgvector
collection. The passages' text is already stored next to the old vectors, so
this script reads it from the old collection and embeds it again into the
collection the app now uses. Chunk IDs stay the same, so the document registry
doesn't change.

It can be stopped and run again: passages already in the new collection are
skipped. That matters on Gemini's free tier (about 1,000 requests a day).

Usage (from the project folder):
    # 1. in .env: EMBEDDING_PROVIDER=gemini, GEMINI_API_KEY=..., RAG_COLLECTION=chatbot_docs_gemini768
    # 2. then:
    python scripts/reindex.py --from-collection chatbot_docs
    python scripts/reindex.py --from-collection chatbot_docs --dry-run   # only count
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def plan(doc_chunk_ids: list[str], present: set[str]) -> list[str]:
    """The chunk IDs still to embed, in document order."""
    return [cid for cid in doc_chunk_ids if cid not in present]


def batches(items: list[Any], size: int) -> list[list[Any]]:
    size = max(1, size)
    return [items[i:i + size] for i in range(0, len(items), size)]


async def run(args: argparse.Namespace) -> int:
    from langchain_core.embeddings import DeterministicFakeEmbedding
    from langchain_postgres import PGVector

    from agentic_chatbot.components.embedding_loader import embedding_signature
    from agentic_chatbot.components.embedding_runtime import run_embedding
    from agentic_chatbot.components.vector_store_loader import get_vector_store, vector_backend
    from agentic_chatbot.core.settings import config_section, get_settings, sqlalchemy_uri
    from agentic_chatbot.core.tenancy import ALL_USERS, as_user
    from agentic_chatbot.services.store import get_store, init_store

    settings = get_settings()
    uri = settings.effective_vector_db_uri
    if not uri:
        print("No VECTOR_DB_URI / DB_URI: nothing to re-index (the in-memory store starts empty anyway).")
        return 2
    target = str(config_section("rag").get("collection") or "chatbot_docs")
    if target == args.from_collection:
        print(f"RAG_COLLECTION is still '{target}'. Set it to a new name first, e.g. {target}_gemini768.")
        return 2

    # Reading old passages never embeds anything, so any embeddings object will do for the source.
    source = PGVector(embeddings=DeterministicFakeEmbedding(size=8), collection_name=args.from_collection,
                      connection=sqlalchemy_uri(uri), use_jsonb=True, create_extension=False)
    dest = await asyncio.to_thread(get_vector_store)
    if vector_backend() != "pgvector":
        print("The vector database isn't reachable, so there is nowhere to write. Check VECTOR_DB_URI / DB_URI.")
        return 2

    await init_store()
    with as_user(ALL_USERS):
        docs = await get_store().list_documents()
    batch_size = args.batch or int(config_section("embeddings").get("batch_size") or 16)
    print(f"{len(docs)} document(s): '{args.from_collection}' -> '{target}' with {embedding_signature()}")

    started, embedded, missing_total = time.monotonic(), 0, 0
    for doc in docs:
        ids = list(doc.get("chunk_ids") or [])
        if not ids:
            continue
        present = {d.id for d in await asyncio.to_thread(dest.get_by_ids, ids) if d.id}
        todo = plan(ids, present)
        if not todo:
            print(f"  {doc['name']}: already done ({len(ids)} passages)")
            continue
        passages = await asyncio.to_thread(source.get_by_ids, todo)
        missing = len(todo) - len(passages)
        missing_total += missing
        note = f", {missing} not found in '{args.from_collection}'" if missing else ""
        print(f"  {doc['name']}: {len(passages)} to embed of {len(ids)}{note}")
        if args.dry_run:
            embedded += len(passages)
            continue
        for batch in batches(passages, batch_size):
            await run_embedding(dest.add_documents, batch, ids=[d.id for d in batch],
                                what=f"re-indexing {doc['name']}")
            embedded += len(batch)
    took = time.monotonic() - started
    verb = "would embed" if args.dry_run else "embedded"
    rate = f" ({embedded / took * 60:.0f} passages/min)" if embedded and took > 1 and not args.dry_run else ""
    print(f"Done: {verb} {embedded} passage(s) in {took:.1f} s{rate}.")
    if missing_total:
        print(f"{missing_total} passage(s) weren't in '{args.from_collection}': add those documents again.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-embed stored passages into the current RAG_COLLECTION.")
    parser.add_argument("--from-collection", required=True, help="the old collection name, e.g. chatbot_docs")
    parser.add_argument("--batch", type=int, default=0, help="passages per embedding call (default: EMBED_BATCH_SIZE)")
    parser.add_argument("--dry-run", action="store_true", help="only count what would be embedded")
    args = parser.parse_args(argv)
    if sys.platform == "win32":  # psycopg's async mode needs the selector loop on Windows
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
