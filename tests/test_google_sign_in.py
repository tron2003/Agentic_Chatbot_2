"""Sign in with Google (services/google_auth.py, auth.google_sign_in, /api/auth/google/*). No network: Google's
token endpoint is replaced by a function that returns an ID token's claims."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

from agentic_chatbot.services import google_auth
from agentic_chatbot.services.auth import SESSION_COOKIE

CLIENT_ID = "123-test.apps.googleusercontent.com"
PASSWORD = "correct horse battery"


@pytest.fixture
def mail(monkeypatch):
    from agentic_chatbot.services import auth

    sent: list[tuple[str, str, str]] = []

    async def fake_send(to, subject, text):
        sent.append((to, subject, text))

    monkeypatch.setattr(auth, "send_email", fake_send)
    return sent


@pytest.fixture
def google(monkeypatch, mail):
    import os

    from agentic_chatbot.core.settings import reset_caches

    if os.environ.get("TEST_PG_URI"):  # the same tests on Postgres, like tests/test_accounts.py
        import psycopg

        from agentic_chatbot.core import migrate
        from agentic_chatbot.core.settings import Settings, pg_conninfo

        uri = os.environ["TEST_PG_URI"]
        migrate.upgrade(uri)  # Google sign-in needs migration 0003's column
        monkeypatch.setenv("DB_URI", uri)
        monkeypatch.setattr(Settings, "effective_vector_db_uri", property(lambda self: None))
        with psycopg.connect(pg_conninfo(uri), autocommit=True) as conn:
            tables = [r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE tablename LIKE 'chatbot_%'")]
            if tables:
                conn.execute(f"TRUNCATE {', '.join(tables)} CASCADE")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_REQUIRE_EMAIL_VERIFICATION", "true")
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_MINUTE", "1000")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    reset_caches()
    yield
    reset_caches()


def _id_token(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.signature"


def _claims(nonce: str, **over) -> dict:
    base = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "exp": time.time() + 600, "nonce": nonce,
            "sub": "google-sub-1", "email": "ann@example.com", "email_verified": True, "name": "Ann"}
    return {**base, **over}


def _sign_in_with_google(client, monkeypatch, *, sub="google-sub-1", email="ann@example.com", next_path="/",
                         **claim_overrides):
    """Run start -> (Google) -> callback; returns the callback's response (redirects not followed)."""
    start = client.get(f"/api/auth/google/start?next={next_path}", follow_redirects=False)
    assert start.status_code == 303
    params = parse_qs(urlparse(start.headers["location"]).query)

    async def fake_exchange(code, flow, redirect_uri):
        assert code == "the-code" and redirect_uri.endswith("/api/auth/google/callback")
        claims = _claims(params["nonce"][0], sub=sub, email=email, **claim_overrides)
        return google_auth.claims_from_id_token(_id_token(claims), flow.nonce)

    monkeypatch.setattr(google_auth, "exchange", fake_exchange)
    return client.get(f"/api/auth/google/callback?code=the-code&state={params['state'][0]}", follow_redirects=False)


# ── the flow ──────────────────────────────────────────────────────────────

def test_off_until_both_keys_are_set(client):
    assert client.get("/api/auth/config").json()["google"] is False
    assert client.get("/api/auth/google/start", follow_redirects=False).status_code == 404


def test_start_sends_the_browser_to_google_with_pkce_state_and_nonce(google, client):
    assert client.get("/api/auth/config").json()["google"] is True
    res = client.get("/api/auth/google/start?next=/", follow_redirects=False)
    url = urlparse(res.headers["location"])
    q = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == google_auth.AUTH_URL
    assert q["client_id"] == [CLIENT_ID] and q["response_type"] == ["code"]
    assert q["code_challenge_method"] == ["S256"] and len(q["code_challenge"][0]) == 43
    assert q["state"][0] and q["nonce"][0] and q["scope"] == ["openid email profile"]
    cookie = res.headers["set-cookie"]
    assert google_auth.FLOW_COOKIE in cookie and "HttpOnly" in cookie and "Path=/api/auth/google" in cookie
    assert "samesite=lax" in cookie.lower()


def test_new_google_user_gets_a_confirmed_account_without_a_password(google, client, monkeypatch):
    res = _sign_in_with_google(client, monkeypatch, next_path="/%23/c/abc")
    assert res.status_code == 303 and res.headers["location"] == "/#/c/abc"
    assert client.cookies.get(SESSION_COOKIE)
    me = client.get("/api/auth/me").json()["user"]
    assert me["email"] == "ann@example.com" and me["is_admin"] is True, "first account is the admin"
    assert me["email_verified"] is True and me["has_password"] is False and me["google"] is True
    # Signing in again finds the same account by Google's id, even if the email at Google changed.
    client.cookies.clear()
    _sign_in_with_google(client, monkeypatch, email="ann.new@example.com")
    assert client.get("/api/auth/me").json()["user"]["id"] == me["id"]
    # No password: password sign-in never works for it.
    assert client.post("/api/auth/login", json={"email": "ann@example.com", "password": ""}).status_code in (401, 422)


