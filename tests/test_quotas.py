"""Per-user daily limits: messages, tokens, uploads, documents and storage (services/quotas.py)."""

import re

import pytest

from agentic_chatbot.services.auth import SESSION_COOKIE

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
def quotas_on(monkeypatch, mail):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_MINUTE", "1000")
    monkeypatch.setenv("QUOTA_MESSAGES_PER_DAY", "2")
    monkeypatch.setenv("QUOTA_TOKENS_PER_DAY", "0")
    monkeypatch.setenv("QUOTA_UPLOAD_MB_PER_DAY", "1")
    monkeypatch.setenv("QUOTA_MAX_DOCUMENTS", "2")
    monkeypatch.setenv("QUOTA_STORAGE_MB", "0")
    reset_caches()
    yield
    reset_caches()


def _use(client, token):
    client.cookies.clear()
    if token:
        client.cookies.set(SESSION_COOKIE, token)


def _account(client, mail, email):
    _use(client, None)
    assert client.post("/api/auth/signup", json={"email": email, "password": PASSWORD}).status_code == 201
    token = re.search(r"/verify\?token=([\w-]+)", mail[-1][2]).group(1)
    assert client.post("/api/auth/verify", json={"token": token}).status_code == 200
    return client.cookies.get(SESSION_COOKIE)


def _md(name: str, size: int = 0) -> tuple:
    body = b"# Notes\n\nSome text about Kestrel.\n" + b"x" * size
    return ("files", (name, body, "text/markdown"))


def test_messages_per_day_and_usage(quotas_on, client, mail, stream):
    _account(client, mail, "admin@example.com")      # first account: admin, exempt
    bob = _account(client, mail, "bob@example.com")
    _use(client, bob)

    stream({"message": "hello"})
    stream({"message": "hello again"})
    res = client.post("/api/chat/stream", json={"message": "one more"})
    assert res.status_code == 429
    assert "today's 2 messages" in res.json()["error"]["message"]
    assert int(res.headers["Retry-After"]) > 0

    usage = client.get("/api/usage").json()
    assert usage["limited"] is True
    assert usage["messages"] == {"used": 2, "limit": 2}
    assert usage["tokens"]["used"] > 0, "every model call of a turn is counted"
    assert usage["tokens"]["limit"] is None, "0 means no limit"


def test_admin_is_exempt_unless_configured(quotas_on, client, mail, stream, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    _account(client, mail, "admin@example.com")
    for i in range(3):
        stream({"message": f"admin message {i}"})
    usage = client.get("/api/usage").json()
    assert usage["limited"] is False
    assert usage["messages"] == {"used": 3, "limit": 2}, "the limits others have are shown, not enforced"

    monkeypatch.setenv("QUOTA_EXEMPT_ADMIN", "false")
    reset_caches()
    assert client.post("/api/chat/stream", json={"message": "now limited"}).status_code == 429


def test_limits_are_per_user(quotas_on, client, mail, stream):
    _account(client, mail, "admin@example.com")
    bob = _account(client, mail, "bob@example.com")
    cat = _account(client, mail, "cat@example.com")
    _use(client, bob)
    stream({"message": "1"})
    stream({"message": "2"})
    _use(client, cat)
    stream({"message": "cat still can"})


def test_token_limit(quotas_on, client, mail, stream, monkeypatch):
    from agentic_chatbot.core.settings import reset_caches

    monkeypatch.setenv("QUOTA_MESSAGES_PER_DAY", "0")
    monkeypatch.setenv("QUOTA_TOKENS_PER_DAY", "1")
    reset_caches()
    _account(client, mail, "admin@example.com")
    _use(client, _account(client, mail, "bob@example.com"))
    stream({"message": "this turn may finish over the limit"})
    res = client.post("/api/chat/stream", json={"message": "but the next is refused"})
    assert res.status_code == 429 and "tokens" in res.json()["error"]["message"]


def test_document_count_and_daily_upload_size(quotas_on, client, mail):
    _account(client, mail, "admin@example.com")
    _use(client, _account(client, mail, "bob@example.com"))

    res = client.post("/api/documents", files=[_md("a.md"), _md("b.md"), _md("c.md")]).json()
    statuses = [r["status"] for r in res["results"]]
    assert statuses == ["ok", "ok", "error"]
    assert "limit of 2 documents" in res["results"][2]["error"]

    full = client.post("/api/documents", files=[_md("d.md")])
    assert full.status_code == 429 and "2 documents" in full.json()["error"]["message"]

    client.delete("/api/documents", params={"confirm": True})
    big = client.post("/api/documents/jobs", files=[_md("big.md", 2 * 1024 * 1024)]).json()["jobs"][0]
    assert big["status"] == "error" and "MB left" in big["error"]

    usage = client.get("/api/usage").json()
    assert usage["documents"] == {"used": 0, "limit": 2}
    assert usage["upload_mb"]["limit"] == 1


def test_no_limits_without_accounts(client, stream):
    for i in range(3):
        stream({"message": f"local {i}"})
    usage = client.get("/api/usage").json()
    assert usage["limited"] is False and usage["messages"] == {"used": 3, "limit": None}


def test_usage_counter_prefers_reported_usage():
    import asyncio
    import uuid

    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    from agentic_chatbot.services.quotas import UsageCounter

    async def run():
        counter = UsageCounter()
        rid = uuid.uuid4()
        await counter.on_chat_model_start({}, [[HumanMessage("x" * 400)]], run_id=rid)
        msg = AIMessage("ok", usage_metadata={"input_tokens": 90, "output_tokens": 10, "total_tokens": 100})
        await counter.on_llm_end(LLMResult(generations=[[ChatGeneration(message=msg)]]), run_id=rid)
        rid2 = uuid.uuid4()
        await counter.on_chat_model_start({}, [[HumanMessage("y" * 400)]], run_id=rid2)
        await counter.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage("z" * 4))]]), run_id=rid2)
        return counter.tokens

    assert asyncio.run(run()) == 100 + 101  # reported, then estimated at ~4 characters per token
