"""
Database migrations (Alembic) for the app's own tables: ``chatbot_*`` and the vector table's extra index.

Run them with ``python -m agentic_chatbot.core.migrate upgrade``; in production ``run.py`` runs them before
the server starts (Render's free plan has no pre-deploy command). See core/migrate.py.

Not managed here: LangGraph's checkpoint and memory tables (``checkpointer.setup()`` / ``store.setup()``
version those themselves) and langchain-postgres's ``langchain_pg_*`` tables (created by PGVector). The HNSW
index on vectors is per collection and per embedding size, so it is made at run time
(services/vector_index.py), not in a migration.

Migrations are frozen: they hold their own SQL and never import the app, so an old migration still means
what it meant when it was written.
"""