def test_wrong_state_or_a_missing_cookie_is_refused(google, client, monkeypatch):
    client.get("/api/auth/google/start", follow_redirects=False)
    res = client.get("/api/auth/google/callback?code=x&state=not-the-state", follow_redirects=False)
    assert res.headers["location"] == "/signin?google_error=expired"
    client.cookies.clear()
    res = client.get("/api/auth/google/callback?code=x&state=anything", follow_redirects=False)
    assert res.headers["location"] == "/signin?google_error=expired"
    assert not client.cookies.get(SESSION_COOKIE)


def test_cancelled_at_google(google, client):
    client.get("/api/auth/google/start", follow_redirects=False)
    res = client.get("/api/auth/google/callback?error=access_denied", follow_redirects=False)
    assert res.headers["location"] == "/signin?google_error=cancelled"


def test_unverified_google_email_is_refused(google, client, monkeypatch):
    res = _sign_in_with_google(client, monkeypatch, email_verified=False)
    assert res.headers["location"] == "/signin?google_error=unverified"
    assert not client.cookies.get(SESSION_COOKIE)


def test_links_to_a_confirmed_password_account_and_keeps_its_password(google, client, monkeypatch, mail):
    client.post("/api/auth/signup", json={"email": "ann@example.com", "password": PASSWORD, "name": "Ann"})
    token = __import__("re").search(r"/verify\?token=([\w-]+)", mail[-1][2]).group(1)
    first_id = client.post("/api/auth/verify", json={"token": token}).json()["user"]["id"]
    client.cookies.clear()
    _sign_in_with_google(client, monkeypatch)
    assert client.get("/api/auth/me").json()["user"]["id"] == first_id
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"email": "ann@example.com", "password": PASSWORD}).status_code == 200


def test_an_unconfirmed_squatter_loses_the_account_to_the_real_owner(google, client, monkeypatch):
    # Someone signs up with Ann's address and never confirms it (they can't: it's not their inbox).
    client.post("/api/auth/signup", json={"email": "ann@example.com", "password": PASSWORD})
    client.cookies.clear()
    _sign_in_with_google(client, monkeypatch)  # Ann, through Google
    assert client.get("/api/auth/me").json()["user"]["has_password"] is False, "the squatter's password is gone"
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"email": "ann@example.com", "password": PASSWORD}).status_code == 401


def test_closed_sign_up_still_lets_the_first_account_in(google, client, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("AUTH_SIGNUP_OPEN", "false")
    reset_caches()
    assert _sign_in_with_google(client, monkeypatch).status_code == 303
    client.cookies.clear()
    res = _sign_in_with_google(client, monkeypatch, sub="google-sub-2", email="bob@example.com")
    assert res.headers["location"] == "/signin?google_error=signup_closed"


def test_google_only_accounts_confirm_changes_with_their_email(google, client, monkeypatch):
    from agentic_chatbot.exception.exception import CustomException
    from agentic_chatbot.services import account
    from agentic_chatbot.services.store import get_store

    _sign_in_with_google(client, monkeypatch)
    user = asyncio.run(get_store().get_user_by_email("ann@example.com"))
    asyncio.run(account._check_password(user, "ANN@example.com "))
    with pytest.raises(CustomException):
        asyncio.run(account._check_password(user, ""))


# ── the ID token and the flow cookie ───────────────────────────────────────

@pytest.mark.parametrize("change, code", [
    ({"aud": "someone-else"}, "failed"),
    ({"iss": "https://evil.example"}, "failed"),
    ({"nonce": "other"}, "failed"),
    ({"exp": time.time() - 3600}, "expired"),
    ({"email_verified": False}, "unverified"),
    ({"sub": ""}, "failed"),
])
def test_id_token_checks(google, change, code):
    with pytest.raises(google_auth.GoogleAuthError) as err:
        google_auth.claims_from_id_token(_id_token({**_claims("n1"), **change}), "n1")
    assert err.value.code == code
    assert google_auth.claims_from_id_token(_id_token(_claims("n1")), "n1")["sub"] == "google-sub-1"


def test_flow_cookie_is_signed_and_expires(google, monkeypatch):
    _, cookie = google_auth.start("http://testserver/api/auth/google/callback", "/")
    body, mac = cookie.split(".")
    flow = json.loads(base64.urlsafe_b64decode(body + "=="))
    assert google_auth.check_callback(cookie, flow["state"], None).verifier == flow["verifier"]
    tampered = base64.urlsafe_b64encode(json.dumps({**flow, "next": "//evil"}).encode()).rstrip(b"=").decode()
    with pytest.raises(google_auth.GoogleAuthError):
        google_auth.check_callback(f"{tampered}.{mac}", flow["state"], None)
    monkeypatch.setattr(google_auth.time, "time", lambda: flow["expires"] + 1)
    with pytest.raises(google_auth.GoogleAuthError):
        google_auth.check_callback(cookie, flow["state"], None)


@pytest.mark.parametrize("value, expected", [
    ("/", "/"), ("/#/c/abc", "/#/c/abc"), ("//evil.example", "/"), ("https://evil.example", "/"),
    ("/\\evil.example", "/"), ("", "/"), (None, "/"),
])
def test_only_paths_on_this_site_come_back(value, expected):
    assert google_auth.safe_next(value) == expected
