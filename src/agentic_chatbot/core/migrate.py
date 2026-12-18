"""
Database migrations: Alembic, configured in code (no alembic.ini), scripts in ``agentic_chatbot/migrations``.

    python -m agentic_chatbot.core.migrate upgrade       # bring DB_URI to the newest revision
    python -m agentic_chatbot.core.migrate current       # which revision DB_URI is at
    python -m agentic_chatbot.core.migrate history
    python -m agentic_chatbot.core.migrate upgrade --uri postgresql://...   # another database

In production ``run.py`` upgrades before starting the server (``DB_MIGRATE_ON_START``, on by default):
Render's free plan has no pre-deploy command, and with one instance a start-up migration is the same thing.
The migration environment takes an advisory lock, so overlapping starts migrate one at a time.

Once a database has been migrated (it has an ``alembic_version`` table), the chat store stops running its
create-if-missing statements at start-up (services/store.py): the migrations own the schema. A database
nobody migrated (development, tests) keeps the old behaviour.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

SCRIPTS = Path(__file__).resolve().parents[1] / "migrations"


def _config(uri: str):
    from alembic.config import Config

    from agentic_chatbot.core.settings import sqlalchemy_uri

    cfg = Config()
    cfg.set_main_option("script_location", str(SCRIPTS))
    # ConfigParser treats % as interpolation: a password with % in it must be doubled.
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_uri(uri).replace("%", "%%"))
    return cfg


def _uri(uri: str | None) -> str:
    if uri:
        return uri
    from agentic_chatbot.core.settings import get_settings

    settings = get_settings()
    found = settings.db_uri
    if not found:
        raise SystemExit("DB_URI isn't set: nothing to migrate.")
    return found


def head() -> str:
    from alembic.script import ScriptDirectory

    return ScriptDirectory(str(SCRIPTS)).get_current_head() or ""


def current(uri: str | None = None) -> str | None:
    """The revision the database is at, or None if it was never migrated."""
    import psycopg

    from agentic_chatbot.core.settings import pg_conninfo

    with psycopg.connect(pg_conninfo(_uri(uri)), connect_timeout=15) as conn:
        if conn.execute("SELECT to_regclass('public.alembic_version')").fetchone()[0] is None:
            return None
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        return row[0] if row else None


def upgrade(uri: str | None = None, revision: str = "head") -> str:
    from alembic import command

    target = _uri(uri)
    before = current(target)
    command.upgrade(_config(target), revision)
    after = current(target)
    if before != after:
        logger.info("Database migrated: %s -> %s", before or "(none)", after)
    return after or ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Database migrations (Alembic)")
    parser.add_argument("action", choices=["upgrade", "current", "history", "head"])
    parser.add_argument("--uri", default="", help="database to use (default: DB_URI)")
    parser.add_argument("--to", default="head", help="with upgrade: the revision to stop at")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.action == "head":
        print(head())
    elif args.action == "current":
        print(current(args.uri or None) or "(never migrated)")
    elif args.action == "history":
        from alembic import command

        command.history(_config(_uri(args.uri or None)))
    else:
        print(f"At {upgrade(args.uri or None, args.to)} (newest: {head()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
