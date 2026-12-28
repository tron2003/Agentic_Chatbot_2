"""
Persistence for what the UI shows: conversations, their messages, and the
knowledge-base document registry.

LangGraph's checkpointer stores what the *model* remembers (including
summaries and trimmed history). This store keeps the full, user-facing
transcript plus metadata (route, sources, reasoning steps) for the sidebar.

``PostgresStore`` is used when DB_URI is set; ``MemoryStore`` otherwise.
Table names are prefixed ``chatbot_`` so they never collide with the old
``chat_history`` table or tables created by an earlier init.sql.

Every conversation, document and project has an owner. Reads, updates and
deletes only see the current user's rows (``core/tenancy.py``), so one user
can't open, list or change another's. Accounts, sessions and one-time email
tokens (verification, password reset) live here too (services/auth.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from copy import deepcopy
from datetime import UTC, date, datetime
from typing import Any

from agentic_chatbot.core.db import check_postgres, unreachable_hint
from agentic_chatbot.core.settings import get_settings, pg_conninfo
from agentic_chatbot.core.tenancy import LOCAL_USER, current_user_id, owner_filter
from agentic_chatbot.exception.exception import DatabaseException, NotFoundException

logger = logging.getLogger(__name__)


NO_PROJECT = "none"  # list filter: only conversations or documents outside every project


class ConversationTaken(NotFoundException):
    """A new conversation was asked for with an id another user already has. Reported as not found."""

    def __init__(self) -> None:
        super().__init__("Conversation id belongs to another user", public_message="Conversation not found.")


def utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


class ChatStore(ABC):
    backend = "abstract"

    async def init(self) -> None: ...
    async def close(self) -> None: ...
    async def ping(self) -> bool:
        return True

    # conversations
    @abstractmethod
    async def create_conversation(self, conversation_id: str, title: str, project_id: str | None = None) -> dict: ...
    @abstractmethod
    async def get_conversation(self, conversation_id: str) -> dict | None: ...
    @abstractmethod
    async def list_conversations(self, query: str | None = None, limit: int = 100, project: str | None = None) -> list[dict]:
        """``project``: None = every conversation, NO_PROJECT = only those outside projects, else one project's."""
    @abstractmethod
    async def rename_conversation(self, conversation_id: str, title: str) -> bool: ...
    @abstractmethod
    async def delete_conversation(self, conversation_id: str) -> bool: ...
    @abstractmethod
    async def delete_all_conversations(self) -> int: ...
    @abstractmethod
    async def get_messages(self, conversation_id: str) -> list[dict]: ...
    @abstractmethod
    async def add_message(self, conversation_id: str, message_id: str, role: str, content: str, metadata: dict | None = None) -> dict: ...
    @abstractmethod
    async def replace_last_assistant(self, conversation_id: str, expected_id: str, message_id: str,
                                     content: str, metadata: dict) -> dict | None: ...
    @abstractmethod
    async def stats(self) -> dict: ...

    # knowledge base registry
    @abstractmethod
    async def add_document(self, doc: dict) -> None: ...
    @abstractmethod
    async def list_documents(self) -> list[dict]: ...
    @abstractmethod
    async def get_document(self, doc_id: str) -> dict | None: ...
    @abstractmethod
    async def delete_document(self, doc_id: str) -> bool: ...
    @abstractmethod
    async def delete_all_documents(self) -> int: ...
    @abstractmethod
    async def set_document_keywords(self, doc_id: str, keywords: list[str], version: int = 0) -> None: ...

    # ownership
    @abstractmethod
    async def conversation_owner(self, conversation_id: str) -> str | None:
        """Owner of a conversation id, whoever asks (to refuse ids that belong to someone else)."""
    @abstractmethod
    async def claim_local_data(self, user_id: str) -> int:
        """Give conversations, documents and projects made before accounts (owner ``local``) to ``user_id``."""

    # accounts
    @abstractmethod
    async def create_user(self, user: dict) -> dict | None:
        """None when the email is taken."""
    @abstractmethod
    async def get_user(self, user_id: str) -> dict | None: ...
    @abstractmethod
    async def get_user_by_email(self, email: str) -> dict | None: ...
    @abstractmethod
    async def get_user_by_google_sub(self, sub: str) -> dict | None: ...
    @abstractmethod
    async def count_users(self) -> int: ...
    @abstractmethod
    async def first_admin(self) -> dict | None: ...
    @abstractmethod
    async def update_user(self, user_id: str, **fields: Any) -> dict | None: ...
    @abstractmethod
    async def create_session(self, token_hash: str, user_id: str, expires_at: datetime) -> None: ...
    @abstractmethod
    async def get_session(self, token_hash: str) -> dict | None:
        """{user_id, expires_at, last_seen_at}, or None. Expired sessions are returned too; the caller checks."""
    @abstractmethod
    async def touch_session(self, token_hash: str, expires_at: datetime) -> None: ...
    @abstractmethod
    async def delete_session(self, token_hash: str) -> None: ...
    @abstractmethod
    async def delete_user_sessions(self, user_id: str) -> int: ...
    @abstractmethod
    async def create_token(self, token_hash: str, user_id: str, purpose: str, expires_at: datetime) -> None: ...
    @abstractmethod
    async def consume_token(self, token_hash: str, purpose: str) -> str | None:
        """The user id for an unexpired, unused token of this purpose; the token can't be used again."""
    @abstractmethod
    async def delete_tokens(self, user_id: str, purpose: str) -> None: ...

    # projects
    @abstractmethod
    async def create_project(self, project_id: str, name: str, instructions: str = "") -> dict: ...
    @abstractmethod
    async def get_project(self, project_id: str) -> dict | None: ...
    @abstractmethod
    async def list_projects(self) -> list[dict]: ...
    @abstractmethod
    async def update_project(self, project_id: str, name: str | None = None, instructions: str | None = None) -> dict | None: ...
    @abstractmethod
    async def delete_project(self, project_id: str) -> bool: ...

    # usage (services/quotas.py): one row per user per UTC day
    @abstractmethod
    async def get_usage(self, user_id: str, day: date) -> dict: ...
    @abstractmethod
    async def add_usage(self, user_id: str, day: date, *, messages: int = 0, tokens: int = 0,
                        upload_bytes: int = 0) -> dict: ...
    @abstractmethod
    async def delete_usage(self, user_id: str) -> int: ...

    # account deletion: the user row, with its sessions, one-time tokens and saved API keys.
    # Removes the keys even when there is no user row (the local user), and then returns False.
    @abstractmethod
    async def delete_user(self, user_id: str) -> bool: ...

    # users' own model API keys (services/user_keys.py); only ciphertext is stored
    @abstractmethod
    async def set_user_key(self, user_id: str, provider: str, ciphertext: str, last4: str, model: str) -> None: ...
    @abstractmethod
    async def list_user_keys(self, user_id: str) -> list[dict]:
        """[{provider, ciphertext, last4, model, created_at}], oldest first."""
    @abstractmethod
    async def delete_user_key(self, user_id: str, provider: str) -> bool: ...
    @abstractmethod
    async def all_user_keys(self) -> list[dict]:
        """Every saved key, all users ([{user_id, provider, ciphertext, last4, model}]): for scripts/rotate_keys.py."""

    # upload indexing jobs (services/ingest_jobs.py), so every copy of the app can report progress.
    # ``job`` is the job's fields as JSON; owner_id and updated_at (epoch seconds) are also columns.
    # No owner filtering here: ingest_jobs checks the owner itself.
    @abstractmethod
    async def save_job(self, job: dict) -> None: ...
    @abstractmethod
    async def get_job(self, job_id: str) -> dict | None: ...
    @abstractmethod
    async def delete_jobs_before(self, updated_before: float) -> int: ...


