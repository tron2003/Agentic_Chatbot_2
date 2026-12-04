"""Accounts: sign-up, sign-in, email links, sessions, and that no user can reach another user's data."""

import os
import re

import pytest

from agentic_chatbot.services.auth import SESSION_COOKIE

PASSWORD = "correct horse battery"


@pytest.fixture
def mail(monkeypatch):
    """Every email the app sends, as (to, subject, text)."""
    from agentic_chatbot.services import auth

    sent: list[tuple[str, str, str]] = []

    async def fake_send(to, subject, text):
        sent.append((to, subject, text))

    monkeypatch.setattr(auth, "send_email", fake_send)
    return sent


@pytest.fixture
def accounts(monkeypatch, mail):
    from agentic_chatbot.core.settings import reset_caches

    if os.environ.get("TEST_PG_URI"):  # run the same tests on Postgres: TEST_PG_URI=postgresql://… pytest tests/test_accounts.py
        monkeypatch.setenv("DB_URI", os.environ["TEST_PG_URI"])
        from agentic_chatbot.core.settings import Settings

        # Passages stay in memory (the test database needn't have pgvector); everything else is in Postgres.
        monkeypatch.setattr(Settings, "effective_vector_db_uri", property(lambda self: None))
        _empty_postgres(os.environ["TEST_PG_URI"])
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_REQUIRE_EMAIL_VERIFICATION", "true")
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_MINUTE", "1000")
    reset_caches()
    yield
    reset_caches()


def _empty_postgres(uri: str) -> None:
    import psycopg

    from agentic_chatbot.core.settings import pg_conninfo

    with psycopg.connect(pg_conninfo(uri), autocommit=True) as conn:
        tables = [r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE tablename LIKE 'chatbot_%'")]
        if tables:
            conn.execute(f"TRUNCATE {', '.join(tables)} CASCADE")


def _link_token(mail, kind: str) -> str:
    text = mail[-1][2]
    return re.search(rf"/{kind}\?token=([\w-]+)", text).group(1)


def _session(client) -> str:
    return client.cookies.get(SESSION_COOKIE)


def _use(client, token: str | None) -> None:
    client.cookies.clear()
    if token:
        client.cookies.set(SESSION_COOKIE, token)


def _account(client, mail, email: str, name: str = "") -> str:
    """Sign up, confirm the email and return the session token."""
    _use(client, None)
    res = client.post("/api/auth/signup", json={"email": email, "password": PASSWORD, "name": name})
    assert res.status_code == 201 and res.json()["verification_required"] is True
    assert _session(client) is None, "no session before the address is confirmed"
    res = client.post("/api/auth/verify", json={"token": _link_token(mail, "verify")})
    assert res.status_code == 200, res.text
    return _session(client)


# ── sign-up, sign-in, links ──────────────────────────────────────────────────

def test_signed_out_requests_are_refused_but_probes_and_config_stay_open(accounts, client):
    assert client.get("/api/conversations").status_code == 401
    assert client.get("/api/meta").status_code == 401
    assert client.post("/api/chat/stream", json={"message": "hi"}).status_code == 401
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/health").status_code == 200
    cfg = client.get("/api/auth/config").json()
    assert cfg["accounts"] is True and cfg["signup_open"] is True and cfg["min_password"] == 12
    assert cfg["email_delivery"] == "log", "no SMTP_HOST in tests: links go to the log"


def test_signup_needs_the_email_link_then_signs_in(accounts, client, mail):
    res = client.post("/api/auth/signup", json={"email": "Ann@Example.com", "password": PASSWORD, "name": "Ann"})
    assert res.status_code == 201 and res.json() == {"user": None, "verification_required": True,
                                                   "email": "ann@example.com"}
    assert mail[-1][0] == "ann@example.com" and "Confirm your email" in mail[-1][1]

    blocked = client.post("/api/auth/login", json={"email": "ann@example.com", "password": PASSWORD})
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    token = _link_token(mail, "verify")
    res = client.post("/api/auth/verify", json={"token": token})
    assert res.status_code == 200 and res.json()["user"]["email_verified"] is True
    me = client.get("/api/auth/me").json()["user"]
    assert me["email"] == "ann@example.com" and me["name"] == "Ann" and me["is_admin"] is True, "first account is admin"
    assert client.post("/api/auth/verify", json={"token": token}).status_code == 400, "links work once"

    client.post("/api/auth/logout")
    assert client.get("/api/auth/me").status_code == 401
    res = client.post("/api/auth/login", json={"email": "ANN@example.com ", "password": PASSWORD})
    assert res.status_code == 200 and _session(client)


def test_cookie_is_httponly_and_lax(accounts, client, mail):
    client.post("/api/auth/signup", json={"email": "c@example.com", "password": PASSWORD})
    res = client.post("/api/auth/verify", json={"token": _link_token(mail, "verify")})
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie


def test_wrong_password_and_unknown_email_look_the_same(accounts, client, mail):
    _account(client, mail, "ann@example.com")
    _use(client, None)
    wrong = client.post("/api/auth/login", json={"email": "ann@example.com", "password": "not the password!"})
    unknown = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": PASSWORD})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json()["error"]["message"] == unknown.json()["error"]["message"]


def test_password_and_email_rules(accounts, client):
    short = client.post("/api/auth/signup", json={"email": "a@example.com", "password": "short"})
    assert short.status_code == 422 and "12 characters" in short.json()["error"]["message"]
    bad = client.post("/api/auth/signup", json={"email": "not-an-email", "password": PASSWORD})
    assert bad.status_code == 422


def test_signing_up_twice_doesnt_reveal_the_account(accounts, client, mail):
    _account(client, mail, "ann@example.com")
    _use(client, None)
    again = client.post("/api/auth/signup", json={"email": "ann@example.com", "password": PASSWORD})
    assert again.status_code == 201 and again.json()["verification_required"] is True


def test_forgot_and_reset_password_signs_out_other_sessions(accounts, client, mail):
    old_session = _account(client, mail, "ann@example.com")
    _use(client, None)
    assert client.post("/api/auth/forgot", json={"email": "nobody@example.com"}).status_code == 202
    n = len(mail)
    assert client.post("/api/auth/forgot", json={"email": "ann@example.com"}).status_code == 202
    assert len(mail) == n + 1 and "Reset your" in mail[-1][1]
    token = _link_token(mail, "reset")
    assert client.post("/api/auth/reset", json={"token": token, "password": "short"}).status_code == 422
    res = client.post("/api/auth/reset", json={"token": token, "password": "a brand new passphrase"})
    assert res.status_code == 200 and _session(client)
    _use(client, old_session)
    assert client.get("/api/auth/me").status_code == 401, "the old session ended"
    _use(client, None)
    assert client.post("/api/auth/login", json={"email": "ann@example.com", "password": PASSWORD}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "ann@example.com",
                                                "password": "a brand new passphrase"}).status_code == 200


