"""Eval harness: metrics, dataset loading, the LLM judge (with a scripted judge model),
and a full run against the app with the demo model."""

import asyncio
import csv
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from agentic_chatbot.evals import agreement, metrics
from agentic_chatbot.evals.dataset import DatasetError, GoldSpan, load_dataset
from agentic_chatbot.evals.judge import Judge

SAMPLE = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "sample"


class ScriptedJudge:
    """Stands in for the judge model: answers each rubric with fixed JSON."""

    def __init__(self, faithfulness=None, bad_first=False):
        self.faithfulness = faithfulness or {"claims": [
            {"claim": "a", "verdict": "supported", "evidence": "x"},
            {"claim": "b", "verdict": "supported", "evidence": "y"},
            {"claim": "c", "verdict": "unsupported", "evidence": ""},
        ]}
        self.bad_first = bad_first
        self.calls = 0

    async def ainvoke(self, messages, config=None):
        self.calls += 1
        prompt = messages[0].content
        if self.bad_first and self.calls == 1:
            return AIMessage(content="Sure! Here is my verdict: it is good.")
        if "grounded in the passages" in prompt:
            body = self.faithfulness
        elif "REFERENCE ANSWER" in prompt:
            body = {"verdict": "partial", "missing": ["the second point"], "wrong": [], "reason": "half"}
        elif "do NOT contain" in prompt:
            body = {"verdict": "declined", "reason": "said so"}
        else:
            body = {"verdict": "yes", "reason": "on topic"}
        return AIMessage(content=f"```json\n{json.dumps(body)}\n```")


# ── metrics ───────────────────────────────────────────────────────────────────

def test_span_matching_is_exact_or_nearly():
    passage = "Snapshots are kept for\n35 days by default, and the platform team can extend this."
    assert metrics.span_in("snapshots are kept for 35 days", passage)
    assert metrics.span_in("Snapshots are kept for 35 days by defualt", passage)  # one typo-ish word off
    assert not metrics.span_in("snapshots are kept for 90 days", "Snapshots are kept for 35 days.")
    assert not metrics.span_in("", passage)


def test_retrieval_scores():
    gold = [GoldSpan("kept for 14 days"), GoldSpan("kestrel dlq replay")]
    passages = [{"text": "unrelated"}, {"text": "Messages are kept for 14 days."}, {"text": "nothing"},
                {"text": "run kestrel dlq replay to replay"}]
    s = metrics.retrieval_scores(gold, passages)
    assert s["hit"] == 1.0 and s["recall"] == 1.0 and s["mrr"] == 0.5
    assert s["relevant_ranks"] == [2, 4]
    assert 0 < s["ndcg"] < 1
    top2 = metrics.retrieval_scores(gold, passages, k=2)
    assert top2["recall"] == 0.5
    assert metrics.retrieval_scores(gold, [{"text": "no"}])["mrr"] == 0.0
    assert metrics.retrieval_scores([], passages) == {}
    perfect = metrics.retrieval_scores([GoldSpan("a b c")], [{"text": "a b c"}])
    assert perfect["ndcg"] == 1.0


def test_gold_source_must_match_when_given():
    gold = GoldSpan("kept for 8 years", source="ledgerline-billing-guide.md")
    assert metrics.passage_matches(gold, {"text": "kept for 8 years", "source_name": "ledgerline-billing-guide.md"})
    assert not metrics.passage_matches(gold, {"text": "kept for 8 years", "source_name": "other.md"})


def test_answer_checks():
    assert metrics.includes_all("It keeps them for 35 Days and 90 days.", ["35 days", "90 days"]) == 1.0
    assert metrics.includes_all("35 days", ["35 days", "90 days"]) == 0.5
    assert metrics.includes_all("x", []) is None

    sources = [{"index": 1, "text": "kept for 14 days"}, {"index": 2, "text": "other"}]
    c = metrics.citation_scores("It is 14 days [1], see also [2] and [7]. Link [3](http://x)", sources,
                                [GoldSpan("kept for 14 days")])
    assert c["cited"] == [1, 2, 7]
    assert c["citations_valid"] == pytest.approx(2 / 3)
    assert c["citation_precision"] == 0.5

    assert metrics.declined("The documents don't mention the monthly cost.")
    assert metrics.declined("I couldn't find that in your files.")
    assert not metrics.declined("The cluster costs $4,000 per month.")


def test_agreement_statistics():
    human = ["yes", "yes", "no", "no"]
    judge = ["yes", "no", "no", "no"]
    assert metrics.percent_agreement(human, judge) == 0.75
    assert metrics.cohen_kappa(human, judge) == pytest.approx(0.5)
    assert metrics.cohen_kappa(["a", "a"], ["a", "a"]) == 1.0
    assert metrics.cohen_kappa([None], ["a"]) is None


# ── dataset ───────────────────────────────────────────────────────────────────

