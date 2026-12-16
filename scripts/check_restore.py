"""
Check a Neon restore: compare a restored branch with production, table by table, read-only.

A backup only counts once a restore has worked. Neon keeps history (6 hours on the free plan, longer on paid
plans), so a "restore" is a new branch made from a moment in the past. The drill, about 10 minutes:

1. Neon console -> your project -> Branches -> Create branch. Parent: production; "Include data up to": a
   specific time, e.g. 30 minutes ago. Name it ``restore-check``.
2. Copy that branch's connection string (Connection details -> the branch, pooled or direct).
3. Run, with production's string from Render (DB_URI) and the branch's:

       $env:PROD_DB_URI = "postgresql://..."; $env:RESTORE_DB_URI = "postgresql://..."
       python scripts/check_restore.py
       python scripts/check_restore.py --json workspace/restore-check.json

4. Delete the ``restore-check`` branch (it counts towards the free plan's branch limit and compute hours).

What it reports for each table in the ``public`` schema (the app's ``chatbot_*`` tables, LangGraph's checkpoints
and memory, pgvector's ``langchain_pg_*``): rows in production, rows in the restored branch, and the difference.
It also shows the newest message in each, which says what moment the restore really holds. Fewer rows in the
restore is expected (it's the past); a table missing in the restore, or empty where production isn't, is not.

Read-only: both connections are opened read-only, and only ``SELECT`` statements are run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

LIST_TABLES = """
    SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') ORDER BY c.relname
"""


def _connect(uri: str) -> Any:
    import psycopg

    conn = psycopg.connect(uri, autocommit=True, connect_timeout=30)
    conn.read_only = True
    conn.execute("SET default_transaction_read_only = on")
    return conn


def snapshot(uri: str) -> dict[str, Any]:
    """Row counts per public table, plus the newest message time and the extension versions."""
    from psycopg import sql

    with _connect(uri) as conn:
        tables = [r[0] for r in conn.execute(LIST_TABLES).fetchall()]
        counts = {}
        for table in tables:
            counts[table] = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()[0]
        newest = None
        if "chatbot_messages" in tables:
            row = conn.execute("SELECT max(created_at) FROM chatbot_messages").fetchone()
            newest = row[0].isoformat() if row and row[0] else None
        extensions = dict(conn.execute("SELECT extname, extversion FROM pg_extension ORDER BY extname").fetchall())
    return {"counts": counts, "newest_message": newest, "extensions": extensions}


def compare(prod: dict[str, Any], restored: dict[str, Any]) -> dict[str, Any]:
    rows, problems = [], []
    for table in sorted(set(prod["counts"]) | set(restored["counts"])):
        p, r = prod["counts"].get(table), restored["counts"].get(table)
        rows.append({"table": table, "production": p, "restored": r,
                     "difference": None if p is None or r is None else r - p})
        if r is None:
            problems.append(f"{table}: missing in the restore")
        elif p is None:
            problems.append(f"{table}: only in the restore (dropped in production since then?)")
        elif p and not r:
            problems.append(f"{table}: empty in the restore, {p} rows in production")
    missing_ext = sorted(set(prod["extensions"]) - set(restored["extensions"]))
    if missing_ext:
        problems.append(f"extensions missing in the restore: {', '.join(missing_ext)}")
    return {"tables": rows, "problems": problems, "newest_message": {
        "production": prod["newest_message"], "restored": restored["newest_message"]}}


def render(result: dict[str, Any]) -> str:
    width = max([len(r["table"]) for r in result["tables"]] + [5])
    lines = [f"{'table':<{width}}  {'production':>10}  {'restored':>10}  {'diff':>7}"]
    for r in result["tables"]:
        fmt = lambda v: "-" if v is None else str(v)  # noqa: E731
        diff = "" if r["difference"] is None else f"{r['difference']:+d}"
        lines.append(f"{r['table']:<{width}}  {fmt(r['production']):>10}  {fmt(r['restored']):>10}  {diff:>7}")
    nm = result["newest_message"]
    lines += ["", f"newest message: production {nm['production']}, restored {nm['restored']}"]
    if result["problems"]:
        lines += ["", "PROBLEMS:"] + [f"  - {p}" for p in result["problems"]]
    else:
        lines += ["", "Restore looks complete: every table is there, and none is empty that shouldn't be."]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare a restored Neon branch with production (read-only).")
    parser.add_argument("--prod", default=os.getenv("PROD_DB_URI", ""), help="default: $PROD_DB_URI")
    parser.add_argument("--restored", default=os.getenv("RESTORE_DB_URI", ""), help="default: $RESTORE_DB_URI")
    parser.add_argument("--json", help="also write the result to this file")
    args = parser.parse_args(argv)
    if not args.prod or not args.restored:
        print("Set PROD_DB_URI and RESTORE_DB_URI (or --prod / --restored).", file=sys.stderr)
        return 2
    if args.prod == args.restored:
        print("Both connection strings are the same: point RESTORE_DB_URI at the restored branch.", file=sys.stderr)
        return 2

    started = time.perf_counter()
    result = compare(snapshot(args.prod), snapshot(args.restored))
    result["checked_at"] = time.strftime("%Y-%m-%d %H:%M")
    result["seconds"] = round(time.perf_counter() - started, 1)
    print(render(result))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2)
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
