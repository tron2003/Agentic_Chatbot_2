"""Index vectors by collection and document, for searches limited to a user's or a project's documents.

Every document search filters on ``cmetadata->>'doc_id'`` (the current user's documents, or the project's).
langchain-postgres only adds a GIN index on the whole metadata, which an ``IN (...)`` on one key can't use.
With this index the planner can pick the user's few hundred chunks and sort them exactly, which beats an
approximate HNSW scan of everyone's vectors when the user has little in the library.

langchain-postgres creates ``langchain_pg_embedding`` itself on first use, so on a brand-new database the table
may not exist yet: then there is nothing to index and services/vector_index.py adds this index with the HNSW one.

Revision ID: 0002
Revises: 0001
Created: 2026-12-18
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF to_regclass('public.langchain_pg_embedding') IS NOT NULL THEN
                CREATE INDEX IF NOT EXISTS ix_langchain_pg_embedding_doc
                    ON langchain_pg_embedding (collection_id, (cmetadata->>'doc_id'));
            END IF;
        END $$""")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_langchain_pg_embedding_doc")