def test_sample_dataset_gold_quotes_exist_in_its_documents():
    ds = load_dataset(SAMPLE)
    assert len(ds.cases) >= 20 and len(ds.docs) == 2
    text = "\n".join(p.read_text(encoding="utf-8") for p in ds.docs)
    for case in ds.cases:
        for g in case.gold:
            assert metrics.span_in(g.contains, text), (case.id, g.contains)
    assert any(c.is_follow_up for c in ds.cases) and any(not c.answerable for c in ds.cases)


def test_dataset_errors(tmp_path):
    (tmp_path / "cases.jsonl").write_text('{"id": "a", "question": "q", "expected_route": "web"}\n')
    with pytest.raises(DatasetError, match="expected_route"):
        load_dataset(tmp_path)
    (tmp_path / "cases.jsonl").write_text('{"id": "a", "question": "q"}\n{"id": "a", "question": "q2"}\n')
    with pytest.raises(DatasetError, match="duplicate"):
        load_dataset(tmp_path)
    (tmp_path / "cases.jsonl").write_text('{"id": "a", "question": "q", "gold": ["a quote"]}\n// comment\n')
    assert load_dataset(tmp_path).cases[0].gold[0].contains == "a quote"


# ── judge ─────────────────────────────────────────────────────────────────────

def test_judge_scores_claims_and_verdicts():
    judge = Judge(ScriptedJudge(), "scripted")
    f = asyncio.run(judge.faithfulness("q", "answer", [{"text": "p", "source_name": "a.md"}]))
    assert f.score == pytest.approx(2 / 3) and f.verdict == "unfaithful" and len(f.detail["claims"]) == 3
    c = asyncio.run(judge.correctness("q", "answer", "reference"))
    assert c.score == 0.5 and c.detail["missing"] == ["the second point"]
    assert asyncio.run(judge.relevance("q", "a")).score == 1.0
    assert asyncio.run(judge.abstention("q", "a")).verdict == "declined"


def test_judge_retries_bad_json_and_measures_stability():
    model = ScriptedJudge(bad_first=True)
    judge = Judge(model, "scripted", runs=3)
    r = asyncio.run(judge.relevance("q", "a"))
    assert r.verdict == "yes" and r.agreement == 1.0 and len(r.runs) == 3
    assert model.calls == 4  # one retry for the reply that wasn't JSON


def test_judge_errors_are_recorded_not_raised():
    class Down:
        async def ainvoke(self, *a, **k):
            raise RuntimeError("rate limited")

    r = asyncio.run(Judge(Down(), "down").relevance("q", "a"))
    assert r.score is None and "rate limited" in r.error


# ── full run ──────────────────────────────────────────────────────────────────

def test_full_eval_run_against_the_app(client, tmp_path, monkeypatch):
    from agentic_chatbot.evals.client import EvalClient
    from agentic_chatbot.evals.report import render
    from agentic_chatbot.evals.runner import EvalRunner, RunOptions
    from agentic_chatbot.services import knowledge_base

    class FirstWins:  # stands in for flashrank (no model downloads in tests)
        def rerank(self, query, docs, top_k=4):
            for i, d in enumerate(docs):
                d.metadata["rerank_score"] = float(-i)
            return docs[:top_k]

    monkeypatch.setattr(knowledge_base, "get_reranker", lambda *a, **k: FirstWins())
    ds = load_dataset(SAMPLE)
    wanted = {"billing-retention", "dlq-retention-followup", "unanswerable-cost", "chat-haiku"}
    ds.cases = [c for c in ds.cases if c.id in wanted]
    # The demo router only picks documents when the question mentions them.
    ds.cases[0].question = "What does the document say about how long billing messages are kept?"
    opts = RunOptions(judge=Judge(ScriptedJudge(), "scripted"), k=4)
    report = EvalRunner(EvalClient(client), ds, opts, log=lambda _: None).run()

    configs = report["retrieval"]["configs"]
    assert list(configs) == ["baseline", "+rewrite", "+rerank", "+rewrite +rerank"]
    follow = next(c for c in configs["+rewrite"]["cases"] if c["id"] == "dlq-retention-followup")
    assert follow["rewritten"] is True
    assert next(c for c in configs["baseline"]["cases"] if c["id"] == "dlq-retention-followup")["rewritten"] is False
    assert configs["baseline"]["summary"]["all"]["n"] == 2  # cases with gold

    answers = {c["id"]: c for c in report["answers"]["cases"]}
    assert answers["billing-retention"]["route"] == "rag"
    assert answers["billing-retention"]["passages"] and answers["billing-retention"]["passages"][0]["text"]
    assert "faithfulness" in answers["billing-retention"]["judge"]
    assert "abstention" in answers["unanswerable-cost"]["judge"]
    summary = report["answers"]["summary"]
    assert summary["errors"] == 0 and summary["judge"]["relevance"]["mean"] == 1.0

    # The eval's files live in their own project and its chats are deleted.
    projects = client.get("/api/projects").json()
    eval_project = next(p for p in projects if p["name"] == "Eval: sample")
    assert eval_project["document_count"] == 2 and eval_project["chat_count"] == 0
    assert client.get("/api/documents", params={"project": "none"}).json() == []

    markdown = render(report)
    assert "| +rewrite +rerank |" in markdown and "### LLM judge" in markdown

    # Judge-vs-human: template without the judge's verdicts, then scoring.
    labels = tmp_path / "labels.csv"
    assert agreement.write_template(report, labels) == 4
    rows = list(csv.DictReader(labels.open(encoding="utf-8-sig")))
    assert "judge" not in rows[0] and rows[0]["human_faithful"] == ""
    for row in rows:
        row["human_faithful"] = "no"           # the scripted judge says "unfaithful" (2 of 3 claims)
        row["human_correct"] = "declined" if row["id"] == "unanswerable-cost" else "correct"
    with labels.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=agreement.FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    result = agreement.score(report, labels)
    assert result["faithfulness"]["agreement"] == 1.0
    assert result["correctness"]["n"] >= 1
    assert "Cohen's kappa" in agreement.render(result)


