"""
Server-wide settings that must survive a restart and be the same on every copy of the app.

The model picker's choice and the Connections panel (MCP servers added in the UI,
per-tool Always allow / Ask first / Off) used to live only in JSON files under
``config/``. Render's free plan wipes that disk on every deploy and restart, and
two copies of the app would each have their own files. With a database
(``DB_URI``) they now live in one Postgres table:

    chatbot_settings(key TEXT PRIMARY KEY, value JSONB, updated_at TIMESTAMPTZ)

Without a database the JSON files are used exactly as before (the laptop and the
offline app), so callers ask ``uses_database()`` and keep their file code.

Reads happen on hot paths (every chat turn asks which model and which tools), so
values are cached in memory and served stale-while-revalidate: after
``CACHE_SECONDS`` the cached value is still returned at once and one background
thread fetches a fresh one. A change on another copy of the app shows up within
seconds; a change on this copy shows up immediately (writes update the cache).

Values that hold secrets (MCP server headers and env) are encrypted with the same
Fernet key as users' API keys (``USER_KEYS_SECRET``) before they are stored.

Sync on purpose: every caller is sync (llm_loader, tool_policy, the agent node).
One short connection per database call; reads are rare thanks to the cache.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from agentic_chatbot.core.db import check_postgres
from agentic_chatbot.core.settings import get_settings, pg_conninfo
from agentic_chatbot.exception.exception import DatabaseException

logger = logging.getLogger(__name__)

CACHE_SECONDS = 10.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS chatbot_settings (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
)"""

_MISSING = object()
_lock = threading.Lock()
_cache: dict[str, tuple[Any, float]] = {}   # key -> (value or None, fetched at, monotonic)
_refreshing: set[str] = set()
_schema_ready: set[str] = set()


def database_uri() -> str | None:
    """The database to keep settings in, or None to use the JSON files.

    In production a configured database is always used (an outage is an error, not a silent
    switch to files that the next deploy wipes). In development an unreachable database falls
    back to the files, like the chat store does."""
    s = get_settings()
    if not s.db_uri:
        return None
    if s.is_production or check_postgres(s.db_uri) is None:
        return s.db_uri
    return None


def uses_database() -> bool:
    return database_uri() is not None


# ── database ─────────────────────────────────────────────────────────────────

def _connect(uri: str) -> Any:
    import psycopg

    conn = psycopg.connect(pg_conninfo(uri), autocommit=True, connect_timeout=5, prepare_threshold=0)
    if uri not in _schema_ready:
        conn.execute(SCHEMA)
        _schema_ready.add(uri)
    return conn


def _db_get(uri: str, key: str) -> Any:
    try:
        with _connect(uri) as conn:
            row = conn.execute("SELECT value FROM chatbot_settings WHERE key = %s", (key,)).fetchone()
    except Exception as exc:
        raise DatabaseException(f"Couldn't read setting {key}: {exc}") from exc
    return row[0] if row else None


def _db_put(uri: str, key: str, value: Any) -> None:
    from psycopg.types.json import Jsonb

    try:
        with _connect(uri) as conn:
            conn.execute(
                "INSERT INTO chatbot_settings (key, value, updated_at) VALUES (%s, %s, NOW()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
                (key, Jsonb(value)))
    except Exception as exc:
        raise DatabaseException(f"Couldn't save setting {key}: {exc}") from exc


def _db_delete(uri: str, key: str) -> bool:
    try:
        with _connect(uri) as conn:
            cur = conn.execute("DELETE FROM chatbot_settings WHERE key = %s", (key,))
            return cur.rowcount > 0
    except Exception as exc:
        raise DatabaseException(f"Couldn't delete setting {key}: {exc}") from exc


# Swappable for tests (an in-memory dict stands in for the table).
Backend = tuple[Callable[[str, str], Any], Callable[[str, str, Any], None], Callable[[str, str], bool]]
_backend: Backend = (_db_get, _db_put, _db_delete)


def set_backend(backend: Backend | None) -> None:
    global _backend
    _backend = backend or (_db_get, _db_put, _db_delete)
    reset_cache()


# ── cached access ────────────────────────────────────────────────────────────

