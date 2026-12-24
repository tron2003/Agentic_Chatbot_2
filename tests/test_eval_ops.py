"""Latency, cost and reliability numbers (evals/eval_ops.py), with a scripted client."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentic_chatbot.evals import ops
from agentic_chatbot.evals.client import EvalClient
from agentic_chatbot.evals.dataset import load_dataset

GOLDEN = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "golden"
USAGE = {"input_tokens": 2000, "output_tokens": 500, "cached_tokens": 0}


def answer(**extra):
    return {"answer": "14 days.", "error": None, "route": "rag", "conversation_id": "c", "elapsed_ms": 5000,
            "first_token_ms": 1500, "sources_ms": 1000, "last_token_ms": 4000,
            "metadata": {"usage": USAGE, "model": "openai/gpt-oss-120b"}, **extra}


class Client:
    def __init__(self, replies):
        self.replies, self.deleted = list(replies), 0

    def chat(self, *args):
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def delete_conversation(self, _):
        self.deleted += 1


def test_the_questions_are_a_mix_and_all_different():
    picked = ops.pick_questions(load_dataset(GOLDEN).cases, 12)
    routes = [c.expected_route for c in picked]
    assert (routes.count("rag"), routes.count("agent"), routes.count("chat")) == (8, 2, 2)
    assert len({c.id for c in picked}) == 12 and not any(c.history for c in picked)
    assert len(ops.pick_questions(load_dataset(GOLDEN).cases, 1)) == 1


def test_a_failed_request_is_retried_with_backoff_and_counted():
    case, waits = load_dataset(GOLDEN).cases[0], []
    flaky = ops.ask(Client([answer(error="busy"), ConnectionError("dropped"), answer()]), case, None, waits.append)
    assert flaky["ok"] and flaky["tries"] == 3 and waits == [2.0, 4.0]
    down = ops.ask(Client([answer(error="busy")] * 3), case, None, waits.append)
    good = ops.ask(Client([answer()]), case, None, waits.append)
    s = ops.snapshot([flaky, down, good, good], 1000)
    assert s["reliability.success_rate"] == 0.75 and s["reliability.first_try_rate"] == 0.5 and s["reliability.retries"] == 4
    assert "Never answered" in ops.render([flaky, down, good, good], s, 1000)


def test_cost_is_tokens_times_price():
    row = ops.ask(Client([answer()]), load_dataset(GOLDEN).cases[0], None)
    assert ops.cost_usd(row) == pytest.approx((2000 * 0.33 + 500 * 0.71) / 1_000_000)
    s = ops.snapshot([row], 1000)
    assert s["cost.per_month_usd"] == pytest.approx(ops.cost_usd(row) * 30_000, rel=1e-3)
    assert s["cost.free_tier_answers_per_minute"] == pytest.approx(3.2)
    assert "| rag | 1 | 4.0 s | 2,500 | $0.00102 |" in ops.render([row], s, 1000)
    unknown = {**row, "model": "someone/else"}
    assert "No price for this model (someone/else)" in ops.render([unknown], ops.snapshot([unknown], 1000), 1000)


def test_latency_percentiles_and_stages():
    assert ops.percentile([1, 2, 3, 4], 50) == 2.5 and ops.percentile([], 95) is None
    row = ops.ask(Client([answer()]), load_dataset(GOLDEN).cases[0], None)
    s = ops.snapshot([row], 1000)
    assert (s["latency.first_word_p50_ms"], s["latency.answer_p50_ms"], s["latency.writing_p50_ms"]) == (1500, 4000, 3000)
    nothing = ops.snapshot([{"id": "x", "route": None, "ok": False, "tries": 3, "errors": ["busy"]}], 1000)
    assert "not measured" in ops.render([], nothing, 1000)


def test_the_client_times_what_the_user_sees():
    class Stream:
        status_code = 200

        def iter_lines(self):
            yield from ('data: {"type": "sources", "items": []}', "", 'data: {"type": "token", "text": "Hi"}', "",
                        'data: {"type": "token", "text": "!"}', "", 'data: {"type": "done", "message": {"content": "Hi!"}}', "")

    out = {"route": None, "answer": "", "sources": [], "metadata": {}}
    EvalClient(None)._read_stream(Stream(), out, 0.0)
    assert out["answer"] == "Hi!" and out["sources_ms"] <= out["first_token_ms"] <= out["last_token_ms"]
