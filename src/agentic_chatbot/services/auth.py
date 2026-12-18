"""
Accounts: sign-up, sign-in, sessions, email verification and password reset.

* Passwords are hashed with scrypt (Python's standard library, so no extra
  dependency): N=2^15, r=8, p=1, a 16-byte salt per password.
* A session is a random 256-bit token in an httpOnly cookie. Only its SHA-256
  is stored, so a database leak doesn't give working sessions. Sessions can be
  revoked (sign out, password reset), which a stateless JWT can't do.
* Verification and reset links carry a one-time token, also stored hashed:
  confirm-email lasts 24 hours, reset lasts 1 hour, both work once.
* Sign-in answers the same way, in about the same time, whether or not the
  email has an account; "forgot password" always says the email is on its way.
* The first account becomes the admin and takes over everything created
  before accounts were switched on (chats, files, projects, memories).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.core.tenancy import LOCAL_USER
from agentic_chatbot.exception.exception import CustomException
from agentic_chatbot.services.email_sender import email_configured, send_email
from agentic_chatbot.services.store import get_store

logger = logging.getLogger(__name__)

SESSION_COOKIE = "reittia_session"
VERIFY, RESET = "verify_email", "reset_password"
VERIFY_HOURS, RESET_HOURS = 24, 1
MIN_PASSWORD, MAX_PASSWORD = 12, 256
_SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


class AuthError(CustomException):
    status_code = 400
    error_code = "AUTH_ERROR"

    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__(f"{code}: {message}", error_code=code, status_code=status_code, public_message=message)


def utcnow() -> datetime:
    return datetime.now(UTC)


# ── passwords and tokens ─────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=_SCRYPT["maxmem"], dklen=len(expected))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH: str | None = None


def _dummy_check(password: str) -> None:
    """Spend the same time as a real check, so response times don't reveal which emails have accounts."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY_HASH)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    return token, token_hash(token)


# ── validation ───────────────────────────────────────────────────────────────

def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise AuthError("INVALID_EMAIL", "Enter a valid email address.", 422)
    return email


def check_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise AuthError("WEAK_PASSWORD", f"Use at least {MIN_PASSWORD} characters for your password.", 422)
    if len(password) > MAX_PASSWORD:
        raise AuthError("WEAK_PASSWORD", f"Use at most {MAX_PASSWORD} characters for your password.", 422)


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {"id": user["id"], "email": user["email"], "name": user.get("name") or "",
            "is_admin": bool(user.get("is_admin")), "email_verified": bool(user.get("email_verified_at")),
            # False for accounts made with Google: they confirm account changes with their email instead.
            "has_password": bool(user.get("password_hash")), "google": bool(user.get("google_sub"))}


def _base_url(request_base: str) -> str:
    return (get_settings().public_url or request_base).rstrip("/")


# ── sessions ─────────────────────────────────────────────────────────────────

def _session_expiry() -> datetime:
    return utcnow() + timedelta(days=max(1, get_settings().auth_session_days))


async def start_session(user_id: str) -> str:
    token, hashed = new_token()
    await get_store().create_session(hashed, user_id, _session_expiry())
    return token


async def session_user(token: str | None) -> dict[str, Any] | None:
    """The user a session cookie belongs to, or None (unknown, expired, user gone or not verified)."""
    if not token or len(token) > 200:
        return None
    store = get_store()
    hashed = token_hash(token)
    session = await store.get_session(hashed)
    if not session:
        return None
    if session["expires_at"] <= utcnow():
        await store.delete_session(hashed)
        return None
    user = await store.get_user(session["user_id"])
    if not user or (_verification_required() and not user.get("email_verified_at")):
        return None
    # Slide the expiry at most once an hour, so active users stay signed in without a write per request.
    if session.get("last_seen_at") and utcnow() - session["last_seen_at"] > timedelta(hours=1):
        await store.touch_session(hashed, _session_expiry())
    return user


async def end_session(token: str | None) -> None:
    if token:
        await get_store().delete_session(token_hash(token))


# ── flows ────────────────────────────────────────────────────────────────────

def _verification_required() -> bool:
    return get_settings().auth_require_email_verification


