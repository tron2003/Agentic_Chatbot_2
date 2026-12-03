"""Terminal health check: which services work, with fixes for the ones that don't."""

import io

from agentic_chatbot.core import healthcheck
from agentic_chatbot.core.healthcheck import FAIL, OFF, OK, WARN, Check, render, run_checks, summary


def _by_name(results):
    return {c.name: c for c in results}


def test_quick_check_in_the_test_setup():
    results = _by_name(run_checks())
    assert "Docker" not in results            # no local database configured → skipped
    assert results["Postgres"].status == WARN and "in memory" in results["Postgres"].detail
    assert results["LLM (answers)"].status == WARN and "demo" in results["LLM (answers)"].detail
    assert results["LLM (routing)"].detail == "same model as answers"
    assert results["Embeddings"].status == WARN    # fake embeddings
    assert results["Reranker"].status == OFF
    assert results["Web search"].status == OFF
    assert results["Workspace"].status in (OK, WARN)
    assert summary(list(results.values()))["status"] == "degraded"


def test_unreachable_postgres_is_a_blocking_failure(monkeypatch):
    monkeypatch.setenv("DB_URI", "postgresql://u:secret@127.0.0.1:1/chatbot")
    from agentic_chatbot.core.settings import reset_caches

    reset_caches()
    pg = _by_name(run_checks())["Postgres"]
    assert pg.status == FAIL and pg.required and "docker compose up -d db" in pg.fix
    assert "secret" not in pg.detail
    s = summary([pg])
    assert s["status"] == "fail" and s["blocking"] == ["Postgres"]


def test_missing_key_fails_the_llm_check(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    from agentic_chatbot.components.llm_loader import reset_llm_cache
    from agentic_chatbot.core.settings import reset_caches

    reset_caches()
    reset_llm_cache()
    llm = _by_name(run_checks())["LLM (answers)"]
    assert llm.status == FAIL and llm.required and "OPENROUTER_API_KEY" in llm.fix


def test_a_slow_or_broken_check_never_hangs_the_report(monkeypatch):
    import time

    def slow(deep):
        time.sleep(5)

    def broken(deep):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(healthcheck, "QUICK", [slow, broken])
    monkeypatch.setattr(healthcheck, "QUICK_TIMEOUT", 0.3)
    started = time.monotonic()
    results = _by_name(run_checks())
    assert time.monotonic() - started < 2
    assert results["Slow"].status == FAIL and "no answer" in results["Slow"].detail
    assert results["Broken"].status == WARN and "kaboom" in results["Broken"].detail


def test_render_shows_fixes_and_falls_back_to_ascii():
    results = [Check("Postgres", FAIL, "can't connect · refused", fix="docker compose up -d db", required=True),
               Check("Reranker", OK, "flashrank · ms-marco-MiniLM-L-12-v2")]

    class Cp1252(io.StringIO):
        encoding = "cp1252"

    text = render(results, "Reittiä health check", Cp1252())
    assert "XX Postgres" in text and "OK Reranker" in text and "fix: docker compose up -d db" in text
    assert "Not ready: Postgres must be fixed." in text and "\033[" not in text
    text.encode("cp1252")  # prints in an old Windows console without crashing

    utf = render(results, "Reittiä health check", io.StringIO())
    assert "✗ Postgres" in utf and "✓ Reranker" in utf


def test_print_report_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(healthcheck, "QUICK", [lambda deep: Check("Postgres", FAIL, "down", required=True)])
    assert healthcheck.print_report(include_server=False) == 1
    assert "Postgres" in capsys.readouterr().out
    monkeypatch.setattr(healthcheck, "QUICK", [lambda deep: Check("Postgres", OK, "up")])
    assert healthcheck.print_report(include_server=False) == 0


def test_services_endpoint(client):
    res = client.get("/api/health/services")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] in ("ok", "degraded") and any(c["name"] == "Postgres" for c in body["checks"])


def test_api_server_running_in_memory_with_db_uri_is_flagged(monkeypatch):
    monkeypatch.setenv("DB_URI", "postgresql://u:p@127.0.0.1:5432/chatbot")
    from agentic_chatbot.core.settings import reset_caches

    reset_caches()
    answers = {"/health": {"status": "ok"}, "/api/meta": {"persistence": "memory"}}
    monkeypatch.setattr(healthcheck, "_http_json", lambda url, timeout=3.0, data=None: answers[url.split(":8001")[-1]])
    check = healthcheck.check_api_server(False)
    assert check.status == FAIL and "in memory" in check.detail
    answers["/api/meta"] = {"persistence": "postgres"}
    assert healthcheck.check_api_server(False).status == OK
