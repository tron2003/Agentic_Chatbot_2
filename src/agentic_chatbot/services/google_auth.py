"""
Sign in with Google: OpenID Connect, authorization code flow with PKCE, all on the server.

    /api/auth/google/start ─▶ Google's consent page ─▶ /api/auth/google/callback ─▶ session cookie, back to the app

Off until GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set (a Google Cloud "OAuth client ID" of type Web
application, with ``<site>/api/auth/google/callback`` as an authorised redirect URI).

What is checked, and why:

* **state** (random, in a short-lived httpOnly cookie and in the URL): the callback belongs to a sign-in this
  browser started, so nobody can log a victim into the attacker's account (login CSRF).
* **PKCE** (code_verifier in the cookie, its SHA-256 sent to Google): a stolen authorization code is useless
  without the verifier.
* **nonce** (in the cookie and in Google's ID token): the token was minted for this sign-in, not replayed.
* The ID token's **issuer, audience, expiry** and **email_verified**. Its signature isn't checked against
  Google's keys: it comes straight from Google's token endpoint over TLS, authenticated with our client secret,
  which OpenID Connect Core (3.1.3.7) allows in place of a signature check.
* The flow cookie is signed (HMAC), lives 10 minutes, is scoped to /api/auth/google and is deleted on use.

Account rules (services/auth.py ``google_sign_in``): an account already linked to this Google user signs in;
else an account with the same, Google-verified email gets linked; else a new account is made (if sign-up is
open), already verified. Google-only accounts have no password; they confirm account changes with their email.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

from agentic_chatbot.core.settings import get_settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
FLOW_COOKIE = "reittia_google_flow"
FLOW_PATH = "/api/auth/google"
FLOW_SECONDS = 600
CALLBACK_PATH = "/api/auth/google/callback"

_process_key = secrets.token_bytes(32)  # used when USER_KEYS_SECRET isn't set (a restart ends open sign-ins)


class GoogleAuthError(Exception):
    """``code`` is what /signin?google_error=… shows: cancelled, expired, unverified, signup_closed, failed."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass
class Flow:
    state: str
    nonce: str
    verifier: str
    next: str
    expires: float


def google_enabled() -> bool:
    s = get_settings()
    return bool(s.accounts_enabled and s.google_client_id and s.google_client_secret)


def safe_next(value: str | None) -> str:
    """Only a path on this site: "/x" yes; "//evil.example", "https://…" and backslash tricks no."""
    value = (value or "/").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500:
        return "/"
    return value


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _key() -> bytes:
    secret = get_settings().user_keys_secret
    return hashlib.sha256(b"google-flow\0" + secret.encode()).digest() if secret else _process_key


def _seal(flow: Flow) -> str:
    body = _b64(json.dumps(flow.__dict__, separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest())}"


def _open(cookie: str | None) -> Flow:
    try:
        body, mac = (cookie or "").split(".", 1)
        if not hmac.compare_digest(_unb64(mac), hmac.new(_key(), body.encode(), hashlib.sha256).digest()):
            raise ValueError("bad signature")
        flow = Flow(**json.loads(_unb64(body)))
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise GoogleAuthError("expired", f"flow cookie: {exc}") from None
    if flow.expires < time.time():
        raise GoogleAuthError("expired", "flow cookie too old")
    return flow


def start(redirect_uri: str, next_path: str | None) -> tuple[str, str]:
    """(Google's consent URL to redirect to, the flow cookie to set)."""
    s = get_settings()
    flow = Flow(state=secrets.token_urlsafe(24), nonce=secrets.token_urlsafe(24),
                verifier=secrets.token_urlsafe(48), next=safe_next(next_path), expires=time.time() + FLOW_SECONDS)
    challenge = _b64(hashlib.sha256(flow.verifier.encode()).digest())
    query = urlencode({
        "client_id": s.google_client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid email profile", "state": flow.state, "nonce": flow.nonce,
        "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account",
    })
    return f"{AUTH_URL}?{query}", _seal(flow)


def check_callback(cookie: str | None, state: str | None, error: str | None) -> Flow:
    if error:
        raise GoogleAuthError("cancelled" if error == "access_denied" else "failed", f"google said {error}")
    flow = _open(cookie)
    if not state or not hmac.compare_digest(state, flow.state):
        raise GoogleAuthError("expired", "state doesn't match")
    return flow


def claims_from_id_token(id_token: str, nonce: str, now: float | None = None) -> dict:
    """The ID token's claims, after the checks in the module docstring (not the signature: see there)."""
    s = get_settings()
    try:
        claims = json.loads(_unb64(id_token.split(".")[1]))
    except (IndexError, ValueError, json.JSONDecodeError):
        raise GoogleAuthError("failed", "unreadable id_token") from None
    now = time.time() if now is None else now
    aud = claims.get("aud")
    if claims.get("iss") not in ISSUERS:
        raise GoogleAuthError("failed", "wrong issuer")
    if aud != s.google_client_id and not (isinstance(aud, list) and s.google_client_id in aud):
        raise GoogleAuthError("failed", "wrong audience")
    if float(claims.get("exp") or 0) < now - 60:
        raise GoogleAuthError("expired", "id_token expired")
    if not claims.get("nonce") or not hmac.compare_digest(str(claims["nonce"]), nonce):
        raise GoogleAuthError("failed", "nonce doesn't match")
    if not claims.get("sub") or not claims.get("email"):
        raise GoogleAuthError("failed", "no subject or email")
    if claims.get("email_verified") not in (True, "true"):
        raise GoogleAuthError("unverified", "email not verified by Google")
    return claims


async def exchange(code: str, flow: Flow, redirect_uri: str) -> dict:
    """Trade the authorization code for tokens at Google; returns the checked ID-token claims."""
    import httpx

    s = get_settings()
    data = {"code": code, "client_id": s.google_client_id, "client_secret": s.google_client_secret,
            "redirect_uri": redirect_uri, "grant_type": "authorization_code", "code_verifier": flow.verifier}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(TOKEN_URL, data=data, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise GoogleAuthError("failed", f"token endpoint unreachable: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise GoogleAuthError("failed", f"token endpoint said {response.status_code}")
    id_token = (response.json() or {}).get("id_token")
    if not id_token:
        raise GoogleAuthError("failed", "no id_token")
    return claims_from_id_token(id_token, flow.nonce)
