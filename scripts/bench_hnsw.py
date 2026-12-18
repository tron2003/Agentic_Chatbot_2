"""
HNSW against exact vector search on a seeded corpus, with EXPLAIN ANALYZE: the numbers behind rag.hnsw.

    $env:TEST_DB_URI = "postgresql://chatbot:change-me@127.0.0.1:5432/reittia_test"   # a throwaway database
    python scripts/bench_hnsw.py                       # 100,000 chunks of 768 numbers (Gemini's size)
    python scripts/bench_hnsw.py --rows 20000 --json workspace/hnsw.json

The corpus is made inside Postgres (no embedding calls): 300 cluster centres, each chunk a centre plus noise,
which clusters the way real embeddings do (uniform random vectors would make any index look bad). 2,000
documents belong to 50 users. Queries are a centre plus fresh noise; each runs:

* unfiltered, and filtered to one user's documents (the app's ``doc_id = ANY(...)``, 2% of the corpus);
* exactly (index scans off: what PGVector does today) and through the collection's HNSW index, built with
  the app's own SQL (services/vector_index.py), with ``hnsw.iterative_scan = relaxed_order``.

It reports the server's execution time from EXPLAIN ANALYZE (p50 / p95), recall@10 of the index against the
exact answer, and the build time and size of the index. Everything lives in a throwaway collection that is
deleted at the end (``--keep`` to keep it). Never point this at production.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CENTRES, DOCS, USERS = 300, 2000, 50


def _ms(values: list[float]) -> tuple[float, float]:
    values = sorted(values)
    return round(statistics.median(values), 2), round(values[min(len(values) - 1, int(len(values) * 0.95))], 2)


def seed(conn, cid: str, rows: int, dims: int) -> float:
    started = time.monotonic()
    # "WHERE c >= 0" ties the subquery to each row (a new random vector per centre) without putting the outer
    # column inside array_agg, which would make it the outer query's aggregate.
    conn.execute(f"CREATE TEMP TABLE centres AS SELECT c, (SELECT array_agg((random() - 0.5)::float4) "
                 f"FROM generate_series(1, {dims}) WHERE c >= 0) AS v FROM generate_series(0, {CENTRES - 1}) c")
    batch = 10_000
    for start in range(0, rows, batch):
        conn.execute(f"""
            INSERT INTO langchain_pg_embedding (id, collection_id, embedding, document, cmetadata)
            SELECT 'bench-' || g, '{cid}', (SELECT array_agg(x + (random() - 0.5)::float4 * 0.6) FROM unnest(ct.v) x)::vector,
                   'chunk ' || g,
                   jsonb_build_object('doc_id', 'd' || (g % {DOCS}), 'owner_id', 'u' || ((g % {DOCS}) % {USERS}))
            FROM generate_series({start}, {min(rows, start + batch) - 1}) g
            JOIN centres ct ON ct.c = g % {CENTRES}""")
        print(f"  seeded {min(rows, start + batch):,} / {rows:,}", flush=True)
    conn.execute("ANALYZE langchain_pg_embedding")
    return time.monotonic() - started


def queries(conn, n: int, dims: int) -> list[str]:
    rows = conn.execute(f"SELECT (SELECT array_agg(x + (random() - 0.5)::float4 * 0.6) FROM unnest(v) x)::vector::text "
                        f"FROM centres ORDER BY random() LIMIT {n}").fetchall()
    return [r[0] for r in rows]


def run(conn, sql: str, params: dict, exact: bool, ef: int) -> tuple[float, list[str], bool]:
    """(execution ms from EXPLAIN ANALYZE, ids returned, whether the plan used an HNSW index)."""
    with conn.transaction():
        if exact:
            conn.execute("SET LOCAL enable_indexscan = off")
        conn.execute(f"SET LOCAL hnsw.ef_search = {ef}")
        conn.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
        # the app's query, with psycopg's %(name)s placeholders instead of SQLAlchemy's :name
        q = sql.replace(":q", "%(q)s").replace(":limit", "%(limit)s").replace(":doc_ids", "%(doc_ids)s")
        plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + q, params).fetchone()[0][0]
        ids = [r[0] for r in conn.execute(q, params).fetchall()]
    return float(plan["Execution Time"]), ids, "ix_hnsw_" in json.dumps(plan)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--uri", default=os.environ.get("TEST_DB_URI", ""), help="throwaway database (TEST_DB_URI)")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--dims", type=int, default=768)
    parser.add_argument("--queries", type=int, default=30)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--json", default="")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    if not args.uri:
        raise SystemExit("Set TEST_DB_URI (or --uri) to a throwaway Postgres with pgvector.")

    import psycopg

    from agentic_chatbot.core.migrate import upgrade
    from agentic_chatbot.core.settings import pg_conninfo
    from agentic_chatbot.services.vector_index import index_name, index_sql, search_sql

    upgrade(args.uri)  # migration 0002's (collection_id, doc_id) index, as in production
    name = f"bench_hnsw_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(pg_conninfo(args.uri), autocommit=True) as conn:
        from langchain_core.embeddings import DeterministicFakeEmbedding
        from langchain_postgres import PGVector

        from agentic_chatbot.core.settings import sqlalchemy_uri

        PGVector(embeddings=DeterministicFakeEmbedding(size=args.dims), collection_name=name,
                 connection=sqlalchemy_uri(args.uri), use_jsonb=True)  # creates the tables and the collection
        cid = conn.execute("SELECT uuid::text FROM langchain_pg_collection WHERE name = %s", (name,)).fetchone()[0]
        try:
            print(f"Seeding {args.rows:,} chunks of {args.dims} numbers into {name}…")
            seed_s = seed(conn, cid, args.rows, args.dims)
            qs = queries(conn, args.queries, args.dims)
            owner_docs = [f"d{i}" for i in range(DOCS) if i % USERS == 7]  # one user's documents
            cases = {"all documents": None, f"one user's ({len(owner_docs)} docs)": owner_docs}

            def measure(exact: bool) -> dict:
                out = {}
                for label, docs in cases.items():
                    times, ids, used = [], [], []
                    for q in qs:
                        params = {"q": q, "limit": args.k, **({"doc_ids": docs} if docs else {})}
                        ms, got, hnsw = run(conn, search_sql(cid, args.dims, docs is not None), params, exact, 100)
                        times.append(ms)
                        ids.append(got)
                        used.append(hnsw)
                    out[label] = {"times": times, "ids": ids, "used_hnsw": sum(used)}
                return out

            print("Exact search (no index)…")
            exact = measure(exact=True)
            print("Building the HNSW index (m=16, ef_construction=64)…")
            conn.execute("SET maintenance_work_mem = '512MB'")
            # A parallel build shares that memory through /dev/shm, which is 64 MB in a default Docker container
            # ("could not resize shared memory segment ... No space left on device"). Serial needs none.
            conn.execute("SET max_parallel_maintenance_workers = 0")
            started = time.monotonic()
            conn.execute(index_sql(cid, args.dims))
            build_s = time.monotonic() - started
            size = conn.execute("SELECT pg_size_pretty(pg_relation_size(%s::regclass))", (index_name(cid),)).fetchone()[0]
            print("Through the index…")
            hnsw = measure(exact=False)

            report = {"rows": args.rows, "dims": args.dims, "queries": len(qs), "k": args.k,
                      "seed_seconds": round(seed_s, 1), "index_build_seconds": round(build_s, 1),
                      "index_size": size, "cases": {}}
            print(f"\n{args.rows:,} chunks x {args.dims} dims; index built in {build_s:.1f} s, {size}\n")
            print(f"| search | exact p50 / p95 ms | HNSW p50 / p95 ms | recall@{args.k} | plans using HNSW |")
            print("|---|---|---|---|---|")
            for label in cases:
                e, h = exact[label], hnsw[label]
                recall = statistics.mean(len(set(a) & set(b)) / max(1, len(b)) for a, b in zip(h["ids"], e["ids"],
                                                                                              strict=True))
                row = {"exact_ms": _ms(e["times"]), "hnsw_ms": _ms(h["times"]), "recall": round(recall, 3),
                       "hnsw_plans": f"{h['used_hnsw']}/{len(qs)}"}
                report["cases"][label] = row
                print(f"| {label} | {row['exact_ms'][0]} / {row['exact_ms'][1]} | {row['hnsw_ms'][0]} / "
                      f"{row['hnsw_ms'][1]} | {row['recall']:.3f} | {row['hnsw_plans']} |")
            if args.json:
                Path(args.json).write_text(json.dumps(report, indent=2), encoding="utf-8")
                print(f"\nSaved {args.json}")
        finally:
            if not args.keep:
                conn.execute(f"DROP INDEX IF EXISTS {index_name(cid)}")
                conn.execute("DELETE FROM langchain_pg_embedding WHERE collection_id = %s", (cid,))
                conn.execute("DELETE FROM langchain_pg_collection WHERE uuid = %s", (cid,))


if __name__ == "__main__":
    main()