def test_route_counts_even_when_the_answer_failed():
    from agentic_chatbot.evals.runner import EvalRunner

    rows = [{"id": "a", "error": "rate limited", "route": "rag", "elapsed_ms": 10, "checks": {"route_ok": 1.0, "must_include": 0.0}},
            {"id": "b", "error": None, "route": "chat", "elapsed_ms": 20, "checks": {"route_ok": 0.0, "must_include": 1.0}}]
    s = EvalRunner._answer_summary(rows)
    assert s["route_ok"] == 0.5 and s["must_include"] == 1.0 and s["errors"] == 1


def test_warm_up_requests_are_timed_apart_and_not_counted():
    from agentic_chatbot.evals.runner import WARMUP_QUESTIONS, EvalRunner, RunOptions

    class Client:
        def __init__(self):
            self.asked, self.deleted = [], []

        def search(self, query, history, project_id, **kw):
            return {"elapsed_ms": 900}

        def chat(self, message, conversation_id=None, project_id=None):
            self.asked.append(message)
            if len(self.asked) == 2:
                raise RuntimeError("still loading")
            return {"elapsed_ms": 5000 // len(self.asked), "error": None, "conversation_id": f"c{len(self.asked)}"}

        def delete_conversation(self, conversation_id):
            self.deleted.append(conversation_id)

    client = Client()
    runner = EvalRunner(client, load_dataset(SAMPLE), RunOptions(warmup=3), log=lambda _: None)
    result = runner.warm_up()
    assert result == {"requests": 3, "errors": 1, "first_ms": {"retrieval": 900, "answer": 5000}}
    assert client.asked == list(WARMUP_QUESTIONS[:3]) and client.deleted == ["c1", "c3"]
    assert not {c.question for c in load_dataset(SAMPLE).cases} & set(WARMUP_QUESTIONS)


def test_a_busy_model_is_asked_again_after_a_minute(monkeypatch):
    from agentic_chatbot.evals import runner

    waits = []
    monkeypatch.setattr(runner.time, "sleep", waits.append)
    busy = {"route": "rag", "answer": "", "sources": [], "conversation_id": None, "elapsed_ms": 1,
            "error": "All AI models are busy right now"}

    class Client:
        def __init__(self, failures):
            self.failures, self.calls = failures, 0

        def chat(self, message, conversation_id=None, project_id=None):
            self.calls += 1
            return dict(busy) if self.calls <= self.failures else {**busy, "error": None, "answer": "ok"}

    ds = load_dataset(SAMPLE)
    cases = [c for c in ds.cases if not c.history][:7]
    rows = runner.EvalRunner(Client(2), ds, runner.RunOptions(), log=lambda _: None).run_answers(cases)["cases"]
    assert not any(r.get("error") for r in rows) and waits == [runner.BUSY_WAIT_SECONDS] * 2

    waits.clear()  # a daily limit: wait for the first case only, then give up quickly
    rows = runner.EvalRunner(Client(99), ds, runner.RunOptions(), log=lambda _: None).run_answers(cases)["cases"]
    assert len(rows) == runner.STOP_AFTER_ERRORS and len(waits) == runner.BUSY_RETRIES


def test_answers_stop_when_every_call_fails():
    from agentic_chatbot.evals.runner import STOP_AFTER_ERRORS, EvalRunner, RunOptions

    class Down:
        def chat(self, message, conversation_id=None, project_id=None):
            raise RuntimeError("connection refused")

    ds = load_dataset(SAMPLE)
    result = EvalRunner(Down(), ds, RunOptions(), log=lambda _: None).run_answers(ds.cases)
    assert len(result["cases"]) == STOP_AFTER_ERRORS < len(ds.cases)
