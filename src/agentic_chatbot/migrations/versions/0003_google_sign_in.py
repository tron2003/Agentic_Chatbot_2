"""Google sign-in: each user can be linked to one Google account (its stable "sub" id), and each Google
account to one user.

Revision ID: 0003
Revises: 0002
Created: 2026-12-18
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE chatbot_users ADD COLUMN IF NOT EXISTS google_sub TEXT")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_chatbot_users_google ON chatbot_users (google_sub) "
               "WHERE google_sub IS NOT NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_chatbot_users_google")
    op.execute("ALTER TABLE chatbot_users DROP COLUMN IF EXISTS google_sub")
