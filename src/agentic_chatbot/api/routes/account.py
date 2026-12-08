"""
The signed-in user's own account (services/account.py) and their own model API keys (services/user_keys.py).

Profile, password, export and delete need a signed-in session: API keys act as the admin, and a script
should never be able to delete the admin's account. Saved model keys also work without accounts (the local
user, e.g. the offline Windows app), where the server owner is the only user.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agentic_chatbot.api.auth import authenticate
from agentic_chatbot.api.routes.auth import _set_cookie, _throttle
from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import Principal
from agentic_chatbot.services import account, auth, user_keys
from agentic_chatbot.services.auth import SESSION_COOKIE
from agentic_chatbot.services.store import get_store

router = APIRouter(prefix="/api/account", tags=["account"], dependencies=[Depends(authenticate)])


class ProfileIn(BaseModel):
    name: str = Field("", max_length=80)


class PasswordIn(BaseModel):
    current_password: str = Field(max_length=auth.MAX_PASSWORD)
    new_password: str = Field(max_length=auth.MAX_PASSWORD)


class DeleteIn(BaseModel):
    password: str = Field(max_length=auth.MAX_PASSWORD)
    confirm: str = Field(max_length=20, description='Type "DELETE" to confirm')


class KeyIn(BaseModel):
    api_key: str = Field(max_length=user_keys.MAX_KEY)
    model: str = Field("", max_length=200)


def _session_user(request: Request) -> Principal:
    principal: Principal = request.state.principal
    if not get_settings().accounts_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Accounts are switched off on this server (AUTH_ENABLED).")
    if principal.via != "session":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Sign in to change your account. API keys can't do this.")
    return principal


@router.get("")
async def get_account(request: Request):
    principal: Principal = request.state.principal
    ok, why = user_keys.available()
    store = get_store()
    user = await store.get_user(principal.user_id) if principal.via == "session" else None
    return {
        "user": auth.public_user(user) if user else None,
        "can_delete": bool(user) and not (user.get("is_admin") and await store.count_users() > 1),
        "own_keys": {"available": ok, "reason": why or None},
    }


@router.patch("")
async def update_profile(body: ProfileIn, request: Request):
    principal = _session_user(request)
    return {"user": await account.update_profile(principal.user_id, body.name)}


@router.post("/password")
async def change_password(body: PasswordIn, request: Request, response: Response):
    principal = _session_user(request)
    _throttle(request)
    user, token = await account.change_password(principal.user_id, body.current_password, body.new_password)
    _set_cookie(request, response, token)  # this browser stays signed in; every other session ends
    return {"user": user}


@router.get("/export")
async def export_account(request: Request):
    principal = _session_user(request)
    data = await account.export_data(principal.user_id)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    # Headers must be ASCII: "Reittiä" becomes "reittia" (accents dropped, anything else removed).
    app = unicodedata.normalize("NFKD", get_settings().app_name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", app.lower()).strip("-") or "account"
    name = f"{slug}-export-{stamp}.json"
    return JSONResponse(jsonable_encoder(data), headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/delete")
async def delete_account(body: DeleteIn, request: Request, response: Response):
    principal = _session_user(request)
    _throttle(request)
    if body.confirm.strip().upper() != "DELETE":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, 'Type DELETE to confirm.')
    pipeline = getattr(request.app.state, "pipeline", None)
    counts = await account.delete_account(principal.user_id, body.password, getattr(pipeline, "checkpointer", None))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"deleted": True, **counts}


# ── own model API keys ───────────────────────────────────────────────────────

@router.get("/keys")
async def list_keys(request: Request):
    principal: Principal = request.state.principal
    ok, why = user_keys.available()
    return {
        "available": ok,
        "reason": why or None,
        "providers": [{"id": pid, **info} for pid, info in user_keys.PROVIDERS.items()],
        "keys": await user_keys.list_public(principal.user_id),
    }


@router.put("/keys/{provider}")
async def save_key(provider: str, body: KeyIn, request: Request):
    principal: Principal = request.state.principal
    try:
        saved = await user_keys.save_key(principal.user_id, provider, body.api_key, body.model)
    except user_keys.UserKeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return saved


@router.get("/keys/{provider}/models")
async def key_models(provider: str, request: Request):
    """The chat models the saved key for this provider can use today, asked from the provider."""
    principal: Principal = request.state.principal
    if provider not in user_keys.PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider.")
    key = await user_keys._saved_key(principal.user_id, provider)
    if not key:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No saved key for that provider.")
    try:
        models = await user_keys.available_models(provider, key)
    except user_keys.UserKeyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    preferred = [m for m in user_keys.PREFERRED[provider] if m in models]
    return {"provider": provider, "models": preferred + sorted(m for m in models if m not in preferred)}


@router.delete("/keys/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_key(provider: str, request: Request):
    principal: Principal = request.state.principal
    if not await user_keys.remove_key(principal.user_id, provider):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No saved key for that provider.")
