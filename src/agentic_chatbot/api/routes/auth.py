"""Accounts: sign up, sign in and out, confirm email, reset password (services/auth.py)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from agentic_chatbot.api.security import limiter
from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import LOCAL_USER
from agentic_chatbot.services import auth
from agentic_chatbot.services.auth import SESSION_COOKIE, public_user
from agentic_chatbot.services.email_sender import delivery as email_delivery

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SignUpIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=auth.MAX_PASSWORD)
    name: str = Field("", max_length=80)


class SignInIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=auth.MAX_PASSWORD)


class EmailIn(BaseModel):
    email: str = Field(max_length=254)


class TokenIn(BaseModel):
    token: str = Field(max_length=200)


class ResetIn(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=auth.MAX_PASSWORD)


def _accounts_on() -> None:
    if not get_settings().accounts_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Accounts are switched off on this server (AUTH_ENABLED).")


def _throttle(request: Request) -> None:
    """Slow down password guessing and email spamming: a few attempts per minute per IP."""
    ip = request.client.host if request.client else "unknown"
    wait = limiter.check(f"auth:{ip}", get_settings().auth_rate_limit_per_minute)
    if wait is not None:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Too many attempts. Try again in {int(wait) + 1} seconds.",
                            headers={"Retry-After": str(int(wait) + 1)})


def _base(request: Request) -> str:
    """Where emailed links point: PUBLIC_URL, else the page that sent the request (the Vite dev server in
    development), else this server."""
    origin = request.headers.get("origin")
    if origin and origin in get_settings().cors_origins:
        return origin
    return str(request.base_url)


def _set_cookie(request: Request, response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        SESSION_COOKIE, token, max_age=max(1, settings.auth_session_days) * 86400, httponly=True,
        secure=settings.is_production or request.url.scheme == "https", samesite="lax", path="/",
    )


@router.get("/config")
async def config():
    """What the sign-in page should offer. Public."""
    s = get_settings()
    return {"accounts": s.accounts_enabled, "signup_open": s.auth_signup_open,
            "email_verification": s.auth_require_email_verification, "app_name": s.app_name,
            "min_password": auth.MIN_PASSWORD, "contact_email": s.contact_email or None,
            # "log": no email service, so links are written to the backend's log instead of emailed.
            "email_delivery": email_delivery()}


@router.get("/me")
async def me(request: Request):
    """The signed-in user, or 401. With accounts off, the local user."""
    if not get_settings().accounts_enabled:
        return {"user": {"id": LOCAL_USER, "email": "", "name": "", "is_admin": True, "email_verified": True},
                "accounts": False}
    user = await auth.session_user(request.cookies.get(SESSION_COOKIE))
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in.")
    return {"user": public_user(user), "accounts": True}


@router.post("/signup", status_code=status.HTTP_201_CREATED)
async def signup(body: SignUpIn, request: Request, response: Response):
    _accounts_on()
    _throttle(request)
    user, token = await auth.sign_up(body.email, body.password, body.name, _base(request))
    if token:
        _set_cookie(request, response, token)
        return {"user": public_user(user), "verification_required": False}
    return {"user": None, "verification_required": True, "email": user["email"]}


@router.post("/login")
async def login(body: SignInIn, request: Request, response: Response):
    _accounts_on()
    _throttle(request)
    user, token = await auth.sign_in(body.email, body.password)
    _set_cookie(request, response, token)
    return {"user": public_user(user)}


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, response: Response):
    await auth.end_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.post("/verify")
async def verify(body: TokenIn, request: Request, response: Response):
    _accounts_on()
    _throttle(request)
    user, token = await auth.verify_email(body.token)
    _set_cookie(request, response, token)
    return {"user": public_user(user)}


@router.post("/resend-verification", status_code=status.HTTP_202_ACCEPTED)
async def resend(body: EmailIn, request: Request):
    _accounts_on()
    _throttle(request)
    await auth.resend_verification(body.email, _base(request))
    return {"sent": True}


@router.post("/forgot", status_code=status.HTTP_202_ACCEPTED)
async def forgot(body: EmailIn, request: Request):
    _accounts_on()
    _throttle(request)
    await auth.request_password_reset(body.email, _base(request))
    return {"sent": True}


@router.post("/reset")
async def reset(body: ResetIn, request: Request, response: Response):
    _accounts_on()
    _throttle(request)
    user, token = await auth.reset_password(body.token, body.password)
    _set_cookie(request, response, token)
    return {"user": public_user(user)}