def _usage_row(messages: int = 0, tokens: int = 0, upload_bytes: int = 0) -> dict:
    return {"messages": int(messages), "tokens": int(tokens), "upload_bytes": int(upload_bytes)}


# ─── In-memory ──────────────────────────────────────────────────────────────


def _mine(row: dict) -> bool:
    """True when the current user may see this row."""
    owner = owner_filter()
    return owner is None or (row.get("owner_id") or LOCAL_USER) == owner


class MemoryStore(ChatStore):
    backend = "memory"

    def __init__(self) -> None:
        self._convs: dict[str, dict] = {}
        self._msgs: dict[str, list[dict]] = {}
        self._docs: dict[str, dict] = {}
        self._projects: dict[str, dict] = {}
        self._users: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}
        self._tokens: dict[str, dict] = {}
        self._usage: dict[tuple[str, date], dict] = {}
        self._user_keys: dict[tuple[str, str], dict] = {}
        self._jobs: dict[str, dict] = {}
        self._lock = asyncio.Lock()

    def _conv_row(self, conversation_id: str) -> dict | None:
        conv = self._convs.get(conversation_id)
        return conv if conv and _mine(conv) else None

    async def create_conversation(self, conversation_id: str, title: str, project_id: str | None = None) -> dict:
        async with self._lock:
            existing = self._convs.get(conversation_id)
            if existing and not _mine(existing):
                raise ConversationTaken()
            if existing is None:
                now = utcnow()
                self._convs[conversation_id] = {"id": conversation_id, "title": title, "created_at": now, "updated_at": now,
                                                "project_id": project_id, "owner_id": current_user_id()}
                self._msgs[conversation_id] = []
            return self._public(self._convs[conversation_id])

    def _public(self, conv: dict) -> dict:
        msgs = self._msgs.get(conv["id"], [])
        last = next((m for m in reversed(msgs) if m["role"] == "assistant"), None)
        return {
            "id": conv["id"],
            "title": conv["title"],
            "created_at": _iso(conv["created_at"]),
            "updated_at": _iso(conv["updated_at"]),
            "message_count": len(msgs),
            "last_route": (last or {}).get("metadata", {}).get("route"),
            "project_id": conv.get("project_id"),
        }

    async def get_conversation(self, conversation_id: str) -> dict | None:
        conv = self._conv_row(conversation_id)
        return self._public(conv) if conv else None

    async def conversation_owner(self, conversation_id: str) -> str | None:
        conv = self._convs.get(conversation_id)
        return (conv.get("owner_id") or LOCAL_USER) if conv else None

    async def list_conversations(self, query: str | None = None, limit: int = 100, project: str | None = None) -> list[dict]:
        convs = sorted((c for c in self._convs.values() if _mine(c)), key=lambda c: c["updated_at"], reverse=True)
        if project is not None:
            want = None if project == NO_PROJECT else project
            convs = [c for c in convs if c.get("project_id") == want]
        if query:
            q = query.lower()
            convs = [
                c for c in convs
                if q in c["title"].lower() or any(q in m["content"].lower() for m in self._msgs.get(c["id"], []))
            ]
        return [self._public(c) for c in convs[:limit]]

    async def rename_conversation(self, conversation_id: str, title: str) -> bool:
        conv = self._conv_row(conversation_id)
        if not conv:
            return False
        conv["title"] = title
        conv["updated_at"] = utcnow()
        return True

    async def delete_conversation(self, conversation_id: str) -> bool:
        if not self._conv_row(conversation_id):
            return False
        self._convs.pop(conversation_id, None)
        self._msgs.pop(conversation_id, None)
        return True

    async def delete_all_conversations(self) -> int:
        ids = [cid for cid, c in self._convs.items() if _mine(c)]
        for cid in ids:
            self._convs.pop(cid, None)
            self._msgs.pop(cid, None)
        return len(ids)

    async def get_messages(self, conversation_id: str) -> list[dict]:
        if not self._conv_row(conversation_id):
            return []
        return deepcopy(self._msgs.get(conversation_id, []))

    async def add_message(self, conversation_id: str, message_id: str, role: str, content: str, metadata: dict | None = None) -> dict:
        """Insert, or update content and metadata when the ID exists (like the Postgres upsert)."""
        async with self._lock:
            msgs = self._msgs.setdefault(conversation_id, [])
            existing = next((m for m in msgs if m["id"] == message_id), None)
            if existing:
                existing.update(content=content, metadata=metadata or {})
                if conversation_id in self._convs:
                    self._convs[conversation_id]["updated_at"] = utcnow()
                return deepcopy(existing)
            msg = {
                "id": message_id,
                "conversation_id": conversation_id,
                "role": role,
                "content": content,
                "metadata": metadata or {},
                "created_at": _iso(utcnow()),
            }
            msgs.append(msg)
            if conversation_id in self._convs:
                self._convs[conversation_id]["updated_at"] = utcnow()
            return deepcopy(msg)

    async def replace_last_assistant(self, conversation_id: str, expected_id: str, message_id: str,
                                     content: str, metadata: dict) -> dict | None:
        async with self._lock:
            msgs = self._msgs.get(conversation_id, [])
            if not self._conv_row(conversation_id) or not msgs:
                return None
            if msgs[-1]["role"] != "assistant" or msgs[-1]["id"] != expected_id:
                return None
            now = utcnow()
            msgs[-1].update(id=message_id, content=content, metadata=metadata, created_at=_iso(now))
            self._convs[conversation_id]["updated_at"] = now
            return deepcopy(msgs[-1])

    async def stats(self) -> dict:
        convs = [c["id"] for c in self._convs.values() if _mine(c)]
        total = sum(len(self._msgs.get(c, [])) for c in convs)
        return {"conversations": len(convs), "messages": total,
                "documents": sum(1 for d in self._docs.values() if _mine(d))}

    async def add_document(self, doc: dict) -> None:
        self._docs[doc["id"]] = {"project_id": None, "keywords": [], "keywords_version": 0,
                                 "owner_id": current_user_id(), **doc,
                                 "created_at": _iso(doc.get("created_at") or utcnow())}

    async def set_document_keywords(self, doc_id: str, keywords: list[str], version: int = 0) -> None:
        if doc_id in self._docs:
            self._docs[doc_id]["keywords"] = list(keywords)
            self._docs[doc_id]["keywords_version"] = version

    async def list_documents(self) -> list[dict]:
        return sorted(deepcopy([d for d in self._docs.values() if _mine(d)]), key=lambda d: d["created_at"], reverse=True)

    async def get_document(self, doc_id: str) -> dict | None:
        doc = self._docs.get(doc_id)
        return deepcopy(doc) if doc and _mine(doc) else None

    async def delete_document(self, doc_id: str) -> bool:
        doc = self._docs.get(doc_id)
        if not doc or not _mine(doc):
            return False
        return self._docs.pop(doc_id, None) is not None

    async def delete_all_documents(self) -> int:
        ids = [k for k, d in self._docs.items() if _mine(d)]
        for k in ids:
            self._docs.pop(k, None)
        return len(ids)

    async def claim_local_data(self, user_id: str) -> int:
        n = 0
        for rows in (self._convs, self._docs, self._projects):
            for row in rows.values():
                if (row.get("owner_id") or LOCAL_USER) == LOCAL_USER:
                    row["owner_id"] = user_id
                    n += 1
        return n

    # accounts
    async def create_user(self, user: dict) -> dict | None:
        async with self._lock:
            email = user["email"].lower()
            if any(u["email"] == email for u in self._users.values()):
                return None
            row = {"name": "", "is_admin": False, "email_verified_at": None, **user, "email": email,
                   "created_at": utcnow()}
            self._users[row["id"]] = row
            return deepcopy(row)

    async def get_user(self, user_id: str) -> dict | None:
        u = self._users.get(user_id)
        return deepcopy(u) if u else None

    async def get_user_by_email(self, email: str) -> dict | None:
        email = email.lower()
        return deepcopy(next((u for u in self._users.values() if u["email"] == email), None))

    async def get_user_by_google_sub(self, sub: str) -> dict | None:
        return deepcopy(next((u for u in self._users.values() if sub and u.get("google_sub") == sub), None))

    async def count_users(self) -> int:
        return len(self._users)

    async def first_admin(self) -> dict | None:
        admins = sorted((u for u in self._users.values() if u.get("is_admin")), key=lambda u: u["created_at"])
        return deepcopy(admins[0]) if admins else None

    async def update_user(self, user_id: str, **fields: Any) -> dict | None:
        u = self._users.get(user_id)
        if not u:
            return None
        u.update(fields)
        return deepcopy(u)

    async def create_session(self, token_hash: str, user_id: str, expires_at: datetime) -> None:
        self._sessions[token_hash] = {"user_id": user_id, "expires_at": expires_at, "last_seen_at": utcnow()}

    async def get_session(self, token_hash: str) -> dict | None:
        s = self._sessions.get(token_hash)
        return dict(s) if s else None

    async def touch_session(self, token_hash: str, expires_at: datetime) -> None:
        if token_hash in self._sessions:
            self._sessions[token_hash].update(expires_at=expires_at, last_seen_at=utcnow())

    async def delete_session(self, token_hash: str) -> None:
        self._sessions.pop(token_hash, None)

    async def delete_user_sessions(self, user_id: str) -> int:
        ids = [k for k, s in self._sessions.items() if s["user_id"] == user_id]
        for k in ids:
            del self._sessions[k]
        return len(ids)

    async def create_token(self, token_hash: str, user_id: str, purpose: str, expires_at: datetime) -> None:
        self._tokens[token_hash] = {"user_id": user_id, "purpose": purpose, "expires_at": expires_at}

    async def consume_token(self, token_hash: str, purpose: str) -> str | None:
        t = self._tokens.pop(token_hash, None)
        if not t or t["purpose"] != purpose or t["expires_at"] <= utcnow():
            return None
        return t["user_id"]

    async def delete_tokens(self, user_id: str, purpose: str) -> None:
        for k in [k for k, t in self._tokens.items() if t["user_id"] == user_id and t["purpose"] == purpose]:
            del self._tokens[k]

    def _project(self, p: dict) -> dict:
        return {
            **{k: v for k, v in p.items() if k not in ("created_at", "updated_at", "owner_id")},
            "created_at": _iso(p["created_at"]),
            "updated_at": _iso(p["updated_at"]),
            "chat_count": sum(1 for c in self._convs.values() if c.get("project_id") == p["id"]),
            "document_count": sum(1 for d in self._docs.values() if d.get("project_id") == p["id"]),
        }

    def _project_row(self, project_id: str) -> dict | None:
        p = self._projects.get(project_id)
        return p if p and _mine(p) else None

    async def create_project(self, project_id: str, name: str, instructions: str = "") -> dict:
        now = utcnow()
        self._projects[project_id] = {"id": project_id, "name": name, "instructions": instructions,
                                      "created_at": now, "updated_at": now, "owner_id": current_user_id()}
        return self._project(self._projects[project_id])

    async def get_project(self, project_id: str) -> dict | None:
        p = self._project_row(project_id)
        return self._project(p) if p else None

    async def list_projects(self) -> list[dict]:
        mine = [p for p in self._projects.values() if _mine(p)]
        return [self._project(p) for p in sorted(mine, key=lambda p: p["updated_at"], reverse=True)]

    async def update_project(self, project_id: str, name: str | None = None, instructions: str | None = None) -> dict | None:
        p = self._project_row(project_id)
        if not p:
            return None
        if name is not None:
            p["name"] = name
        if instructions is not None:
            p["instructions"] = instructions
        p["updated_at"] = utcnow()
        return self._project(p)

    async def delete_project(self, project_id: str) -> bool:
        if not self._project_row(project_id):
            return False
        return self._projects.pop(project_id, None) is not None

    async def get_usage(self, user_id: str, day: date) -> dict:
        return dict(self._usage.get((user_id, day)) or _usage_row())

    async def add_usage(self, user_id: str, day: date, *, messages: int = 0, tokens: int = 0,
                        upload_bytes: int = 0) -> dict:
        row = self._usage.setdefault((user_id, day), _usage_row())
        row["messages"] += int(messages)
        row["tokens"] += int(tokens)
        row["upload_bytes"] += int(upload_bytes)
        return dict(row)

    async def delete_usage(self, user_id: str) -> int:
        keys = [k for k in self._usage if k[0] == user_id]
        for k in keys:
            del self._usage[k]
        return len(keys)

    async def delete_user(self, user_id: str) -> bool:
        for k in [k for k in self._user_keys if k[0] == user_id]:
            del self._user_keys[k]
        for k in [k for k, j in self._jobs.items() if j.get("owner_id") == user_id]:
            del self._jobs[k]
        if self._users.pop(user_id, None) is None:
            return False
        await self.delete_user_sessions(user_id)
        for k in [k for k, t in self._tokens.items() if t["user_id"] == user_id]:
            del self._tokens[k]
        return True

    async def set_user_key(self, user_id: str, provider: str, ciphertext: str, last4: str, model: str) -> None:
        old = self._user_keys.get((user_id, provider))
        self._user_keys[(user_id, provider)] = {
            "provider": provider, "ciphertext": ciphertext, "last4": last4, "model": model,
            "created_at": old["created_at"] if old else utcnow(),
        }

    async def list_user_keys(self, user_id: str) -> list[dict]:
        rows = [dict(v) for (uid, _), v in self._user_keys.items() if uid == user_id]
        return sorted(rows, key=lambda r: r["created_at"])

    async def delete_user_key(self, user_id: str, provider: str) -> bool:
        return self._user_keys.pop((user_id, provider), None) is not None

    async def all_user_keys(self) -> list[dict]:
        return [{"user_id": uid, **dict(v)} for (uid, _), v in self._user_keys.items()]

    async def save_job(self, job: dict) -> None:
        self._jobs[job["id"]] = deepcopy(job)

    async def get_job(self, job_id: str) -> dict | None:
        job = self._jobs.get(job_id)
        return deepcopy(job) if job else None

    async def delete_jobs_before(self, updated_before: float) -> int:
        old = [k for k, j in self._jobs.items() if float(j.get("updated_at") or 0) < updated_before]
        for k in old:
            del self._jobs[k]
        return len(old)