async def _send_link(user: dict, purpose: str, base_url: str) -> None:
    store = get_store()
    await store.delete_tokens(user["id"], purpose)  # only the newest link works
    token, hashed = new_token()
    hours = VERIFY_HOURS if purpose == VERIFY else RESET_HOURS
    await store.create_token(hashed, user["id"], purpose, utcnow() + timedelta(hours=hours))
    app = get_settings().app_name
    greeting = f"Hi {user.get('name') or 'there'},"
    if purpose == VERIFY:
        link = f"{_base_url(base_url)}/verify?token={token}"
        await send_email(user["email"], f"Confirm your email for {app}",
                         f"{greeting}\n\nConfirm your email address to finish creating your {app} account:\n\n{link}\n\n"
                         f"The link works once and expires in {VERIFY_HOURS} hours. "
                         "If you didn't sign up, you can ignore this email.\n")
    else:
        link = f"{_base_url(base_url)}/reset?token={token}"
        await send_email(user["email"], f"Reset your {app} password",
                         f"{greeting}\n\nChoose a new password here:\n\n{link}\n\n"
                         f"The link works once and expires in {RESET_HOURS} hour. "
                         "If you didn't ask for this, you can ignore this email; your password hasn't changed.\n")


async def _claim_local_data(user_id: str) -> None:
    """The first account takes over chats, files, projects and memories made before accounts existed."""
    moved = await get_store().claim_local_data(user_id)
    from agentic_chatbot.core.settings import config_section
    from agentic_chatbot.services.long_term_memory import add_memory, clear_memories, get_memory_store, list_memories

    store = get_memory_store()
    local = str(config_section("memory").get("user_id") or LOCAL_USER)  # the namespace used before accounts
    memories = 0
    if store is not None:
        for item in reversed(await list_memories(store, local)):
            await add_memory(store, user_id, item["content"], category=item.get("category") or "fact",
                             source=item.get("source") or "manual")
            memories += 1
        if memories:
            await clear_memories(store, local)
    if moved or memories:
        logger.info("First account took over %d existing items and %d memories", moved, memories)


async def sign_up(email: str, password: str, name: str, base_url: str) -> tuple[dict, str | None]:
    """Create an account. Returns (user, session token); the token is None while the email awaits confirmation."""
    settings = get_settings()
    store = get_store()
    email = clean_email(email)
    check_password(password)
    name = (name or "").strip()[:80]
    first = await store.count_users() == 0
    if not first and not settings.auth_signup_open:
        raise AuthError("SIGNUP_CLOSED", "New accounts are invite-only on this server.", 403)
    needs_email = _verification_required()
    if needs_email and settings.is_production and not email_configured():
        raise AuthError("EMAIL_NOT_CONFIGURED",
                        "Sign-up needs email to confirm addresses, and email isn't set up on this server yet.", 503)
    user = await store.create_user({
        "id": f"u_{uuid.uuid4().hex[:20]}", "email": email, "name": name, "password_hash": hash_password(password),
        "is_admin": first, "email_verified_at": None if needs_email else utcnow(),
    })
    if user is None:
        # Don't reveal whether the address has an account: say the same as for a new one when email is required.
        if needs_email:
            existing = await store.get_user_by_email(email)
            if existing and not existing.get("email_verified_at"):
                await _send_link(existing, VERIFY, base_url)
            return {"id": "", "email": email, "name": name, "is_admin": False, "email_verified_at": None}, None
        raise AuthError("EMAIL_TAKEN", "An account with this email already exists. Sign in instead.", 409)
    if first:
        await _claim_local_data(user["id"])
    logger.info("Account created", extra={"user_id": user["id"], "admin": first})
    if needs_email:
        await _send_link(user, VERIFY, base_url)
        return user, None
    return user, await start_session(user["id"])