def test_sign_in_attempts_are_rate_limited(accounts, client, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_MINUTE", "3")
    reset_caches()
    codes = [client.post("/api/auth/login", json={"email": "x@example.com", "password": PASSWORD}).status_code
             for _ in range(4)]
    assert codes == [401, 401, 401, 429]


def test_closed_signup_still_allows_the_first_account(accounts, client, mail, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("AUTH_SIGNUP_OPEN", "false")
    reset_caches()
    _account(client, mail, "admin@example.com")
    _use(client, None)
    res = client.post("/api/auth/signup", json={"email": "b@example.com", "password": PASSWORD})
    assert res.status_code == 403 and res.json()["error"]["code"] == "SIGNUP_CLOSED"


def test_first_account_takes_over_data_from_before_accounts(accounts, client, mail):
    import asyncio

    from agentic_chatbot.core.tenancy import LOCAL_USER, as_user
    from agentic_chatbot.services.store import get_store

    async def make():
        with as_user(LOCAL_USER):
            await get_store().create_conversation("c_before", "From before accounts")
    asyncio.run(make())
    _account(client, mail, "ann@example.com")
    assert [c["id"] for c in client.get("/api/conversations").json()] == ["c_before"]
    _account(client, mail, "bob@example.com")
    assert client.get("/api/conversations").json() == [], "only the first account gets it"


def test_cross_site_writes_are_refused(accounts, client, mail):
    _account(client, mail, "ann@example.com")
    evil = client.post("/api/projects", json={"name": "x"}, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    ok = client.post("/api/projects", json={"name": "x"}, headers={"Origin": "http://testserver"})
    assert ok.status_code == 201


def test_only_the_admin_changes_shared_settings(accounts, client, mail):
    admin = _account(client, mail, "admin@example.com")
    bob = _account(client, mail, "bob@example.com")
    _use(client, bob)
    assert client.get("/api/models").status_code == 200
    assert client.put("/api/models", json={"main": {"provider": "demo", "model": "demo"}}).status_code == 403
    assert client.delete("/api/connections/anything").status_code == 403
    assert client.get("/api/health/services").status_code == 403
    _use(client, admin)
    assert client.put("/api/models", json={"main": {"provider": "demo", "model": "demo"}}).status_code != 403


def test_api_keys_act_as_the_admin(accounts, client, mail, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("API_KEYS", "script-key")
    reset_caches()
    _account(client, mail, "admin@example.com")
    client.post("/api/projects", json={"name": "Admin's"})
    _use(client, None)
    res = client.get("/api/projects", headers={"Authorization": "Bearer script-key"})
    assert res.status_code == 200 and [p["name"] for p in res.json()] == ["Admin's"]


# ── isolation: user B can't reach anything of user A's ──────────────────────

def test_users_cannot_reach_each_others_data(accounts, client, mail, stream):
    a = _account(client, mail, "ann@example.com")
    b = _account(client, mail, "bob@example.com")

    _use(client, a)
    project = client.post("/api/projects", json={"name": "Ann's thesis"}).json()
    events = stream({"message": "hello from Ann", "project_id": project["id"]})
    conv_id = next(e for e in events if e["type"] == "meta")["conversation_id"]
    message_id = events[-1]["message"]["id"]
    doc = client.post("/api/documents", files=[("files", ("ann-notes.md", b"# Notes\n\nKestrel limit is 7 MB.", "text/markdown"))]
                      ).json()["results"][0]["document"]
    job = client.post("/api/documents/jobs", files=[("files", ("ann-2.md", b"# Two\n\nSecond file.", "text/markdown"))]
                      ).json()["jobs"][0]
    memory = client.post("/api/memory", json={"content": "Ann prefers tea"}).json()

    _use(client, b)
    # conversations
    assert client.get("/api/conversations").json() == []
    assert client.get(f"/api/conversations/{conv_id}").status_code == 404
    assert client.patch(f"/api/conversations/{conv_id}", json={"title": "mine now"}).status_code == 404
    assert client.get(f"/api/conversations/{conv_id}/export").status_code == 404
    assert client.get(f"/api/conversations/{conv_id}/messages/{message_id}/pdf").status_code == 404
    assert client.delete(f"/api/conversations/{conv_id}").status_code == 404
    taken = client.post("/api/chat/stream", json={"message": "let me in", "conversation_id": conv_id})
    assert taken.status_code == 404
    assert client.post("/api/chat/stream", json={"conversation_id": conv_id, "regenerate": True}).status_code == 404
    assert client.post("/api/chat/approve", json={"conversation_id": conv_id, "message_id": message_id,
                                                  "decisions": {}}).status_code == 404
    # projects
    assert client.get("/api/projects").json() == []
    assert client.get(f"/api/projects/{project['id']}").status_code == 404
    assert client.patch(f"/api/projects/{project['id']}", json={"name": "taken"}).status_code == 404
    assert client.delete(f"/api/projects/{project['id']}").status_code == 404
    assert client.post("/api/chat/stream", json={"message": "x", "project_id": project["id"]}).status_code == 404
    # documents, passages, jobs, search
    assert client.get("/api/documents").json() == []
    assert client.get(f"/api/documents/{doc['id']}/passages/0").status_code == 404
    assert client.delete(f"/api/documents/{doc['id']}").status_code == 404
    status = client.get("/api/documents/jobs", params={"ids": job["id"]}).json()["jobs"]
    assert status == [] or all(j.get("status") == "error" and j.get("name") != "ann-2.md" for j in status)
    found = client.post("/api/documents/search", json={"query": "Kestrel limit", "all_documents": True}).json()
    assert found["passages"] == []
    # memory
    assert all(m["content"] != "Ann prefers tea" for m in client.get("/api/memory").json()["items"])
    assert client.delete(f"/api/memory/{memory['id']}").status_code == 404
    # bulk deletes only touch your own
    client.delete("/api/conversations", params={"confirm": True})
    client.delete("/api/documents", params={"confirm": True})

    _use(client, a)
    convs = client.get("/api/conversations").json()
    assert [c["id"] for c in convs] == [conv_id] and convs[0]["title"] != "mine now"
    assert [d["id"] for d in client.get("/api/documents").json() if d["id"] == doc["id"]] == [doc["id"]]
    assert any(m["content"] == "Ann prefers tea" for m in client.get("/api/memory").json()["items"])
    assert client.get(f"/api/documents/{doc['id']}/passages/0").status_code == 200
