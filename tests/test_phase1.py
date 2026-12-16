# ruff: noqa: F811 - the accounts and mail fixtures are imported from test_accounts
"""Phase 1: the model fallback chain (breakers, budget, timeouts, streaming), users' own API keys,
account self-service (password, export, delete) and email over Brevo's HTTP API."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field

from agentic_chatbot.components import resilient_llm
from agentic_chatbot.components.resilient_llm import Candidate, CircuitBreakers, FallbackChatModel, classify
from agentic_chatbot.core.settings import reset_caches
from agentic_chatbot.exception.exception import ModelsBusyError, ModelStreamInterrupted
from tests.test_accounts import PASSWORD, _account, _use, accounts, mail  # noqa: F401 - fixtures

# ── fakes ────────────────────────────────────────────────────────────────────


class HTTPErr(Exception):
    """Looks like an openai/httpx error: status_code, and a response with headers."""

    def __init__(self, status: int, text: str = "error", retry_after: int | None = None):
        super().__init__(f"{status} {text}")
        self.status_code = status
        self.response = SimpleNamespace(status_code=status,
                                        headers={"retry-after": str(retry_after)} if retry_after else {})


class Fake(BaseChatModel):
    reply: str = "ok"
    errors: list = Field(default_factory=list)  # raised on the next calls, one each, then it answers
    calls: int = 0
    fail_after_chunks: int | None = None
    first_token_delay: float = 0.0
    tools: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise NotImplementedError

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.first_token_delay:
            await asyncio.sleep(self.first_token_delay)
        if self.errors:
            raise self.errors.pop(0)
        for i, word in enumerate(self.reply.split()):
            if self.fail_after_chunks is not None and i >= self.fail_after_chunks:
                raise HTTPErr(503, "upstream died")
            yield ChatGenerationChunk(message=AIMessageChunk(content=word + " "))

    def bind_tools(self, tools, **kwargs):
        return self.model_copy(update={"tools": list(tools)})


GROQ_TODAY = ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
REAL_AVAILABLE_MODELS = __import__("agentic_chatbot.services.user_keys", fromlist=["x"]).available_models


def chain(*models: Fake, own: bool = False) -> FallbackChatModel:
    return FallbackChatModel(candidates=[Candidate(f"p{i + 1}", f"m{i + 1}", m, shared=not own)
                                         for i, m in enumerate(models)], own_keys=own)


@pytest.fixture(autouse=True)
def _clean_chain_state(monkeypatch):
    resilient_llm.breakers.reset()
    resilient_llm.budget.reset()
    monkeypatch.setenv("LLM_DAILY_LIMITS", "")
    monkeypatch.setenv("LLM_FALLBACK_ROUNDS", "1")

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(resilient_llm, "_backoff", no_wait)  # skip the backoff between rounds

    from agentic_chatbot.services import user_keys

    async def listed(provider, api_key):  # what a free Groq key listed on 8 Dec; no network in tests
        return list(GROQ_TODAY)

    monkeypatch.setattr(user_keys, "available_models", listed)
    reset_caches()
    yield
    resilient_llm.breakers.reset()
    resilient_llm.budget.reset()


def _stream_text(model, prompt="hi") -> tuple[str, BaseException | None]:
    async def run():
        text, error = "", None
        try:
            async for chunk in model.astream(prompt):
                text += chunk.content
        except Exception as exc:  # noqa: BLE001
            error = exc
        return text, error

    return asyncio.run(run())


# ── classifying failures ─────────────────────────────────────────────────────

def test_failures_are_classified_by_status_and_type():
    assert classify(HTTPErr(429, retry_after=12)) == ("rate_limit", 12.0)
    assert classify(HTTPErr(401))[0] == "auth"
    assert classify(HTTPErr(404, "model not found"))[0] == "missing_model"
    assert classify(HTTPErr(503))[0] == "unavailable"
    assert classify(HTTPErr(400, "context too long"))[0] == "bad_request"
    assert classify(TimeoutError())[0] == "timeout"
    assert classify(ConnectionError("refused"))[0] == "unavailable"


# ── circuit breaker ──────────────────────────────────────────────────────────

def test_breaker_opens_after_three_errors_doubles_and_half_opens():
    now = [0.0]
    b = CircuitBreakers(clock=lambda: now[0])
    b.failure("groq", "unavailable")
    b.failure("groq", "unavailable")
    assert b.wait_seconds("groq") == 0, "two errors: still closed"
    b.failure("groq", "unavailable")
    assert b.wait_seconds("groq") == 30
    now[0] = 31
    assert b.wait_seconds("groq") == 0, "half-open after the cooldown: one call may try"
    for _ in range(3):
        b.failure("groq", "timeout")
    assert b.wait_seconds("groq") == 60, "failing again doubles the cooldown"
    b.success("groq")
    assert b.wait_seconds("groq") == 0


def test_rate_limit_uses_retry_after_and_bad_keys_wait_longer():
    b = CircuitBreakers(clock=lambda: 0.0)
    b.failure("a", "rate_limit", 42)
    b.failure("b", "auth")
    b.failure("c", "bad_request")
    assert b.wait_seconds("a") == 42 and b.wait_seconds("b") == 600 and b.wait_seconds("c") == 0


# ── the chain ────────────────────────────────────────────────────────────────

def test_rate_limited_provider_hands_over_and_is_skipped_while_cooling():
    first, second = Fake(errors=[HTTPErr(429, retry_after=30)]), Fake(reply="from two")
    model = chain(first, second)
    msg = asyncio.run(model.ainvoke("hi"))
    assert msg.content == "from two"
    assert msg.response_metadata["served_by"] == "p2:m2" and msg.response_metadata["fallback_from"] == ["p1"]
    assert resilient_llm.breakers.wait_seconds("p1:m1") > 25

    asyncio.run(model.ainvoke("again"))
    assert first.calls == 1, "a cooling provider isn't asked again"
    assert second.calls == 2


def test_request_errors_are_reported_as_they_are_not_as_busy():
    model = chain(Fake(errors=[HTTPErr(400, "context too long")]), Fake(errors=[HTTPErr(400, "context too long")]))
    with pytest.raises(HTTPErr):
        asyncio.run(model.ainvoke("a very long chat"))
    assert resilient_llm.breakers.wait_seconds("p1:m1") == 0, "the request was the problem, not the provider"


def test_everything_busy_says_when_to_try_again():
    model = chain(Fake(errors=[HTTPErr(429, retry_after=30)]), Fake(errors=[HTTPErr(429, retry_after=90)]))
    with pytest.raises(ModelsBusyError) as err:
        asyncio.run(model.ainvoke("hi"))
    assert 25 <= err.value.retry_after <= 30
    assert "own API key" in err.value.public_message


def test_own_keys_get_their_own_busy_message():
    with pytest.raises(ModelsBusyError) as err:
        asyncio.run(chain(Fake(errors=[HTTPErr(401)]), own=True).ainvoke("hi"))
    assert "rejected your API key" in err.value.public_message, "the real reason, not a vague 'busy'"


def test_temporary_failures_are_retried_with_backoff(monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_ROUNDS", "2")
    reset_caches()
    only = Fake(errors=[HTTPErr(503)], reply="second try")
    assert asyncio.run(chain(only).ainvoke("hi")).content == "second try"
    assert only.calls == 2


def test_daily_budget_skips_a_provider_and_is_shared_through_the_store(monkeypatch):
    from agentic_chatbot.services.store import get_store

    monkeypatch.setenv("LLM_DAILY_LIMITS", "p1=1")
    reset_caches()
    first, second = Fake(reply="one"), Fake(reply="two")
    model = chain(first, second)
    assert asyncio.run(model.ainvoke("a")).content == "one"
    assert asyncio.run(model.ainvoke("b")).content == "two", "p1's budget for today is used"
    assert first.calls == 1
    usage = asyncio.run(get_store().get_usage("provider:p1", datetime.now(UTC).date()))
    assert usage["messages"] == 1
    # Users' own keys never count against the shared budget.
    own = chain(Fake(reply="mine"), own=True)
    assert asyncio.run(own.ainvoke("c")).content == "mine"


def test_used_up_budget_everywhere_says_it_resets_at_midnight(monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMITS", "p1=1")
    reset_caches()
    model = chain(Fake())
    asyncio.run(model.ainvoke("a"))
    with pytest.raises(ModelsBusyError) as err:
        asyncio.run(model.ainvoke("b"))
    assert "midnight UTC" in err.value.public_message and err.value.retry_after >= 60


def test_stream_moves_on_when_a_provider_fails_before_its_first_token():
    text, error = _stream_text(chain(Fake(errors=[HTTPErr(500)]), Fake(reply="a b c")))
    assert error is None and text == "a b c "


def test_stream_that_fails_midway_keeps_what_was_written():
    second = Fake(reply="never")
    text, error = _stream_text(chain(Fake(reply="one two three", fail_after_chunks=1), second))
    assert text == "one " and isinstance(error, ModelStreamInterrupted)
    assert second.calls == 0, "switching mid-answer would repeat text"


def test_silent_provider_times_out_and_the_next_one_answers(monkeypatch):
    monkeypatch.setenv("LLM_FIRST_TOKEN_TIMEOUT_SECONDS", "1")
    reset_caches()
    text, error = _stream_text(chain(Fake(first_token_delay=3, reply="late"), Fake(reply="on time")))
    assert error is None and text == "on time "


class Thinker(Fake):
    """Streams hidden reasoning first (an empty chunk carrying reasoning, then a <think> block), one piece
    every ``gap`` seconds, then the answer."""

    reasoning_chunks: int = 3
    gap: float = 0.0

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"reasoning_content": "hm"}))
        yield ChatGenerationChunk(message=AIMessageChunk(content="<thi"))
        yield ChatGenerationChunk(message=AIMessageChunk(content="nk>"))
        for _ in range(self.reasoning_chunks):
            if self.gap:
                await asyncio.sleep(self.gap)
            yield ChatGenerationChunk(message=AIMessageChunk(content="still thinking "))
        yield ChatGenerationChunk(message=AIMessageChunk(content="</think>"))
        for word in self.reply.split():
            yield ChatGenerationChunk(message=AIMessageChunk(content=word + " "))


def test_hidden_reasoning_doesnt_stop_the_first_token_timer(monkeypatch):
    # 16 Dec: a free model sent reasoning at once and its first word after 80 s; the old timer stopped at the
    # first chunk, so the chain waited it out. Now only visible text counts, and the next provider answers.
    monkeypatch.setenv("LLM_FIRST_TOKEN_TIMEOUT_SECONDS", "1")
    reset_caches()
    slow = Thinker(reply="late", reasoning_chunks=5, gap=0.5)
    text, error = _stream_text(chain(slow, Fake(reply="on time")))
    assert error is None and text == "on time "


def test_reasoning_within_the_timer_is_kept_in_order(monkeypatch):
    monkeypatch.setenv("LLM_FIRST_TOKEN_TIMEOUT_SECONDS", "5")
    reset_caches()
    second = Fake(reply="never")
    text, error = _stream_text(chain(Thinker(reply="the answer"), second))
    assert error is None and second.calls == 0
    assert text.endswith("</think>the answer ") and text.startswith("<think>")


def test_first_visible_counts_a_tool_call_as_visible():
    async def run():
        async def stream():
            yield AIMessageChunk(content="", tool_call_chunks=[{"name": "web_search", "args": "{", "id": "1",
                                                                "index": 0}])
            yield AIMessageChunk(content="never read")

        held, more = await resilient_llm._first_visible(stream(), 1.0)
        return held, more

    held, more = asyncio.run(run())
    assert len(held) == 1 and more


def test_first_token_timeout_default_is_15_seconds(monkeypatch):
    monkeypatch.delenv("LLM_FIRST_TOKEN_TIMEOUT_SECONDS", raising=False)
    reset_caches()
    from agentic_chatbot.core.settings import get_settings

    assert get_settings().llm_first_token_timeout_seconds == 15.0


def test_bind_tools_binds_every_candidate():
    bound = chain(Fake(), Fake()).bind_tools(["a_tool"])
    assert isinstance(bound, FallbackChatModel)
    assert all(c.runnable.tools == ["a_tool"] for c in bound.candidates)


def test_streaming_through_the_chain_reaches_callbacks():
    """LangGraph streams tokens through callbacks: the chain must emit them like any chat model."""
    from langchain_core.callbacks import AsyncCallbackHandler

    class Tokens(AsyncCallbackHandler):
        def __init__(self):
            self.seen = []

        async def on_llm_new_token(self, token, **kwargs):
            self.seen.append(token)

    handler = Tokens()

    async def run():
        async for _ in chain(Fake(reply="x y")).astream("hi", config={"callbacks": [handler]}):
            pass

    asyncio.run(run())
    assert "".join(handler.seen) == "x y "


# ── the factory ──────────────────────────────────────────────────────────────

def test_get_llm_wraps_only_when_a_fallback_or_budget_is_set(monkeypatch):
    from agentic_chatbot.components.demo_llm import DemoChatModel
    from agentic_chatbot.components.llm_loader import get_llm, reset_llm_cache

    assert isinstance(get_llm(), DemoChatModel), "no fallback, no budget: the plain model, as before"

    monkeypatch.setenv("LLM_FALLBACK", "groq,demo")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_000000000000000000")
    reset_caches()
    reset_llm_cache()
    llm = get_llm()
    assert isinstance(llm, FallbackChatModel)
    assert [c.provider for c in llm.candidates] == ["demo", "groq"], "the chosen model first, no repeats"

    monkeypatch.setenv("GROQ_API_KEY", "")
    reset_caches()
    reset_llm_cache()
    assert [c.provider for c in get_llm().candidates] == ["demo"], "a fallback without a key is left out"


# ── users' own API keys ──────────────────────────────────────────────────────

GROQ_KEY = "gsk_" + "x" * 30 + "9z8y"


def test_own_keys_are_encrypted_and_never_sent_back(client):
    from agentic_chatbot.services.store import get_store

    res = client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})
    assert res.status_code == 200, res.text
    assert res.json()["last4"] == "9z8y" and res.json()["model"] == "openai/gpt-oss-120b"

    rows = asyncio.run(get_store().list_user_keys("local"))
    assert len(rows) == 1 and GROQ_KEY not in rows[0]["ciphertext"], "only ciphertext is stored"

    listing = client.get("/api/account/keys")
    assert listing.status_code == 200 and GROQ_KEY not in listing.text
    assert [k["provider"] for k in listing.json()["keys"]] == ["groq"]

    assert client.put("/api/account/keys/nope", json={"api_key": GROQ_KEY}).status_code == 400
    assert client.put("/api/account/keys/groq", json={"api_key": "short"}).status_code == 400
    assert client.delete("/api/account/keys/groq").status_code == 204
    assert client.delete("/api/account/keys/groq").status_code == 404


def test_own_keys_replace_the_shared_model_for_that_request_only():
    from agentic_chatbot.components.llm_loader import describe_llm, get_llm
    from agentic_chatbot.services.user_keys import UserKey, use_user_keys

    with use_user_keys((UserKey("groq", GROQ_KEY, "openai/gpt-oss-120b"),)):
        llm = get_llm()
        assert isinstance(llm, FallbackChatModel) and llm.own_keys
        cand = llm.candidates[0]
        assert cand.provider == "groq" and not cand.shared and cand.key.startswith("own:")
        assert describe_llm()["source"] == "own_key"
        assert GROQ_KEY not in repr(UserKey("groq", GROQ_KEY, "m"))
    assert not isinstance(get_llm(), FallbackChatModel), "outside the request: the server's model again"


def test_production_without_a_secret_turns_own_keys_off(monkeypatch):
    from agentic_chatbot.services import user_keys

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("USER_KEYS_SECRET", "")
    reset_caches()
    ok, why = user_keys.available()
    assert not ok and "USER_KEYS_SECRET" in why
    with pytest.raises(user_keys.UserKeyError):
        asyncio.run(user_keys.save_key("u1", "groq", GROQ_KEY))


def test_a_changed_secret_skips_unreadable_keys(monkeypatch):
    from agentic_chatbot.services import user_keys

    monkeypatch.setenv("USER_KEYS_SECRET", "first-secret-" + "a" * 30)
    reset_caches()
    asyncio.run(user_keys.save_key("u1", "groq", GROQ_KEY))
    assert len(asyncio.run(user_keys.load_keys("u1"))) == 1
    monkeypatch.setenv("USER_KEYS_SECRET", "second-secret-" + "b" * 30)
    reset_caches()
    assert asyncio.run(user_keys.load_keys("u1")) == ()
    assert asyncio.run(user_keys.list_public("u1"))[0]["readable"] is False


def test_own_key_skips_the_token_limit_but_not_the_message_limit(monkeypatch):
    from agentic_chatbot.core.tenancy import Principal
    from agentic_chatbot.services import quotas
    from agentic_chatbot.services.store import get_store

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("QUOTA_TOKENS_PER_DAY", "10")
    monkeypatch.setenv("QUOTA_MESSAGES_PER_DAY", "5")
    reset_caches()
    user = Principal("u_quota", via="session")
    asyncio.run(get_store().add_usage("u_quota", quotas.today(), tokens=50))
    with pytest.raises(quotas.QuotaExceeded):
        asyncio.run(quotas.check_chat(user))
    asyncio.run(quotas.check_chat(user, own_key=True))  # they pay for their tokens
    asyncio.run(get_store().add_usage("u_quota", quotas.today(), messages=5))
    with pytest.raises(quotas.QuotaExceeded):
        asyncio.run(quotas.check_chat(user, own_key=True))


# ── account self-service ─────────────────────────────────────────────────────

NEW_PASSWORD = "an even longer passphrase"


def test_change_password_keeps_this_browser_and_signs_out_the_rest(accounts, client, mail):
    mine = _account(client, mail, "ana@example.com")
    _use(client, None)
    other = client.post("/api/auth/login", json={"email": "ana@example.com", "password": PASSWORD}).cookies.get(
        "reittia_session")
    _use(client, mine)

    bad = client.post("/api/account/password", json={"current_password": "wrong password!", "new_password": NEW_PASSWORD})
    assert bad.status_code == 403
    res = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
    assert res.status_code == 200, res.text
    assert client.get("/api/auth/me").status_code == 200, "this browser got a new session"

    _use(client, other)
    assert client.get("/api/auth/me").status_code == 401, "every other session ended"
    _use(client, None)
    assert client.post("/api/auth/login", json={"email": "ana@example.com", "password": PASSWORD}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "ana@example.com", "password": NEW_PASSWORD}).status_code == 200


def test_rename_and_export_has_my_data_and_no_secrets(accounts, client, mail, stream):
    _account(client, mail, "ben@example.com")
    assert client.patch("/api/account", json={"name": "Ben"}).json()["user"]["name"] == "Ben"
    stream({"message": "hello there"})
    client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})

    res = client.get("/api/account/export")
    assert res.status_code == 200 and "attachment" in res.headers["content-disposition"]
    data = res.json()
    assert data["account"]["email"] == "ben@example.com" and data["account"]["name"] == "Ben"
    assert len(data["conversations"]) == 1 and data["conversations"][0]["messages"][0]["content"] == "hello there"
    assert data["own_api_keys"][0]["last4"] == "9z8y"
    assert "password_hash" not in res.text and GROQ_KEY not in res.text and "ciphertext" not in res.text


def test_deleting_an_account_removes_everything_it_owns_and_nothing_else(accounts, client, mail, stream):
    from agentic_chatbot.core.tenancy import as_user
    from agentic_chatbot.services.store import get_store

    admin = _account(client, mail, "admin@example.com")
    stream({"message": "the admin's chat"})
    user = _account(client, mail, "cara@example.com")
    stream({"message": "cara's chat"})
    client.post("/api/projects", json={"name": "Cara's project"})
    client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})
    cara_id = client.get("/api/auth/me").json()["user"]["id"]

    assert client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "nope"}).status_code == 400
    assert client.post("/api/account/delete", json={"password": "wrong password!", "confirm": "DELETE"}).status_code == 403
    res = client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "DELETE"})
    assert res.status_code == 200, res.text
    assert res.json()["conversations"] == 1 and res.json()["projects"] == 1

    store = get_store()
    with as_user(cara_id):
        assert asyncio.run(store.list_conversations()) == [] and asyncio.run(store.list_projects()) == []
    assert asyncio.run(store.list_user_keys(cara_id)) == []
    assert asyncio.run(store.get_user(cara_id)) is None
    _use(client, user)
    assert client.get("/api/auth/me").status_code == 401, "the session went with the account"
    _use(client, admin)
    assert len(client.get("/api/conversations").json()) == 1, "other accounts keep their data"


def test_the_admin_can_leave_only_as_the_last_account(accounts, client, mail):
    admin = _account(client, mail, "boss@example.com")
    member = _account(client, mail, "dan@example.com")
    _use(client, admin)
    res = client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "DELETE"})
    assert res.status_code == 409
    assert client.get("/api/account").json()["can_delete"] is False
    _use(client, member)
    assert client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "DELETE"}).status_code == 200
    _use(client, admin)
    assert client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "DELETE"}).status_code == 200


def test_api_keys_cannot_change_or_delete_the_admin_account(accounts, client, mail, monkeypatch):
    _account(client, mail, "owner@example.com")
    monkeypatch.setenv("API_KEYS", "script-key")
    reset_caches()
    _use(client, None)
    headers = {"Authorization": "Bearer script-key"}
    res = client.post("/api/account/delete", json={"password": PASSWORD, "confirm": "DELETE"}, headers=headers)
    assert res.status_code == 403
    assert client.get("/api/account/export", headers=headers).status_code == 403


# ── email over Brevo ─────────────────────────────────────────────────────────

class _FakeHttp:
    sent: list = []
    status = 201

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        _FakeHttp.sent.append((url, json, headers))
        return SimpleNamespace(status_code=_FakeHttp.status, text="", json=lambda: {"message": "bad key"})


def test_brevo_is_used_over_https_before_smtp_and_never_raises(client, monkeypatch, caplog):
    import httpx

    from agentic_chatbot.services import email_sender

    monkeypatch.setenv("BREVO_API_KEY", "xkeysib-test")
    monkeypatch.setenv("EMAIL_FROM", "Reittiä <me@gmail.com>")  # name + address, as in .env.example
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    reset_caches()
    _FakeHttp.sent, _FakeHttp.status = [], 201
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHttp)

    assert email_sender.delivery() == "brevo"
    assert client.get("/api/auth/config").json()["email_delivery"] == "brevo"
    asyncio.run(email_sender.send_email("you@example.com", "Confirm", "Click the link"))
    url, payload, headers = _FakeHttp.sent[0]
    assert url == email_sender.BREVO_URL and headers["api-key"] == "xkeysib-test"
    assert payload["sender"] == {"email": "me@gmail.com", "name": "Reittiä"}
    assert payload["to"] == [{"email": "you@example.com"}]

    _FakeHttp.status = 401
    asyncio.run(email_sender.send_email("you@example.com", "Confirm", "Click the link"))  # logged, not raised
    assert any("Brevo answered 401" in r.getMessage() for r in caplog.records)


# ── the 8 Dec bug: a saved Groq key whose default model Groq had retired ──────

RETIRED = "llama-3.3-70b-versatile"


def test_retired_model_says_exactly_what_is_wrong():
    """It used to say "rate limited, rejected or down"; Groq had answered 404 model_not_found."""
    groq = Fake(errors=[HTTPErr(404, f"The model `{RETIRED}` does not exist or you do not have access to it.")])
    model = FallbackChatModel(candidates=[Candidate("groq", RETIRED, groq, breaker_key=f"own:k:groq:{RETIRED}",
                                                    shared=False)], own_keys=True)
    with pytest.raises(ModelsBusyError) as err:
        asyncio.run(model.ainvoke("hi dude"))
    assert f'Groq doesn\'t have the model "{RETIRED}"' in err.value.public_message
    assert "Settings → Model" in err.value.public_message
    with pytest.raises(ModelsBusyError) as again:  # while cooling down: the same reason, not a vague one
        asyncio.run(model.ainvoke("hi again"))
    assert "doesn't have the model" in again.value.public_message


def test_a_missing_model_blocks_only_that_model():
    retired, working = Fake(errors=[HTTPErr(404, "model not found")]), Fake(reply="hello")
    with pytest.raises(ModelsBusyError):
        asyncio.run(FallbackChatModel(candidates=[Candidate("groq", RETIRED, retired)]).ainvoke("hi"))
    msg = asyncio.run(FallbackChatModel(candidates=[Candidate("groq", "openai/gpt-oss-120b", working)]).ainvoke("hi"))
    assert msg.content == "hello", "picking another model works at once, without waiting out the cooldown"


def test_saving_checks_the_model_against_what_the_key_can_use(client):
    res = client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY, "model": RETIRED})
    assert res.status_code == 400
    assert RETIRED in res.json()["error"]["message"] and "openai/gpt-oss-120b" in res.json()["error"]["message"]
    picked = client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})
    assert picked.json()["model"] == "openai/gpt-oss-120b", "an empty model picks one the key can use"


def test_model_can_change_without_pasting_the_key_again(client):
    client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})
    res = client.put("/api/account/keys/groq", json={"api_key": "", "model": "qwen/qwen3.8-27b"})
    assert res.status_code == 200 and res.json() == {**res.json(), "model": "qwen/qwen3.8-27b", "last4": "9z8y"}
    assert client.get("/api/account/keys/groq/models").json()["models"][0] == "openai/gpt-oss-120b"
    assert client.put("/api/account/keys/gemini", json={"api_key": ""}).status_code == 400, "nothing saved to keep"


def test_settings_show_the_model_your_own_key_uses(client):
    assert client.get("/api/meta").json()["model"]["provider"] == "demo"
    client.put("/api/account/keys/groq", json={"api_key": GROQ_KEY})
    meta = client.get("/api/meta").json()
    assert meta["model"] == {"provider": "groq", "model": "openai/gpt-oss-120b"} and meta["model_source"] == "own_key"


class _ModelsHttp:
    """Fake provider for available_models: answers /key and /models."""

    status = 200
    key_status = 200

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        assert headers["Authorization"].startswith("Bearer ")
        if url.endswith("/key"):
            return SimpleNamespace(status_code=_ModelsHttp.key_status, json=lambda: {})
        data = [{"id": i} for i in ["openai/gpt-oss-120b", "whisper-large-v3", "meta-llama/llama-prompt-guard-2-22m",
                                    "models/gemini-2.5-flash", "canopylabs/orpheus-v1-english"]]
        return SimpleNamespace(status_code=_ModelsHttp.status, json=lambda: {"data": data})


def test_available_models_lists_chat_models_and_rejects_bad_keys(monkeypatch):
    import httpx

    from agentic_chatbot.services.user_keys import UserKeyError

    monkeypatch.setattr(httpx, "AsyncClient", _ModelsHttp)
    _ModelsHttp.status, _ModelsHttp.key_status = 200, 200
    assert asyncio.run(REAL_AVAILABLE_MODELS("groq", GROQ_KEY)) == ["openai/gpt-oss-120b", "gemini-2.5-flash"]
    _ModelsHttp.status = 401
    with pytest.raises(UserKeyError, match="rejected this key"):
        asyncio.run(REAL_AVAILABLE_MODELS("groq", GROQ_KEY))
    _ModelsHttp.status, _ModelsHttp.key_status = 200, 401
    with pytest.raises(UserKeyError, match="OpenRouter rejected"):
        asyncio.run(REAL_AVAILABLE_MODELS("openrouter", GROQ_KEY))


# ── the 8 Dec doubled-words bug: the inner model reported to the turn's callbacks too ─

class _Seen:
    """A streaming callback handler like LangGraph's: counts tokens and model runs."""

    def __init__(self):
        from langchain_core.callbacks import AsyncCallbackHandler

        seen = self

        class Handler(AsyncCallbackHandler):
            async def on_llm_new_token(self, token, **kwargs):
                seen.tokens.append(token)

            async def on_chat_model_start(self, *args, **kwargs):
                seen.starts += 1

            async def on_llm_end(self, *args, **kwargs):
                seen.ends += 1

        self.tokens, self.starts, self.ends = [], 0, 0
        self.handler = Handler()


def test_streaming_inside_a_graph_node_sends_each_token_once():
    """Inside a LangGraph node the run config is in a context variable, and the provider's client picked it up:
    every token reached the UI twice ("Short Short answer answer") until the chain called it without callbacks."""
    from langchain_core.runnables import RunnableLambda

    seen = _Seen()

    async def node(_):
        text = ""
        async for chunk in chain(Fake(reply="Short answer here")).astream("hi"):
            text += chunk.content
        return text

    out = asyncio.run(RunnableLambda(node).ainvoke("q", config={"callbacks": [seen.handler]}))
    assert out == "Short answer here "
    assert "".join(seen.tokens) == "Short answer here ", "each token once"
    assert seen.starts == 1 and seen.ends == 1, "one model run, so tokens aren't counted twice either"


def test_a_plain_call_inside_a_node_is_one_model_run():
    from langchain_core.runnables import RunnableLambda

    seen = _Seen()

    async def node(_):
        return (await chain(Fake(reply="hello")).ainvoke("hi")).content

    assert asyncio.run(RunnableLambda(node).ainvoke("q", config={"callbacks": [seen.handler]})) == "hello"
    assert seen.starts == 1 and seen.ends == 1, "the daily token count saw the call once"