async def google_sign_in(sub: str, email: str, name: str) -> tuple[dict, str]:
    """Sign in with a Google account whose email Google has verified (services/google_auth.py checks that).

    1. An account already linked to this Google account (``google_sub``) signs in.
    2. Else an account with the same email gets linked: Google proved the person owns that address, which is
       what the emailed confirmation link proves for a password account. It counts as confirmed from now on.
    3. Else a new account, already confirmed, with no password (if sign-up is open, or it's the first account).
    """
    settings = get_settings()
    store = get_store()
    user = await store.get_user_by_google_sub(sub)
    if user is None:
        email = clean_email(email)
        user = await store.get_user_by_email(email)
        if user is not None:
            changes: dict[str, Any] = {"google_sub": sub}
            if not user.get("email_verified_at"):
                # Never confirmed: whoever chose that password may not own the address (someone can sign up with
                # another person's email and wait). The real owner just proved it through Google, so the
                # password and any sessions go; they can set a password later with "forgot password".
                changes.update(email_verified_at=utcnow(), password_hash="")
                await store.delete_user_sessions(user["id"])
            user = await store.update_user(user["id"], **changes) or user
            logger.info("Google account linked to an existing account", extra={"user_id": user["id"]})
        else:
            first = await store.count_users() == 0
            if not first and not settings.auth_signup_open:
                raise AuthError("SIGNUP_CLOSED", "New accounts are invite-only on this server.", 403)
            user = await store.create_user({
                "id": f"u_{uuid.uuid4().hex[:20]}", "email": email, "name": (name or "").strip()[:80],
                "password_hash": "", "is_admin": first, "email_verified_at": utcnow(), "google_sub": sub,
            })
            if user is None:  # the same email signed up a moment ago: link that one, on the same terms as above
                user = await store.get_user_by_email(email)
                if user is None:
                    raise AuthError("GOOGLE_FAILED", "Couldn't create the account. Try again.", 500)
                changes = {"google_sub": sub}
                if not user.get("email_verified_at"):
                    changes.update(email_verified_at=utcnow(), password_hash="")
                    await store.delete_user_sessions(user["id"])
                user = await store.update_user(user["id"], **changes) or user
            elif first:
                await _claim_local_data(user["id"])
            logger.info("Account created with Google", extra={"user_id": user["id"], "admin": first})
    return user, await start_session(user["id"])


async def sign_in(email: str, password: str) -> tuple[dict, str]:
    store = get_store()
    try:
        email = clean_email(email)
    except AuthError:
        _dummy_check(password or "")
        raise AuthError("INVALID_CREDENTIALS", "That email and password don't match.", 401) from None
    user = await store.get_user_by_email(email)
    if not user:
        _dummy_check(password or "")
        raise AuthError("INVALID_CREDENTIALS", "That email and password don't match.", 401)
    if not verify_password(password or "", user["password_hash"]):
        raise AuthError("INVALID_CREDENTIALS", "That email and password don't match.", 401)
    if _verification_required() and not user.get("email_verified_at"):
        raise AuthError("EMAIL_NOT_VERIFIED", "Confirm your email first. We can send the link again.", 403)
    return user, await start_session(user["id"])


async def resend_verification(email: str, base_url: str) -> None:
    try:
        email = clean_email(email)
    except AuthError:
        return
    user = await get_store().get_user_by_email(email)
    if user and not user.get("email_verified_at"):
        await _send_link(user, VERIFY, base_url)


async def verify_email(token: str) -> tuple[dict, str]:
    store = get_store()
    user_id = await store.consume_token(token_hash(token or ""), VERIFY)
    user = await store.get_user(user_id) if user_id else None
    if not user:
        raise AuthError("INVALID_TOKEN", "This link has expired or was already used. Sign in to get a new one.", 400)
    if not user.get("email_verified_at"):
        user = await store.update_user(user["id"], email_verified_at=utcnow()) or user
    return user, await start_session(user["id"])


async def request_password_reset(email: str, base_url: str) -> None:
    try:
        email = clean_email(email)
    except AuthError:
        return
    user = await get_store().get_user_by_email(email)
    if user:
        await _send_link(user, RESET, base_url)


async def reset_password(token: str, password: str) -> tuple[dict, str]:
    check_password(password)
    store = get_store()
    user_id = await store.consume_token(token_hash(token or ""), RESET)
    user = await store.get_user(user_id) if user_id else None
    if not user:
        raise AuthError("INVALID_TOKEN", "This reset link has expired or was already used. Ask for a new one.", 400)
    fields: dict[str, Any] = {"password_hash": hash_password(password)}
    if not user.get("email_verified_at"):
        fields["email_verified_at"] = utcnow()  # the link proved they own the address
    user = await store.update_user(user["id"], **fields) or user
    await store.delete_user_sessions(user["id"])  # sign out everywhere else
    return user, await start_session(user["id"])
