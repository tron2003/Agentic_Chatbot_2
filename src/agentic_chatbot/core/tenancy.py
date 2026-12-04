"""
Who a request acts for, so every query only sees that user's data.

The auth dependency (api/auth.py) sets the user once per request; the chat
store, the knowledge base, long-term memory and upload jobs read it with
``current_user_id()``. It is a context variable, like the project scope
(core/scope.py), so LangGraph node tasks, background upload jobs and worker
threads started by the request inherit it without passing it through every call.

* Accounts off (local, single user): everything belongs to ``LOCAL_USER``.
* Accounts on: a signed-in user's id (``u_…``). The first account takes over
  the ``LOCAL_USER`` data created before accounts were switched on.
* ``ALL_USERS``: startup jobs that maintain every user's data (keyword
  backfill). Never set from a request.

Nothing set means ``LOCAL_USER``, so code that forgets to set a user sees only
data from before accounts, never another user's.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

LOCAL_USER = "local"
ALL_USERS = "*"


@dataclass(frozen=True)
class Principal:
    user_id: str
    is_admin: bool = False
    email: str | None = None
    name: str | None = None
    via: str = "local"  # local | session | api_key


_principal: ContextVar[Principal | None] = ContextVar("principal", default=None)


def current_principal() -> Principal:
    return _principal.get() or Principal(LOCAL_USER, is_admin=True)


def current_user_id() -> str:
    return current_principal().user_id


def owner_filter() -> str | None:
    """The owner id to filter on, or None for ``ALL_USERS`` (no filter)."""
    user = current_user_id()
    return None if user == ALL_USERS else user


def set_principal(principal: Principal | None) -> None:
    """Set for the rest of the current task (the auth dependency; async generators)."""
    _principal.set(principal)


@contextmanager
def use_principal(principal: Principal | None) -> Iterator[None]:
    token = _principal.set(principal)
    try:
        yield
    finally:
        _principal.reset(token)


@contextmanager
def as_user(user_id: str, *, is_admin: bool = False) -> Iterator[None]:
    with use_principal(Principal(user_id, is_admin=is_admin, via="internal")):
        yield
