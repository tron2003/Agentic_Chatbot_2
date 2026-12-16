"""The measurement and guard scripts: live measuring, the load test summary, the model check, the retrieval
gate and the restore check. No network: the live path runs against the in-process app."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up while the file runs
    spec.loader.exec_module(module)
    return module


def _sse(*events: dict) -> list[str]:
    return [f"data: {json.dumps(e)}" for e in events] + [""]


# ── live_session ─────────────────────────────────────────────────────────────

def test_read_turn_times_the_first_token_and_reads_the_fallback():
    from live_session import read_turn

    ticks = iter([1.0, 3.0])  # first token at 1 s, end at 3 s
    lines = _sse({"type": "meta", "conversation_id": "c1"}, {"type": "route", "route": "rag"},
                 {"type": "token", "text": "Hel"}, {"type": "token", "text": "lo"},
                 {"type": "done", "message": {"metadata": {"route": "rag", "model": "nemotron",
                                                           "served_provider": "groq", "served_model": "gpt-oss",
                                                           "fallback_from": ["openrouter"]}}})
    turn = read_turn(lines, 0.0, clock=lambda: next(ticks))
    assert (turn.ttft_s, turn.total_s) == (1.0, 3.0)
    assert turn.route == "rag" and turn.conversation_id == "c1" and turn.model == "nemotron"
    assert turn.answered_by == "groq (after openrouter)"


def test_read_turn_without_tokens_counts_the_whole_answer_and_keeps_errors():
    from live_session import read_turn

    whole = read_turn(_sse({"type": "done", "message": {"metadata": {"route": "chat"}}}), 0.0, clock=lambda: 2.0)
    assert whole.ttft_s == whole.total_s == 2.0 and whole.answered_by == "chosen model"
    failed = read_turn(_sse({"type": "error", "code": "provider_busy"}), 0.0, clock=lambda: 1.0)
    assert failed.error == "provider_busy" and failed.ttft_s is None


def test_credentials_prefer_a_key_and_never_prompt_when_told_not_to(monkeypatch):
    import live_session
    from live_session import Credentials

    monkeypatch.setattr(live_session, "_dotenv", lambda: {})  # not the developer's real .env
    monkeypatch.setenv("REITTIA_EMAIL", "t@example.com")
    monkeypatch.delenv("REITTIA_PASSWORD", raising=False)
    monkeypatch.delenv("REITTIA_API_KEY", raising=False)
    no_password = Credentials.from_env(ask=False)
    assert not no_password.present and no_password.headers() == {}
    assert Credentials.from_env("k1").headers() == {"X-API-Key": "k1"}
    monkeypatch.setenv("REITTIA_PASSWORD", "pw")
    account = Credentials.from_env(ask=False)
    assert account.present and account.describe() == "account t@example.com"


def test_credentials_fall_back_to_the_project_env_file(tmp_path, monkeypatch):
    import live_session

    env = tmp_path / ".env"
    env.write_text("OPENAI_API_KEY=sk-not-read\nREITTIA_EMAIL =t@example.com\nREITTIA_PASSWORD='p#w d'\n"
                   "REITTIA_API_KEY=  # unset\n", encoding="utf-8")
    parsed = live_session._dotenv(env)
    assert parsed == {"REITTIA_EMAIL": "t@example.com", "REITTIA_PASSWORD": "p#w d", "REITTIA_API_KEY": ""}
    monkeypatch.setattr(live_session, "_dotenv", lambda: parsed)
    for name in ("REITTIA_EMAIL", "REITTIA_PASSWORD", "REITTIA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    creds = live_session.Credentials.from_env(ask=False)
    assert creds.present and (creds.email, creds.password) == ("t@example.com", "p#w d")
    monkeypatch.setenv("REITTIA_EMAIL", "env@example.com")  # the environment wins over .env
    assert live_session.Credentials.from_env(ask=False).email == "env@example.com"


def test_measure_live_runs_in_a_throwaway_project_and_deletes_it(client):
    measure = _load("measure_script", SCRIPTS / "measure.py")
    result = measure.run_live("http://testserver", "any-key", turns=2, searches=2, client=client)

    assert result["upload"]["passages"] > 0
    assert result["chat"]["errors"] == [] and result["chat"]["turns"] == 2
    assert [r["asked"] for r in result["chat"]["routing"]] == ["chat", "rag"]
    assert result["search"]["n"] == 2 and result["search"]["server_p50_ms"] is not None
    assert not [p for p in client.get("/api/projects").json() if p["name"].startswith("Measure")]
    measure.print_live(result)  # the report prints without errors


# ── load test summary ────────────────────────────────────────────────────────

def test_load_stage_summary_reads_locust_rows():
    stages = _load("run_stages", SCRIPTS / "loadtest" / "run_stages.py")
    rows = [
        {"Type": "POST", "Name": "chat:chat", "Request Count": "8", "Failure Count": "1"},
        {"Type": "POST", "Name": "chat:rag", "Request Count": "4", "Failure Count": "0"},
        {"Type": "TTFT", "Name": "chat", "Request Count": "7", "Failure Count": "0", "50%": "1200", "95%": "4100"},
        {"Type": "FULL", "Name": "rag", "Request Count": "4", "Failure Count": "0", "50%": "6000", "95%": "9000"},
        {"Type": "FALLBACK", "Name": "groq", "Request Count": "3", "Failure Count": "0"},
        {"Type": "LIMIT", "Name": "rate", "Request Count": "1", "Failure Count": "0"},
        {"Type": "ROUTE", "Name": "rag->chat", "Request Count": "1", "Failure Count": "0"},
        {"Type": "", "Name": "Aggregated", "Request Count": "40", "Failure Count": "1", "Requests/s": "0.33"},
    ]
    s = stages.summarise(rows)
    assert (s["turns"], s["failed"], s["rps"]) == (12, 1, 0.33)
    assert s["ttft"]["chat"][:2] == (1.2, 4.1) and s["fallbacks"] == {"groq": 3}
    table = stages.render("https://x", {10: s}, 3)
    assert "| 10 | 12 | 1 | 1 | 1.20 / 4.10 s |" in table and "rag->chat 1" in table


# ── model check ──────────────────────────────────────────────────────────────

class _HTTPError(Exception):
    def __init__(self, status: int):
        super().__init__(f"Error code: {status}")
        self.status_code = status


def test_model_check_fails_a_retired_model_and_only_warns_when_busy(monkeypatch):
    check = _load("check_models", SCRIPTS / "check_models.py")
    calls = []

    def fake_call(provider, model, role):
        calls.append(model)
        raise _HTTPError({"gone": 404, "busy": 429}[model])

    monkeypatch.setattr(check, "_call", fake_call)
    assert check.check_one("openrouter", "gone", "main", retry_wait=0).status == "FAIL"
    assert calls == ["gone"]  # a missing model isn't retried
    busy = check.check_one("openrouter", "busy", "router", retry_wait=0)
    assert busy.status == "WARN" and busy.detail.startswith("rate_limit") and calls.count("busy") == 2


def test_model_check_warns_for_a_missing_key_and_plans_the_whole_chain(monkeypatch):
    from agentic_chatbot.components.llm_loader import LLMConfigError
    from agentic_chatbot.core.settings import reset_caches

    check = _load("check_models", SCRIPTS / "check_models.py")

    def no_key(provider, model, role):
        raise LLMConfigError("GROQ_API_KEY is not set", public_message="needs GROQ_API_KEY")

    monkeypatch.setattr(check, "_call", no_key)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    result = check.check_one("groq", "openai/gpt-oss-120b", "main", retry_wait=0)
    assert result.status == "WARN" and "not set" in result.detail

    assert check.render_env()["LLM_FALLBACK"] == "openrouter,gemini"
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    monkeypatch.setenv("LLM_FALLBACK", "openrouter,gemini")
    reset_caches()
    plan = check.plan()
    assert [(p, r) for p, r, _ in plan] == [("groq", "main"), ("openrouter", "main"), ("gemini", "main"),
                                           ("groq", "router"), ("openrouter", "router"), ("gemini", "router")]
    text = check.markdown([result], "render", icons=False)
    assert "| WARN | groq | main |" in text


# ── retrieval gate ───────────────────────────────────────────────────────────

def test_retrieval_gate_allows_one_case_and_fails_two():
    sys.path.insert(0, str(ROOT / "evals"))
    gate = _load("ci_gate", ROOT / "evals" / "ci_gate.py")
    base = {"k": 5, "cases": 20, "tolerance": 0.05, "misses": ["a"],
            "metrics": {"hit": 0.9, "recall": 0.875, "mrr": 0.68, "ndcg": 0.65}}

    def run(hit, misses=("a",)):
        return {"k": 5, "cases": 20, "misses": list(misses),
                "metrics": {"hit": hit, "recall": 0.875, "mrr": 0.68, "ndcg": 0.65}}

    regressions, notes = gate.compare(run(0.85, ("a", "b")), base)
    assert regressions == [] and any("b" in n for n in notes)  # one more miss: passes, but is named
    regressions, _ = gate.compare(run(0.80), base)
    assert regressions and regressions[0].startswith("hit fell from 0.900 to 0.800")
    _, notes = gate.compare(run(1.0), base)
    assert any("improved" in n for n in notes)


def test_retrieval_gate_skips_without_a_key(monkeypatch):
    gate = _load("ci_gate", ROOT / "evals" / "ci_gate.py")

    def no_key(log=print):
        raise gate.Skip("GEMINI_API_KEY is not set")

    monkeypatch.setattr(gate, "measure", no_key)
    assert gate.main([]) == 0
    assert gate.main(["--strict"]) == 1


# ── restore check ────────────────────────────────────────────────────────────

def test_restore_check_flags_missing_and_emptied_tables():
    restore = _load("check_restore", SCRIPTS / "check_restore.py")
    prod = {"counts": {"chatbot_users": 3, "chatbot_messages": 120, "checkpoints": 40},
            "newest_message": "2026-12-14T07:00:00+00:00", "extensions": {"vector": "0.8.0"}}
    good = {"counts": {"chatbot_users": 3, "chatbot_messages": 110, "checkpoints": 38},
            "newest_message": "2026-12-14T06:30:00+00:00", "extensions": {"vector": "0.8.0"}}
    ok = restore.compare(prod, good)
    assert ok["problems"] == []
    assert next(r for r in ok["tables"] if r["table"] == "chatbot_messages")["difference"] == -10

    bad = {"counts": {"chatbot_users": 3, "chatbot_messages": 0}, "newest_message": None, "extensions": {}}
    problems = restore.compare(prod, bad)["problems"]
    assert "checkpoints: missing in the restore" in problems
    assert any(p.startswith("chatbot_messages: empty") for p in problems)
    assert any("vector" in p for p in problems)
    assert "PROBLEMS" in restore.render(restore.compare(prod, bad))


def test_restore_check_refuses_the_same_database_twice(capsys):
    restore = _load("check_restore", SCRIPTS / "check_restore.py")
    assert restore.main(["--prod", "postgresql://x/db", "--restored", "postgresql://x/db"]) == 2
    assert "same" in capsys.readouterr().err


@pytest.mark.parametrize("path", ["scripts/loadtest/locustfile.py"])
def test_locustfile_compiles(path):
    compile((ROOT / path).read_text(encoding="utf-8"), path, "exec")
