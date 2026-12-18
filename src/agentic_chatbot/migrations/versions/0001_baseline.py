"""Baseline: the chatbot_* tables as they were on 18 Dec 2026, before Alembic.

Every statement is idempotent (IF NOT EXISTS), so this adopts a database the app already created (the live
Neon one) as well as building a new one. Frozen copy of services/store.py's _SCHEMA and the embedding cache's
table at the time; later changes go in new migrations, never here.

Revision ID: 0001
Revises:
Created: 2026-12-18
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS chatbot_conversations (
        id          TEXT PRIMARY KEY,
        title       TEXT NOT NULL DEFAULT 'New chat',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_messages (
        id               TEXT PRIMARY KEY,
        conversation_id  TEXT NOT NULL REFERENCES chatbot_conversations(id) ON DELETE CASCADE,
        role             TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
        content          TEXT NOT NULL,
        metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
    )""",
    'CREATE INDEX IF NOT EXISTS idx_chatbot_messages_conv ON chatbot_messages (conversation_id, created_at)',
    'CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_updated ON chatbot_conversations (updated_at DESC)',
    """
    CREATE TABLE IF NOT EXISTS chatbot_documents (
        id          TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        file_type   TEXT NOT NULL,
        size_bytes  BIGINT NOT NULL DEFAULT 0,
        chunks      INTEGER NOT NULL DEFAULT 0,
        chunk_ids   JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_projects (
        id            TEXT PRIMARY KEY,
        name          TEXT NOT NULL,
        instructions  TEXT NOT NULL DEFAULT '',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    'ALTER TABLE chatbot_conversations ADD COLUMN IF NOT EXISTS project_id TEXT',
    'ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS project_id TEXT',
    'CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_project ON chatbot_conversations (project_id)',
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS keywords JSONB NOT NULL DEFAULT '[]'::jsonb",
    'ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS keywords_version INTEGER NOT NULL DEFAULT 0',
    "ALTER TABLE chatbot_conversations ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE chatbot_projects ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    'CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_owner ON chatbot_conversations (owner_id, updated_at DESC)',
    'CREATE INDEX IF NOT EXISTS idx_chatbot_documents_owner ON chatbot_documents (owner_id)',
    'CREATE INDEX IF NOT EXISTS idx_chatbot_projects_owner ON chatbot_projects (owner_id)',
    """
    CREATE TABLE IF NOT EXISTS chatbot_users (
        id                 TEXT PRIMARY KEY,
        email              TEXT NOT NULL UNIQUE,
        name               TEXT NOT NULL DEFAULT '',
        password_hash      TEXT NOT NULL,
        is_admin           BOOLEAN NOT NULL DEFAULT FALSE,
        email_verified_at  TIMESTAMPTZ,
        created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_sessions (
        token_hash    TEXT PRIMARY KEY,
        user_id       TEXT NOT NULL REFERENCES chatbot_users(id) ON DELETE CASCADE,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        expires_at    TIMESTAMPTZ NOT NULL
    )""",
    'CREATE INDEX IF NOT EXISTS idx_chatbot_sessions_user ON chatbot_sessions (user_id)',
    """
    CREATE TABLE IF NOT EXISTS chatbot_auth_tokens (
        token_hash  TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES chatbot_users(id) ON DELETE CASCADE,
        purpose     TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        expires_at  TIMESTAMPTZ NOT NULL
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_usage (
        user_id       TEXT NOT NULL,
        day           DATE NOT NULL,
        messages      INTEGER NOT NULL DEFAULT 0,
        tokens        BIGINT NOT NULL DEFAULT 0,
        upload_bytes  BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_user_keys (
        user_id     TEXT NOT NULL,
        provider    TEXT NOT NULL,
        ciphertext  TEXT NOT NULL,
        last4       TEXT NOT NULL DEFAULT '',
        model       TEXT NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (user_id, provider)
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_jobs (
        id          TEXT PRIMARY KEY,
        owner_id    TEXT NOT NULL,
        data        JSONB NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    'CREATE INDEX IF NOT EXISTS idx_chatbot_jobs_updated ON chatbot_jobs (updated_at)',
    """
    CREATE TABLE IF NOT EXISTS chatbot_settings (
        key         TEXT PRIMARY KEY,
        value       JSONB NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """
    CREATE TABLE IF NOT EXISTS chatbot_embedding_cache (
        key         TEXT PRIMARY KEY,
        vector      BYTEA NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
]

TABLES = ['chatbot_auth_tokens', 'chatbot_conversations', 'chatbot_documents', 'chatbot_embedding_cache', 'chatbot_jobs', 'chatbot_messages', 'chatbot_projects', 'chatbot_sessions', 'chatbot_settings', 'chatbot_usage', 'chatbot_user_keys', 'chatbot_users']


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    raise NotImplementedError("The baseline isn't undone: dropping it would delete every chat, user and document.")