# ─── Postgres ───────────────────────────────────────────────────────────────

_SCHEMA = [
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
    "CREATE INDEX IF NOT EXISTS idx_chatbot_messages_conv ON chatbot_messages (conversation_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_updated ON chatbot_conversations (updated_at DESC)",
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
    # Added in 2.6 (projects): existing rows stay outside any project.
    "ALTER TABLE chatbot_conversations ADD COLUMN IF NOT EXISTS project_id TEXT",
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS project_id TEXT",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_project ON chatbot_conversations (project_id)",
    # Added after 2.6: distinctive terms per document, for routing (services/doc_keywords.py).
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS keywords JSONB NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS keywords_version INTEGER NOT NULL DEFAULT 0",
    # Accounts: every row has an owner. Rows from before accounts belong to 'local' until the first account claims them.
    "ALTER TABLE chatbot_conversations ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE chatbot_documents ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE chatbot_projects ADD COLUMN IF NOT EXISTS owner_id TEXT NOT NULL DEFAULT 'local'",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_owner ON chatbot_conversations (owner_id, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_documents_owner ON chatbot_documents (owner_id)",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_projects_owner ON chatbot_projects (owner_id)",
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
    "CREATE INDEX IF NOT EXISTS idx_chatbot_sessions_user ON chatbot_sessions (user_id)",
    # Google sign-in (migration 0003 in migrated databases): the Google account's stable id, at most one user each.
    "ALTER TABLE chatbot_users ADD COLUMN IF NOT EXISTS google_sub TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_chatbot_users_google ON chatbot_users (google_sub) WHERE google_sub IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS chatbot_auth_tokens (
        token_hash  TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES chatbot_users(id) ON DELETE CASCADE,
        purpose     TEXT NOT NULL,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        expires_at  TIMESTAMPTZ NOT NULL
    )""",
    # Daily usage per user, for quotas (services/quotas.py). Days are UTC dates.
    """
    CREATE TABLE IF NOT EXISTS chatbot_usage (
        user_id       TEXT NOT NULL,
        day           DATE NOT NULL,
        messages      INTEGER NOT NULL DEFAULT 0,
        tokens        BIGINT NOT NULL DEFAULT 0,
        upload_bytes  BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day)
    )""",
    # Users' own model API keys, encrypted (services/user_keys.py). No foreign key: without accounts the
    # one local user ('local') has no users row but can still save keys. delete_user() removes them.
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
    # Upload indexing jobs (services/ingest_jobs.py): progress any copy of the app can report.
    """
    CREATE TABLE IF NOT EXISTS chatbot_jobs (
        id          TEXT PRIMARY KEY,
        owner_id    TEXT NOT NULL,
        data        JSONB NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chatbot_jobs_updated ON chatbot_jobs (updated_at)",
    # Server-wide settings (services/app_settings.py also creates it, for scripts that run without the store).
    """
    CREATE TABLE IF NOT EXISTS chatbot_settings (
        key         TEXT PRIMARY KEY,
        value       JSONB NOT NULL,
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
]


async def _warn_if_behind(conn: Any) -> None:
    """The database is managed by Alembic (core/migrate.py): say so loudly if it's behind this code."""
    try:
        from agentic_chatbot.core.migrate import head

        cur = await conn.execute("SELECT version_num FROM alembic_version")
        row = await cur.fetchone()
        at, newest = (row or {}).get("version_num"), head()
        if at != newest:
            logger.warning("Database is at migration %s but this code expects %s. Run: "
                           "python -m agentic_chatbot.core.migrate upgrade", at, newest)
    except Exception as exc:  # noqa: BLE001 - a check, never a reason not to start
        logger.info("Couldn't compare the database's migration with the code's: %s", exc)


def _own(alias: str = "") -> tuple[str, tuple]:
    """SQL condition and parameters limiting rows to the current user (none for ALL_USERS)."""
    owner = owner_filter()
    col = f"{alias}.owner_id" if alias else "owner_id"
    return ("TRUE", ()) if owner is None else (f"{col} = %s", (owner,))


class PostgresStore(ChatStore):
    backend = "postgres"

    def __init__(self, uri: str) -> None:
        self._uri = pg_conninfo(uri)
        self._pool = None

    async def init(self) -> None:
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        from agentic_chatbot.core.db import psycopg_pool_options

        try:
            self._pool = AsyncConnectionPool(
                conninfo=self._uri,
                kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row, "connect_timeout": 5},
                open=False,
                name="chat-store",
                **psycopg_pool_options(),  # small and shared limits (core/db.py)
            )
            await self._pool.open(wait=True, timeout=15)
            async with self._pool.connection() as conn:
                cur = await conn.execute("SELECT to_regclass('public.alembic_version') AS migrated")
                migrated = (await cur.fetchone())["migrated"]
                if migrated is None:
                    # Never migrated (development, tests): create what's missing, as before Alembic.
                    for stmt in _SCHEMA:
                        await conn.execute(stmt)
                else:
                    await _warn_if_behind(conn)
            logger.info("Postgres chat store ready")
        except Exception as exc:
            # Stop the pool's background reconnect workers instead of leaking them.
            if self._pool is not None:
                await self._pool.close(timeout=1)
                self._pool = None
            raise DatabaseException(f"Could not initialise chat store: {exc}") from exc

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()

    async def ping(self) -> bool:
        try:
            async with self._pool.connection() as conn:  # type: ignore[union-attr]
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def _fetch(self, sql: str, params: tuple = ()) -> list[dict]:
        try:
            async with self._pool.connection() as conn:  # type: ignore[union-attr]
                cur = await conn.execute(sql, params)
                return await cur.fetchall() if cur.description else []
        except Exception as exc:
            raise DatabaseException(f"Query failed: {exc}") from exc

    @staticmethod
    def _conv(row: dict) -> dict:
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "message_count": int(row.get("message_count") or 0),
            "last_route": row.get("last_route"),
            "project_id": row.get("project_id"),
        }

    _CONV_SQL = """SELECT c.id, c.title, c.created_at, c.updated_at, c.project_id,
                      (SELECT COUNT(*) FROM chatbot_messages m WHERE m.conversation_id = c.id) AS message_count,
                      (SELECT m.metadata->>'route' FROM chatbot_messages m WHERE m.conversation_id = c.id
                       AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1) AS last_route
               FROM chatbot_conversations c"""

    async def create_conversation(self, conversation_id: str, title: str, project_id: str | None = None) -> dict:
        await self._fetch(
            "INSERT INTO chatbot_conversations (id, title, project_id, owner_id) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING",
            (conversation_id, title, project_id, current_user_id()),
        )
        conv = await self.get_conversation(conversation_id)
        if conv is None:  # the id was already taken by another user
            raise ConversationTaken()
        return conv

    async def get_conversation(self, conversation_id: str) -> dict | None:
        own, params = _own("c")
        rows = await self._fetch(f"{self._CONV_SQL} WHERE c.id = %s AND {own}", (conversation_id, *params))
        return self._conv(rows[0]) if rows else None

    async def conversation_owner(self, conversation_id: str) -> str | None:
        rows = await self._fetch("SELECT owner_id FROM chatbot_conversations WHERE id = %s", (conversation_id,))
        return rows[0]["owner_id"] if rows else None

    async def list_conversations(self, query: str | None = None, limit: int = 100, project: str | None = None) -> list[dict]:
        own, own_params = _own("c")
        where, params = [own], list(own_params)
        if project == NO_PROJECT:
            where.append("c.project_id IS NULL")
        elif project is not None:
            where.append("c.project_id = %s")
            params.append(project)
        if query:
            like = f"%{query}%"
            where.append("(c.title ILIKE %s OR EXISTS (SELECT 1 FROM chatbot_messages m "
                         "WHERE m.conversation_id = c.id AND m.content ILIKE %s))")
            params += [like, like]
        rows = await self._fetch(
            f"{self._CONV_SQL} WHERE {' AND '.join(where)} ORDER BY c.updated_at DESC LIMIT %s",
            (*params, limit),
        )
        return [self._conv(r) for r in rows]

    async def rename_conversation(self, conversation_id: str, title: str) -> bool:
        own, params = _own()
        rows = await self._fetch(
            f"UPDATE chatbot_conversations SET title = %s, updated_at = NOW() WHERE id = %s AND {own} RETURNING id",
            (title, conversation_id, *params),
        )
        return bool(rows)

    async def delete_conversation(self, conversation_id: str) -> bool:
        own, params = _own()
        rows = await self._fetch(f"DELETE FROM chatbot_conversations WHERE id = %s AND {own} RETURNING id",
                                 (conversation_id, *params))
        return bool(rows)

    async def delete_all_conversations(self) -> int:
        own, params = _own()
        rows = await self._fetch(f"DELETE FROM chatbot_conversations WHERE {own} RETURNING id", params)
        return len(rows)

    async def get_messages(self, conversation_id: str) -> list[dict]:
        own, params = _own("c")
        rows = await self._fetch(
            f"""SELECT m.* FROM chatbot_messages m JOIN chatbot_conversations c ON c.id = m.conversation_id
                WHERE m.conversation_id = %s AND {own} ORDER BY m.created_at ASC""",
            (conversation_id, *params),
        )
        return [{**r, "created_at": _iso(r["created_at"]), "metadata": r.get("metadata") or {}} for r in rows]

    async def add_message(self, conversation_id: str, message_id: str, role: str, content: str, metadata: dict | None = None) -> dict:
        rows = await self._fetch(
            """INSERT INTO chatbot_messages (id, conversation_id, role, content, metadata)
               VALUES (%s, %s, %s, %s, %s::jsonb)
               ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content, metadata = EXCLUDED.metadata
               RETURNING *""",
            (message_id, conversation_id, role, content, json.dumps(metadata or {})),
        )
        await self._fetch("UPDATE chatbot_conversations SET updated_at = NOW() WHERE id = %s", (conversation_id,))
        row = rows[0]
        return {**row, "created_at": _iso(row["created_at"])}

    async def replace_last_assistant(self, conversation_id: str, expected_id: str, message_id: str,
                                     content: str, metadata: dict) -> dict | None:
        # Match the original answer and update the conversation in one statement.
        own, params = _own("c")
        rows = await self._fetch(
            f"""WITH replaced AS (
                    UPDATE chatbot_messages AS m
                    SET id = %s, content = %s, metadata = %s::jsonb, created_at = NOW()
                    FROM chatbot_conversations AS c
                    WHERE c.id = %s AND {own} AND m.conversation_id = c.id
                      AND m.role = 'assistant' AND m.id = %s
                      AND m.id = (SELECT id FROM chatbot_messages WHERE conversation_id = c.id
                                  ORDER BY created_at DESC LIMIT 1)
                    RETURNING m.*
                )
                UPDATE chatbot_conversations AS c SET updated_at = NOW()
                FROM replaced WHERE c.id = replaced.conversation_id RETURNING replaced.*""",
            (message_id, content, json.dumps(metadata), conversation_id, *params, expected_id),
        )
        return {**rows[0], "created_at": _iso(rows[0]["created_at"])} if rows else None

    async def stats(self) -> dict:
        own, params = _own()
        own_c, params_c = _own("c")
        rows = await self._fetch(
            f"""SELECT (SELECT COUNT(*) FROM chatbot_conversations WHERE {own}) AS conversations,
                      (SELECT COUNT(*) FROM chatbot_messages m JOIN chatbot_conversations c
                       ON c.id = m.conversation_id WHERE {own_c}) AS messages,
                      (SELECT COUNT(*) FROM chatbot_documents WHERE {own}) AS documents""",
            (*params, *params_c, *params),
        )
        return {k: int(v) for k, v in rows[0].items()}

    @staticmethod
    def _doc(row: dict) -> dict:
        return {**row, "created_at": _iso(row["created_at"])}

    async def add_document(self, doc: dict) -> None:
        await self._fetch(
            """INSERT INTO chatbot_documents (id, name, file_type, size_bytes, chunks, chunk_ids, project_id, keywords,
                                              keywords_version, owner_id)
               VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s)""",
            (doc["id"], doc["name"], doc["file_type"], doc["size_bytes"], doc["chunks"], json.dumps(doc["chunk_ids"]),
             doc.get("project_id"), json.dumps(doc.get("keywords") or []), int(doc.get("keywords_version") or 0),
             doc.get("owner_id") or current_user_id()),
        )

    async def set_document_keywords(self, doc_id: str, keywords: list[str], version: int = 0) -> None:
        await self._fetch("UPDATE chatbot_documents SET keywords = %s::jsonb, keywords_version = %s WHERE id = %s RETURNING id",
                          (json.dumps(list(keywords)), version, doc_id))

    async def list_documents(self) -> list[dict]:
        own, params = _own()
        rows = await self._fetch(f"SELECT * FROM chatbot_documents WHERE {own} ORDER BY created_at DESC", params)
        return [self._doc(r) for r in rows]

    async def get_document(self, doc_id: str) -> dict | None:
        own, params = _own()
        rows = await self._fetch(f"SELECT * FROM chatbot_documents WHERE id = %s AND {own}", (doc_id, *params))
        return self._doc(rows[0]) if rows else None

    async def delete_document(self, doc_id: str) -> bool:
        own, params = _own()
        rows = await self._fetch(f"DELETE FROM chatbot_documents WHERE id = %s AND {own} RETURNING id", (doc_id, *params))
        return bool(rows)

    async def delete_all_documents(self) -> int:
        own, params = _own()
        rows = await self._fetch(f"DELETE FROM chatbot_documents WHERE {own} RETURNING id", params)
        return len(rows)

    async def claim_local_data(self, user_id: str) -> int:
        n = 0
        for table in ("chatbot_conversations", "chatbot_documents", "chatbot_projects"):
            rows = await self._fetch(f"UPDATE {table} SET owner_id = %s WHERE owner_id = %s RETURNING id",
                                     (user_id, LOCAL_USER))
            n += len(rows)
        return n

    # accounts
    async def create_user(self, user: dict) -> dict | None:
        rows = await self._fetch(
            """INSERT INTO chatbot_users (id, email, name, password_hash, is_admin, email_verified_at, google_sub)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (email) DO NOTHING RETURNING *""",
            (user["id"], user["email"].lower(), user.get("name") or "", user["password_hash"],
             bool(user.get("is_admin")), user.get("email_verified_at"), user.get("google_sub")),
        )
        return rows[0] if rows else None

    async def get_user_by_google_sub(self, sub: str) -> dict | None:
        rows = await self._fetch("SELECT * FROM chatbot_users WHERE google_sub = %s", (sub,)) if sub else []
        return rows[0] if rows else None

    async def get_user(self, user_id: str) -> dict | None:
        rows = await self._fetch("SELECT * FROM chatbot_users WHERE id = %s", (user_id,))
        return rows[0] if rows else None

    async def get_user_by_email(self, email: str) -> dict | None:
        rows = await self._fetch("SELECT * FROM chatbot_users WHERE email = %s", (email.lower(),))
        return rows[0] if rows else None

    async def count_users(self) -> int:
        rows = await self._fetch("SELECT COUNT(*) AS n FROM chatbot_users")
        return int(rows[0]["n"])

    async def first_admin(self) -> dict | None:
        rows = await self._fetch("SELECT * FROM chatbot_users WHERE is_admin ORDER BY created_at LIMIT 1")
        return rows[0] if rows else None

    _USER_FIELDS = ("name", "password_hash", "is_admin", "email_verified_at", "google_sub")

    async def update_user(self, user_id: str, **fields: Any) -> dict | None:
        cols = [k for k in fields if k in self._USER_FIELDS]
        if not cols:
            return await self.get_user(user_id)
        sets = ", ".join(f"{c} = %s" for c in cols)
        rows = await self._fetch(f"UPDATE chatbot_users SET {sets} WHERE id = %s RETURNING *",
                                 (*(fields[c] for c in cols), user_id))
        return rows[0] if rows else None

    async def create_session(self, token_hash: str, user_id: str, expires_at: datetime) -> None:
        await self._fetch("INSERT INTO chatbot_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                          (token_hash, user_id, expires_at))

    async def get_session(self, token_hash: str) -> dict | None:
        rows = await self._fetch("SELECT user_id, expires_at, last_seen_at FROM chatbot_sessions WHERE token_hash = %s",
                                 (token_hash,))
        return rows[0] if rows else None

    async def touch_session(self, token_hash: str, expires_at: datetime) -> None:
        await self._fetch("UPDATE chatbot_sessions SET expires_at = %s, last_seen_at = NOW() WHERE token_hash = %s",
                          (expires_at, token_hash))

    async def delete_session(self, token_hash: str) -> None:
        await self._fetch("DELETE FROM chatbot_sessions WHERE token_hash = %s", (token_hash,))

    async def delete_user_sessions(self, user_id: str) -> int:
        return len(await self._fetch("DELETE FROM chatbot_sessions WHERE user_id = %s RETURNING token_hash", (user_id,)))

    async def create_token(self, token_hash: str, user_id: str, purpose: str, expires_at: datetime) -> None:
        await self._fetch("INSERT INTO chatbot_auth_tokens (token_hash, user_id, purpose, expires_at) VALUES (%s, %s, %s, %s)",
                          (token_hash, user_id, purpose, expires_at))

    async def consume_token(self, token_hash: str, purpose: str) -> str | None:
        rows = await self._fetch(
            "DELETE FROM chatbot_auth_tokens WHERE token_hash = %s AND purpose = %s AND expires_at > NOW() RETURNING user_id",
            (token_hash, purpose),
        )
        return rows[0]["user_id"] if rows else None

    async def delete_tokens(self, user_id: str, purpose: str) -> None:
        await self._fetch("DELETE FROM chatbot_auth_tokens WHERE user_id = %s AND purpose = %s", (user_id, purpose))

    # projects
    @staticmethod
    def _project_row(row: dict) -> dict:
        return {
            "id": row["id"], "name": row["name"], "instructions": row["instructions"] or "",
            "created_at": _iso(row["created_at"]), "updated_at": _iso(row["updated_at"]),
            "chat_count": int(row.get("chat_count") or 0), "document_count": int(row.get("document_count") or 0),
        }

    _PROJECT_SQL = """SELECT p.*,
        (SELECT COUNT(*) FROM chatbot_conversations c WHERE c.project_id = p.id) AS chat_count,
        (SELECT COUNT(*) FROM chatbot_documents d WHERE d.project_id = p.id) AS document_count
        FROM chatbot_projects p"""

    async def create_project(self, project_id: str, name: str, instructions: str = "") -> dict:
        await self._fetch("INSERT INTO chatbot_projects (id, name, instructions, owner_id) VALUES (%s, %s, %s, %s)",
                          (project_id, name, instructions, current_user_id()))
        project = await self.get_project(project_id)
        assert project is not None
        return project

    async def get_project(self, project_id: str) -> dict | None:
        own, params = _own("p")
        rows = await self._fetch(f"{self._PROJECT_SQL} WHERE p.id = %s AND {own}", (project_id, *params))
        return self._project_row(rows[0]) if rows else None

    async def list_projects(self) -> list[dict]:
        own, params = _own("p")
        rows = await self._fetch(f"{self._PROJECT_SQL} WHERE {own} ORDER BY p.updated_at DESC", params)
        return [self._project_row(r) for r in rows]

    async def update_project(self, project_id: str, name: str | None = None, instructions: str | None = None) -> dict | None:
        own, params = _own()
        rows = await self._fetch(
            f"""UPDATE chatbot_projects SET name = COALESCE(%s, name), instructions = COALESCE(%s, instructions),
               updated_at = NOW() WHERE id = %s AND {own} RETURNING id""",
            (name, instructions, project_id, *params),
        )
        return await self.get_project(project_id) if rows else None

    async def delete_project(self, project_id: str) -> bool:
        own, params = _own()
        return bool(await self._fetch(f"DELETE FROM chatbot_projects WHERE id = %s AND {own} RETURNING id",
                                      (project_id, *params)))

    async def get_usage(self, user_id: str, day: date) -> dict:
        rows = await self._fetch(
            "SELECT messages, tokens, upload_bytes FROM chatbot_usage WHERE user_id = %s AND day = %s", (user_id, day))
        return _usage_row(**rows[0]) if rows else _usage_row()

    async def add_usage(self, user_id: str, day: date, *, messages: int = 0, tokens: int = 0,
                        upload_bytes: int = 0) -> dict:
        rows = await self._fetch(
            "INSERT INTO chatbot_usage (user_id, day, messages, tokens, upload_bytes) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (user_id, day) DO UPDATE SET messages = chatbot_usage.messages + EXCLUDED.messages, "
            "tokens = chatbot_usage.tokens + EXCLUDED.tokens, "
            "upload_bytes = chatbot_usage.upload_bytes + EXCLUDED.upload_bytes "
            "RETURNING messages, tokens, upload_bytes",
            (user_id, day, int(messages), int(tokens), int(upload_bytes)))
        return _usage_row(**rows[0])

    async def delete_usage(self, user_id: str) -> int:
        return len(await self._fetch("DELETE FROM chatbot_usage WHERE user_id = %s RETURNING day", (user_id,)))

    async def delete_user(self, user_id: str) -> bool:
        await self._fetch("DELETE FROM chatbot_user_keys WHERE user_id = %s", (user_id,))
        await self._fetch("DELETE FROM chatbot_jobs WHERE owner_id = %s", (user_id,))  # file names in progress records
        # Sessions and one-time tokens go with the user row (ON DELETE CASCADE).
        return bool(await self._fetch("DELETE FROM chatbot_users WHERE id = %s RETURNING id", (user_id,)))

    async def set_user_key(self, user_id: str, provider: str, ciphertext: str, last4: str, model: str) -> None:
        await self._fetch(
            "INSERT INTO chatbot_user_keys (user_id, provider, ciphertext, last4, model) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (user_id, provider) DO UPDATE SET ciphertext = EXCLUDED.ciphertext, "
            "last4 = EXCLUDED.last4, model = EXCLUDED.model",
            (user_id, provider, ciphertext, last4, model))

    async def list_user_keys(self, user_id: str) -> list[dict]:
        return await self._fetch(
            "SELECT provider, ciphertext, last4, model, created_at FROM chatbot_user_keys WHERE user_id = %s "
            "ORDER BY created_at", (user_id,))

    async def delete_user_key(self, user_id: str, provider: str) -> bool:
        return bool(await self._fetch(
            "DELETE FROM chatbot_user_keys WHERE user_id = %s AND provider = %s RETURNING provider", (user_id, provider)))

    async def all_user_keys(self) -> list[dict]:
        return await self._fetch(
            "SELECT user_id, provider, ciphertext, last4, model FROM chatbot_user_keys ORDER BY user_id, provider")

    async def save_job(self, job: dict) -> None:
        await self._fetch(
            "INSERT INTO chatbot_jobs (id, owner_id, data, updated_at) VALUES (%s, %s, %s::jsonb, to_timestamp(%s)) "
            "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at",
            (job["id"], job.get("owner_id") or LOCAL_USER, json.dumps(job, default=str),
             float(job.get("updated_at") or 0)))

    async def get_job(self, job_id: str) -> dict | None:
        rows = await self._fetch("SELECT data FROM chatbot_jobs WHERE id = %s", (job_id,))
        return dict(rows[0]["data"]) if rows else None

    async def delete_jobs_before(self, updated_before: float) -> int:
        rows = await self._fetch("DELETE FROM chatbot_jobs WHERE updated_at < to_timestamp(%s) RETURNING id",
                                 (float(updated_before),))
        return len(rows)


# ─── singleton ──────────────────────────────────────────────────────────────

_store: ChatStore | None = None


async def init_store() -> ChatStore:
    global _store
    settings = get_settings()
    if settings.db_uri:
        # One quick, shared reachability probe (cached) instead of a 15 s pool timeout per component.
        reason = await asyncio.to_thread(check_postgres, settings.db_uri)
        if reason and not settings.is_production:
            logger.warning("%s Chat history is kept in memory for now.", unreachable_hint(settings.db_uri, reason))
            _store = MemoryStore()
            return _store
        store: ChatStore = PostgresStore(settings.db_uri)
        try:
            await store.init()
        except DatabaseException as exc:
            if settings.is_production:
                raise
            logger.error("Postgres chat store unavailable (%s); using in-memory store", exc)
            store = MemoryStore()
    else:
        logger.warning("DB_URI not set: chat history is kept in memory and resets on restart")
        store = MemoryStore()
    _store = store
    return store


def get_store() -> ChatStore:
    global _store
    if _store is None:
        _store = MemoryStore()
    return _store


def set_store(store: ChatStore | None) -> None:
    global _store
    _store = store
