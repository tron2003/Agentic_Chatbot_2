"""
A user's own account: change name and password, export everything, delete everything.

Deleting an account removes, in this order, everything that belongs to it:

1. conversations and their messages (chat store) and the model's checkpoints
   for each of them (LangGraph), so nothing can be resumed;
2. documents: their vectors, registry rows and spreadsheet copies;
3. projects;
4. long-term memories;
5. usage counters, saved API keys, sessions, one-time tokens and the user row.

It runs as that user (core/tenancy.py), so the same owner filters that keep
users apart in every request decide what is deleted: it can't touch anyone
else's rows. The password is asked again first, and the admin can't delete
their account while other accounts exist (nobody would be left to manage the
server); the last account can, and the next sign-up becomes the admin.

Export returns the same data as JSON, minus secrets: no password hash, no API
keys (only which providers and their last four characters), no vectors.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import as_user
from agentic_chatbot.services import auth, user_keys
from agentic_chatbot.services.auth import AuthError
from agentic_chatbot.services.store import get_store

logger = logging.getLogger(__name__)


async def _user(user_id: str) -> dict[str, Any]:
    user = await get_store().get_user(user_id)
    if not user:
        raise AuthError("NOT_FOUND", "This account doesn't exist anymore.", 404)
    return user


async def _check_password(user: dict[str, Any], password: str) -> None:
    """Confirm it's really them before a change. Accounts made with Google have no password: they type their
    email address instead (the app says so when the user's ``has_password`` is false)."""
    if not user.get("password_hash"):
        if (password or "").strip().lower() != user["email"].lower():
            raise AuthError("WRONG_CONFIRMATION", "Type your account's email address to confirm.", 403)
        return
    if not auth.verify_password(password or "", user["password_hash"]):
        raise AuthError("WRONG_PASSWORD", "That password isn't right.", 403)


async def update_profile(user_id: str, name: str) -> dict[str, Any]:
    await _user(user_id)
    user = await get_store().update_user(user_id, name=(name or "").strip()[:80])
    return auth.public_user(user or await _user(user_id))


async def change_password(user_id: str, current: str, new: str) -> tuple[dict[str, Any], str]:
    """Check the current password, set the new one, sign out every other session. Returns a new session."""
    user = await _user(user_id)
    await _check_password(user, current)
    auth.check_password(new)
    if auth.verify_password(new, user["password_hash"]):
        raise AuthError("SAME_PASSWORD", "Choose a password different from the current one.", 422)
    store = get_store()
    user = await store.update_user(user_id, password_hash=auth.hash_password(new)) or user
    await store.delete_user_sessions(user_id)
    logger.info("Password changed; other sessions signed out", extra={"user_id": user_id})
    return auth.public_user(user), await auth.start_session(user_id)


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


async def export_data(user_id: str) -> dict[str, Any]:
    from agentic_chatbot.services.long_term_memory import get_memory_store, list_memories

    user = await _user(user_id)
    store = get_store()
    with as_user(user_id):
        conversations = []
        for conv in await store.list_conversations(limit=100_000):
            messages = await store.get_messages(conv["id"])
            conversations.append({**conv, "messages": messages})
        projects = await store.list_projects()
        documents = [{k: _iso(v) for k, v in d.items() if k not in ("chunk_ids", "owner_id")}
                     for d in await store.list_documents()]
    memory_store = get_memory_store()
    memories = await list_memories(memory_store, user_id) if memory_store is not None else []
    return {
        "exported_at": datetime.now(UTC).isoformat(),
        "app": get_settings().app_name,
        "account": {**auth.public_user(user), "created_at": _iso(user.get("created_at"))},
        "conversations": conversations,
        "projects": projects,
        "documents": documents,
        "memories": memories,
        "own_api_keys": [{k: v for k, v in key.items() if k != "readable"} for key in await user_keys.list_public(user_id)],
        "note": "Document files and their search vectors aren't included; download originals before deleting.",
    }


async def delete_account(user_id: str, password: str, checkpointer: Any = None) -> dict[str, int]:
    """Delete the account and everything in it. ``checkpointer``: the pipeline's, to forget each chat."""
    from agentic_chatbot.services.knowledge_base import get_knowledge_base
    from agentic_chatbot.services.long_term_memory import clear_memories, get_memory_store

    store = get_store()
    user = await _user(user_id)
    await _check_password(user, password)
    if user.get("is_admin") and await store.count_users() > 1:
        raise AuthError("ADMIN_CANNOT_LEAVE",
                        "The admin account can't be deleted while other accounts exist on this server.", 409)

    counts = {"conversations": 0, "documents": 0, "projects": 0, "memories": 0}
    with as_user(user_id):
        ids = [c["id"] for c in await store.list_conversations(limit=100_000)]
        counts["conversations"] = await store.delete_all_conversations()
        if checkpointer is not None:
            for cid in ids:
                try:
                    await checkpointer.adelete_thread(cid)
                except Exception as exc:  # noqa: BLE001 - the transcript is gone either way
                    logger.warning("Couldn't delete checkpoints of %s: %s", cid, exc)
        counts["documents"] = await get_knowledge_base().clear()  # vectors, rows and spreadsheet copies
        for project in await store.list_projects():
            if await store.delete_project(project["id"]):
                counts["projects"] += 1
    memory_store = get_memory_store()
    if memory_store is not None:
        counts["memories"] = await clear_memories(memory_store, user_id)
    await store.delete_usage(user_id)
    await store.delete_user(user_id)  # saved keys, sessions and one-time tokens with it
    logger.info("Account deleted", extra={"user_id": user_id, **counts})
    return counts
