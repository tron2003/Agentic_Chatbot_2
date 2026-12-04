"""
Who is calling: the dependency every protected /api route runs first.

* Accounts on (``AUTH_ENABLED``, default in production): a signed-in session
  cookie, or an API key from ``API_KEYS`` (scripts; acts as the first admin).
  Anything else gets 401. Cookie requests that change something must come from
  this site (Origin check), on top of the cookie's SameSite=Lax.
* Accounts off (development): everyone is the one local user, as before;
  ``API_KEYS``, when set, is still required.

The result is set as the current principal (core/tenancy.py), which the chat
store, knowledge base and memory read to keep each user's data apart.
"""

from __future__ import annotations

import hmac
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, status

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import LOCAL_USER, Principal, current_principal, set_principal
from agentic_chatbot.services.auth import SESSION_COOKIE, session_user
from agentic_chatbot.services.store import get_store

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def presented_key(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key")


def _key_matches(presented: str | None, keys: set[str]) -> bool:
    return bool(presented) and any(hmac.compare_digest(presented, k) for k in keys)  # type: ignore[arg-type]


async def service_principal(via: str = "api_key") -> Principal:
    """Who API-key callers (scripts, the OpenAI-compatible API, MCP clients) act as: the first admin."""
    if get_settings().accounts_enabled:
        admin = await get_store().first_admin()
        if admin:
            return Principal(admin["id"], is_admin=True, email=admin["email"], name=admin.get("name"), via=via)
    return Principal(LOCAL_USER, is_admin=True, via=via)


def _same_site(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True  # same-origin fetches from older browsers, curl, server-to-server
    if origin in get_settings().cors_origins:
        return True
    return urlsplit(origin).netloc == request.headers.get("host", "")


def _unauthorized(message: str = "Sign in to continue.") -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, message, headers={"WWW-Authenticate": "Bearer"})


async def authenticate(request: Request) -> Principal:
    settings = get_settings()
    keys = settings.api_key_set
    key = presented_key(request)
    if keys and _key_matches(key, keys):
        principal = await service_principal()
    elif settings.accounts_enabled:
        user = await session_user(request.cookies.get(SESSION_COOKIE))
        if not user:
            raise _unauthorized()
        if request.method not in SAFE_METHODS and not _same_site(request):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This request didn't come from this site.")
        principal = Principal(user["id"], is_admin=bool(user.get("is_admin")), email=user["email"],
                              name=user.get("name") or None, via="session")
    elif keys:
        raise _unauthorized("Missing or invalid API key.")
    else:
        principal = Principal(LOCAL_USER, is_admin=True)
    set_principal(principal)
    request.state.principal = principal
    return principal


async def require_admin(request: Request) -> None:
    """For settings that affect every user: the model, MCP connections, service status."""
    principal = getattr(request.state, "principal", None) or current_principal()
    if not principal.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the admin can change this.")


async def authenticate_if_accounts(request: Request) -> Principal:
    """For /api/meta: signed-in users only when accounts are on; open otherwise, as before (the UI reads it
    to learn whether an API key is needed)."""
    if get_settings().accounts_enabled:
        return await authenticate(request)
    principal = Principal(LOCAL_USER, is_admin=True)
    set_principal(principal)
    request.state.principal = principal
    return principal
