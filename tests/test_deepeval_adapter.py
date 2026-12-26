"""The DeepEval runner, with a fake judge. Skipped where the eval dependencies aren't installed (CI)."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from agentic_chatbot.evals.judge import Judge

# The adapter, not importorskip("deepeval"): it switches off DeepEval's .env loading before importing it.
adapter = pytest.importorskip("agentic_chatbot.evals.deepeval_adapter", exc_type=ImportError)

# One reply with every field any of the metrics asks for.
REPLY = json.dumps({"truths": ["a"], "claims": ["a"], "statements": ["a"], "reason": "ok", "score": 10,
                    "verdicts": [{"verdict": "yes", "reason": "ok", "statement": "a"}]})


class FakeModel:
    def __init__(self, reply=REPLY, fail=False):
        self.reply, self.fail = reply, fail

    async def ainvoke(self, messages):
        if self.fail:
            raise ValueError("boom")
        return AIMessage(content=self.reply)


def row(case_id="c1", **extra):
    return {"id": case_id, "question": "How long?", "history": [], "answer": "14 days.", "answerable": True,
            "reference_answer": "14 days.", "passages": [{"text": "Kept for 14 days."}], **extra}


def write_report(tmp_path, rows):
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"answers": {"cases": rows}}), encoding="utf-8")
    return path


def judge(**kw):
    return adapter.JudgeLLM(Judge(FakeModel(**kw), "fake/judge"))


def test_which_metrics_apply():
    names = list(adapter.METRICS)
    assert adapter.applicable(row(), names) == names
    assert adapter.applicable(row(passages=[]), names) == ["answer_relevancy", "correctness", "completeness", "style"]
    assert adapter.applicable(row(answerable=False), names) == ["faithfulness"]
    assert adapter.applicable(row(error="busy"), names) == []
    assert adapter.applicable(row(tags=["spreadsheet"]), names) == ["answer_relevancy", "correctness", "completeness", "style"]
    assert "completeness" not in adapter.applicable(row(reference_answer=None), names)
    assert "style" in adapter.applicable(row(reference_answer=None), names)
    assert "style" not in adapter.applicable(row(expected_route="chat"), names)
    assert adapter.APPLICATION_METRICS == ["correctness", "completeness", "style"] and len(adapter.RAG_METRICS) == 5
    assert "contextual_recall" not in adapter.applicable(row(reference_answer=None), names)


def test_follow_up_keeps_the_earlier_question():
    case = adapter.build_test_case(row(history=["What is a dead-letter queue?"]))
    assert "What is a dead-letter queue?" in case.input


def test_scores_every_metric_and_does_not_rescore(tmp_path):
    report = write_report(tmp_path, [row(), row("c2", error="busy")])
    llm = judge()
    result = adapter.score_report(report, llm, list(adapter.METRICS), log=lambda _: None)
    assert {n: e["score"] for n, e in result["cases"]["c1"].items()} == {n: 1.0 for n in adapter.METRICS}
    assert result["no_answer"] == ["c2"]
    again = judge()
    adapter.score_report(report, again, list(adapter.METRICS), log=lambda _: None)
    assert llm.calls > 0 and again.calls == 0


def test_stops_after_repeated_errors_then_retries_them(tmp_path):
    report = write_report(tmp_path, [row()])
    names = list(adapter.METRICS)
    stopped = adapter.score_report(report, judge(fail=True), names, log=lambda _: None)
    assert stopped["stopped"] and len(stopped["cases"]["c1"]) == adapter.STOP_AFTER_ERRORS
    done = adapter.score_report(report, judge(), names, log=lambda _: None)
    assert not done["stopped"] and all("score" in e for e in done["cases"]["c1"].values())


def test_two_judges_are_not_mixed(tmp_path):
    report = write_report(tmp_path, [row()])
    adapter.score_report(report, judge(), ["answer_relevancy"], log=lambda _: None)
    with pytest.raises(ValueError, match="two judges"):
        adapter.score_report(report, adapter.JudgeLLM(Judge(FakeModel(), "other/judge")), ["faithfulness"])


def test_latest_report_skips_runs_without_answers(tmp_path):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("deepeval_eval", Path(__file__).parents[1] / "evals" / "deepeval_eval.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.latest_report(tmp_path) is None
    for name, body in (("2026-01-01_1", {"answers": {"cases": []}}), ("2026-01-02_1", {"answers": {"cases": [1]}}),
                       ("2026-01-03_1", {"retrieval": {}}), ("research-2026-09-09", {"answers": {"cases": [1]}})):
        (tmp_path / name).mkdir()
        (tmp_path / name / "report.json").write_text(json.dumps(body), encoding="utf-8")
    assert script.latest_report(tmp_path).parent.name == "2026-01-02_1"


def test_g_eval_takes_one_call_and_reports_the_reason(tmp_path):
    reply = json.dumps({"score": 5, "reason": "Missing: the second engineer's | approval."})
    llm = judge(reply=reply)
    result = adapter.score_report(write_report(tmp_path, [row()]), llm, ["completeness"], log=lambda _: None)
    entry = result["cases"]["c1"]["completeness"]
    assert llm.calls == 1 and entry["score"] == 0.5 and "approval" in entry["reason"]
    assert "| c1 | completeness | 50% | Missing: the second engineer's / approval. |" in adapter.render(result, ["completeness"])
    result["cases"]["c1"] = {name: {"score": 0.9, "reason": f"small {name} slip"} for name in ("completeness", "style")}
    listed = adapter.render(result, ["completeness", "style"])
    assert "small completeness slip" in listed and "small style slip" not in listed
    result["cases"]["c1"] = {"completeness": entry}
    assert "| completeness | 50% | 0 of 1 | 1 | 0 |" in adapter.render(result, ["completeness"])