def _refresh(uri: str, key: str) -> None:
    try:
        value = _backend[0](uri, key)
        with _lock:
            _cache[key] = (value, time.monotonic())
    except Exception as exc:  # noqa: BLE001 - keep serving the cached value
        logger.warning("Settings refresh failed for %s: %s", key, exc)
    finally:
        with _lock:
            _refreshing.discard(key)


def get(key: str, *, legacy: Callable[[], Any] | None = None) -> Any:
    """The stored value (None when there is none). Needs ``uses_database()``.

    ``legacy`` reads the old JSON file: when the table has no row yet but the file has a value,
    that value is copied into the table once, so upgrading keeps the user's choices."""
    uri = database_uri()
    if uri is None:
        raise RuntimeError("app_settings.get() needs a database; check uses_database() first")
    now = time.monotonic()
    with _lock:
        cached = _cache.get(key, _MISSING)
        stale = cached is not _MISSING and now - cached[1] >= CACHE_SECONDS
        start_refresh = stale and key not in _refreshing
        if start_refresh:
            _refreshing.add(key)
    if cached is not _MISSING:
        if start_refresh:
            threading.Thread(target=_refresh, args=(uri, key), daemon=True, name=f"settings-{key}").start()
        return cached[0]
    value = _backend[0](uri, key)  # first read in this process: wait for it
    if value is None and legacy is not None:
        old = legacy()
        if old is not None:
            _backend[1](uri, key, old)
            logger.info("Copied the saved %s from its JSON file into the database", key)
            value = old
    with _lock:
        _cache[key] = (value, time.monotonic())
    return value


def put(key: str, value: Any) -> None:
    uri = database_uri()
    if uri is None:
        raise RuntimeError("app_settings.put() needs a database; check uses_database() first")
    _backend[1](uri, key, value)
    with _lock:
        _cache[key] = (value, time.monotonic())


def delete(key: str) -> bool:
    uri = database_uri()
    if uri is None:
        raise RuntimeError("app_settings.delete() needs a database; check uses_database() first")
    existed = _backend[2](uri, key)
    with _lock:
        _cache[key] = (None, time.monotonic())
    return existed


def reset_cache() -> None:
    with _lock:
        _cache.clear()
        _refreshing.clear()


def warm(keys: tuple[str, ...] = ("model_selection", "connections")) -> None:
    """Fill the cache at startup (blocking: run in a thread) so the first chat turn doesn't wait."""
    if not uses_database():
        return
    from agentic_chatbot.services import connections, model_selection

    for key, reader in (("model_selection", model_selection.load_selection),
                        ("connections", connections.load)):
        if key in keys:
            try:
                reader()
            except Exception as exc:  # noqa: BLE001 - never stop startup over this
                logger.warning("Couldn't load %s from the database: %s", key, exc)


# ── secrets inside values ────────────────────────────────────────────────────

def seal(value: Any) -> Any:
    """Encrypt a JSON value with USER_KEYS_SECRET when one is available, else store it as is."""
    from agentic_chatbot.services import user_keys

    if not user_keys.available()[0]:
        return value
    return {"sealed": user_keys.encrypt(json.dumps(value, ensure_ascii=False))}


def reseal(key: str) -> str:
    """Re-encrypt a sealed setting with the current USER_KEYS_SECRET (key rotation).
    Returns "rotated", "current", "plain", "missing" or "unreadable"."""
    from agentic_chatbot.services import user_keys

    value = get(key)
    if value is None:
        return "missing"
    if not (isinstance(value, dict) and set(value) == {"sealed"}):
        return "plain"
    text, stale = user_keys.decrypt_with_status(str(value["sealed"]))
    if text is None:
        return "unreadable"
    if not stale:
        return "current"
    put(key, seal(json.loads(text)))
    return "rotated"


def unseal(value: Any) -> Any:
    """The inverse of ``seal``; None when it can't be decrypted (the secret changed)."""
    from agentic_chatbot.services import user_keys

    if isinstance(value, dict) and set(value) == {"sealed"}:
        text = user_keys.decrypt(str(value["sealed"]))
        if text is None:
            logger.warning("Stored settings can't be decrypted (USER_KEYS_SECRET changed?); ignoring them")
            return None
        return json.loads(text)
    return value
