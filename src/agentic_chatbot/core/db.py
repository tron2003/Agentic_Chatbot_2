"""
Quick Postgres reachability check, shared by the chat store, the LangGraph
checkpointer and the vector store.

One short probe (cached per URI) instead of a 15-second pool timeout for each
of them, plus one clear message when DB_URI points at a database that isn't
running. The probe is synchronous: call it with ``asyncio.to_thread`` from
async code.
"""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlsplit

from agentic_chatbot.core.settings import pg_conninfo

CONNECT_TIMEOUT_SECONDS = 3


def describe_target(uri: str) -> str:
    """``host:port/db`` for messages, never the password."""
    try:
        parts = urlsplit(pg_conninfo(uri))
        return f"{parts.hostname or 'localhost'}:{parts.port or 5432}/{parts.path.lstrip('/') or 'postgres'}"
    except ValueError:
        return "the configured database"


@lru_cache(maxsize=8)
def check_postgres(uri: str) -> str | None:
    """None when Postgres answers, otherwise a one-line reason. Cached for the process lifetime."""
    try:
        import psycopg

        with psycopg.connect(pg_conninfo(uri), connect_timeout=CONNECT_TIMEOUT_SECONDS) as conn:
            conn.execute("SELECT 1")
        return None
    except Exception as exc:  # any failure means "not usable right now"
        text = str(exc).strip()
        return text.splitlines()[0] if text else type(exc).__name__


def unreachable_hint(uri: str, reason: str) -> str:
    return (
        f"Postgres isn't reachable at {describe_target(uri)} ({reason}). "
        "Start it (docker compose up -d db), fix DB_URI in .env, or remove DB_URI to use in-memory storage."
    )


def reset_postgres_check() -> None:
    check_postgres.cache_clear()


# ── connection pools ─────────────────────────────────────────────────────────
# Three pools talk to Postgres (chat store, LangGraph memory, vector store). They share one set of
# limits so the total stays small and predictable: at most 3 × DB_POOL_SIZE connections.

POOLS = 3


def psycopg_pool_options() -> dict:
    """Keyword arguments for psycopg_pool's (Async)ConnectionPool.

    * ``min_size``: connections kept open while idle (psycopg's default is 4 per pool).
    * ``max_idle``: extra idle connections close after this long.
    * ``check``: test a connection before handing it out. A serverless database (Neon) suspends
      when idle and drops open connections; without the check the first query after a pause
      fails with "server closed the connection unexpectedly"."""
    from psycopg_pool import AsyncConnectionPool

    from agentic_chatbot.core.settings import get_settings

    s = get_settings()
    size = max(1, int(s.db_pool_size))
    return {
        "min_size": max(0, min(int(s.db_pool_min), size)),
        "max_size": size,
        "max_idle": max(30.0, float(s.db_pool_max_idle_seconds)),
        "check": AsyncConnectionPool.check_connection,
    }


def sqlalchemy_pool_options() -> dict:
    """``engine_args`` for SQLAlchemy (the PGVector store) with the same limits.

    QueuePool keeps up to ``pool_size`` connections and opens up to ``max_overflow`` more under
    load (SQLAlchemy's defaults are 5 + 10). ``pool_pre_ping`` does what ``check`` does above;
    ``pool_recycle`` replaces connections older than the idle limit."""
    from agentic_chatbot.core.settings import get_settings

    s = get_settings()
    size = max(1, int(s.db_pool_size))
    keep = max(1, min(int(s.db_pool_min) or 1, size))
    return {
        "pool_size": keep,
        "max_overflow": size - keep,
        "pool_pre_ping": True,
        "pool_recycle": int(max(30.0, float(s.db_pool_max_idle_seconds))),
        "pool_timeout": 15,
        "connect_args": {"connect_timeout": 5},
    }


def max_connections() -> int:
    from agentic_chatbot.core.settings import get_settings

    return POOLS * max(1, int(get_settings().db_pool_size))
