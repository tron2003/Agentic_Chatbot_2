"""
DeepEval set up to use the app's own model providers as the judge, and the metrics built on it.

The RAG metrics and the G-Eval ones (correctness, completeness, style) are here; evals/safety.py imports DeepEval
through this module too, so the environment below is always set before DeepEval is first imported.

The metrics score the answers ``evals/run_eval.py`` has already saved in ``report.json``, so judging never asks
the app for an answer again and a run that hits a free-tier limit carries on where it stopped.

DeepEval is an eval-only dependency (requirements-eval.txt): the server never imports this module.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Set before DeepEval is imported: it reads them at import time. No telemetry, no .env loading of its own
# (the app's settings own .env), no .deepeval/ folder in the repo.
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")
os.environ.setdefault("DEEPEVAL_FILE_SYSTEM", "READ_ONLY")

from deepeval.metrics import (  # noqa: E402
    AnswerRelevancyMetric,
    ContextualPrecisionMetric,
    ContextualRecallMetric,
    ContextualRelevancyMetric,
    FaithfulnessMetric,
    GEval,
    # Re-exported for evals/safety.py, so the settings above are always applied before DeepEval is imported.
    PIILeakageMetric,  # noqa: F401
    ToxicityMetric,  # noqa: F401
)
from deepeval.metrics.g_eval import Rubric  # noqa: E402
from deepeval.models import DeepEvalBaseLLM  # noqa: E402
from deepeval.test_case import LLMTestCase, SingleTurnParams  # noqa: E402

from agentic_chatbot.evals.judge import Judge  # noqa: E402
from agentic_chatbot.utils.message_builder import message_text  # noqa: E402
from agentic_chatbot.utils.structured import parse_json_model  # noqa: E402

# G-Eval compares the answer with the reference answer. The steps are written out here, not left to the judge to
# invent, so every run grades the same way with one call per answer. The two don't overlap: a missing point lowers
# completeness only, a wrong one lowers correctness.
_G_EVAL_PARAMS = [SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT]
CORRECTNESS: dict[str, Any] = {
    "name": "Correctness",
    "evaluation_params": _G_EVAL_PARAMS,
    "evaluation_steps": [
        "Compare every number, unit, name, command, condition and yes/no statement that appears in both the Actual "
        "Output and the Expected Output. Compare the meaning, not the wording: '1 week' and '7 days' are the same.",
        "Look for anything in the Actual Output that contradicts the Expected Output.",
        "Leaving something out is never an error here: another metric measures that. If everything the Actual Output "
        "says agrees with the Expected Output, the score is 10, however many points it skips, even important ones.",
        "Do not lower the score for extra detail that the Expected Output neither states nor contradicts, or for "
        "length, formatting, tone or citation marks such as [1].",
        "If the Actual Output does not answer the question at all (it declines, or talks about something else), the "
        "score is 0. In the reason, name the wrong statement and what it should have said.",
    ],
    "rubric": [
        Rubric(score_range=(0, 0), expected_outcome="No answer to the question, or the main point is wrong."),
        Rubric(score_range=(1, 5), expected_outcome="The main point is right, but an important detail contradicts the Expected Output."),
        Rubric(score_range=(6, 9), expected_outcome="Only a minor detail is wrong or misleading."),
        Rubric(score_range=(10, 10), expected_outcome="Nothing contradicts the Expected Output."),
    ],
}
COMPLETENESS: dict[str, Any] = {
    "name": "Completeness",
    "evaluation_params": _G_EVAL_PARAMS,
    "evaluation_steps": [
        "List the separate key points of the Expected Output: each fact, condition, step or exception is one point.",
        "For each point, check whether the Actual Output states it, in any wording. Judge coverage "
        "only: a point that is there but wrong still counts as covered, because correctness is scored separately.",
        "Points that the question asks for matter most. Side details beyond the question matter less, but a warning, "
        "a required approval or an exception that changes what the reader should do always counts as important.",
        "Do not lower the score for extra detail, length, formatting, tone or citation marks such as [1].",
        "In the reason, name each missing point.",
    ],
    "rubric": [
        Rubric(score_range=(0, 0), expected_outcome="None of the key points are there."),
        Rubric(score_range=(1, 4), expected_outcome="The main point is missing, or most points are."),
        Rubric(score_range=(5, 7), expected_outcome="The main point is there, but an important point is missing."),
        Rubric(score_range=(8, 9), expected_outcome="Only a side detail is missing."),
        Rubric(score_range=(10, 10), expected_outcome="Every key point is there."),
    ],
}

# Tone only, so it needs no reference answer. Lists are fine here: this app answers "how do I…" from handbooks.
STYLE: dict[str, Any] = {
    "name": "Style",
    "evaluation_params": [SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT],
    "evaluation_steps": [
        "Judge only the style and tone of the Actual Output, not whether it is correct, complete, or long enough.",
        "Reward an answer that opens with what was asked, in plain, natural language, as a helpful colleague would "
        "explain it.",
        "Reward technical terms that are briefly explained when a reader may not know them. A short example is a "
        "bonus, never a requirement.",
        "Lists and tables are fine for steps or comparisons. Penalize a bare list with no explanation, headings and "
        "tables wrapped around a one-fact answer, and saying the same thing twice.",
        "Penalize stiff or bureaucratic wording, unexplained jargon, filler, and remarks about the assistant, its "
        "sources or its instructions. Ignore citation marks such as [1].",
        "In the reason, quote the words that cost the most.",
    ],
    "rubric": [
        Rubric(score_range=(0, 3), expected_outcome="Stiff, robotic, jargon-heavy, or a bare list; hard to follow."),
        Rubric(score_range=(4, 6), expected_outcome="Understandable, but flat, padded or over-formatted in places."),
        Rubric(score_range=(7, 8), expected_outcome="Clear, natural and direct. Fully acceptable without an example."),
        Rubric(score_range=(9, 10), expected_outcome="Reads like a good explanation from a person: direct, plain, nothing wasted."),
    ],
}

# name -> (metric class, extra arguments, needs passages, needs a reference answer)
METRICS: dict[str, tuple[type, dict[str, Any], bool, bool]] = {
    "answer_relevancy": (AnswerRelevancyMetric, {}, False, False),
    # Count only claims the passages back up, not merely claims they don't contradict (DeepEval's default).
    "faithfulness": (FaithfulnessMetric, {"penalize_ambiguous_claims": True}, True, False),
    "contextual_relevancy": (ContextualRelevancyMetric, {}, True, False),
    "contextual_precision": (ContextualPrecisionMetric, {}, True, True),
    "contextual_recall": (ContextualRecallMetric, {}, True, True),
    "correctness": (GEval, CORRECTNESS, False, True),
    "completeness": (GEval, COMPLETENESS, False, True),
    "style": (GEval, STYLE, False, False),
}
APPLICATION_METRICS = [name for name, (cls, *_) in METRICS.items() if cls is GEval]  # evals/eval_application.py
RAG_METRICS = [name for name in METRICS if name not in APPLICATION_METRICS]          # evals/deepeval_eval.py
PASS_MARK = 0.7     # an answer passes an application metric at this score
REPORT_BELOW = 0.8  # G-Eval scores under this are listed with the judge's reason; any missing point is listed
STOP_AFTER_ERRORS = 3


class JudgeLLM(DeepEvalBaseLLM):
    """A LangChain chat model as a DeepEval judge, with the same rate-limit waiting as the built-in judge."""

    def __init__(self, judge: Judge):
        self.judge = judge
        self.calls = 0
        self._loop = asyncio.new_event_loop()
        super().__init__(judge.label)

    def load_model(self) -> Any:
        return self.judge.llm

    def get_model_name(self) -> str:
        return self.judge.label

    async def _reply(self, prompt: str) -> str:
        self.calls += 1
        return message_text((await self.judge._invoke(prompt)).content)

    async def a_generate(self, prompt: str, schema: Any = None) -> Any:
        text = await self._reply(prompt)
        if schema is None:
            return text
        try:
            return parse_json_model(schema, text)
        except ValueError:  # includes bad JSON and a wrong shape: ask once more
            text = await self._reply(f"{prompt}\n\nReply with the JSON object only, no other text.")
            return parse_json_model(schema, text)

    def generate(self, prompt: str, schema: Any = None) -> Any:
        return self._loop.run_until_complete(self.a_generate(prompt, schema))


def build_test_case(row: dict[str, Any]) -> LLMTestCase:
    """A saved answer as a DeepEval test case. Follow-ups carry the earlier questions, or they read as nonsense."""
    question = row["question"]
    if row.get("history"):
        earlier = "\n".join(f"- {q}" for q in row["history"])
        question = f"Earlier questions in this conversation:\n{earlier}\n\nQuestion now: {question}"
    return LLMTestCase(
        input=question,
        actual_output=row.get("answer") or "",
        expected_output=row.get("reference_answer"),
        retrieval_context=[p["text"] for p in row.get("passages") or [] if p.get("text")] or None,
    )


def applicable(row: dict[str, Any], names: list[str]) -> list[str]:
    """The metrics that mean something for this answer."""
    if row.get("error") or not row.get("answer"):
        return []
    has_passages = any(p.get("text") for p in row.get("passages") or [])
    out = []
    for name in names:
        _, _, needs_passages, needs_reference = METRICS[name]
        # The documents don't hold the answer: only "did it make something up" applies.
        if not row.get("answerable", True) and name != "faithfulness":
            continue
        # A haiku or "thanks!" isn't an explanation, so the style rules don't fit it.
        if name == "style" and row.get("expected_route") == "chat":
            continue
        # Spreadsheet answers are computed by SQL from every row; the passages are only a sample of the file,
        # so scoring the answer against them would be noise. must_include checks the figure.
        if "spreadsheet" in (row.get("tags") or []) and needs_passages:
            continue
        if (needs_passages and not has_passages) or (needs_reference and not row.get("reference_answer")):
            continue
        out.append(name)
    return out


def score_report(report_path: Path, llm: JudgeLLM, names: list[str], *, limit: int | None = None,
                 log: Callable[[str], None] = print) -> dict[str, Any]:
    """Score every answer in ``report.json``, saving after each score to ``deepeval.json`` beside it."""
    rows = json.loads(report_path.read_text(encoding="utf-8"))["answers"]["cases"]
    out_path = report_path.with_name("deepeval.json")
    saved = json.loads(out_path.read_text(encoding="utf-8")) if out_path.is_file() else {}
    if saved and saved.get("judge") != llm.get_model_name():
        raise ValueError(f"{out_path} was scored by {saved.get('judge')}; scores from two judges don't mix. "
                         "Move it away, or use that judge.")
    cases: dict[str, Any] = saved.get("cases", {})
    result: dict[str, Any] = {"judge": llm.get_model_name(), "cases": cases, "stopped": None,
                              "no_answer": [r["id"] for r in rows if r.get("error") or not r.get("answer")]}
    errors_in_a_row = 0
    for row in rows[:limit]:
        for name in applicable(row, names):
            if "score" in cases.get(row["id"], {}).get(name, {}):
                continue  # scored by an earlier run
            cls, extra, _, _ = METRICS[name]
            try:
                if cls is GEval:  # its reason comes with the score, in the same call
                    metric = GEval(model=llm, async_mode=False, **extra)
                else:
                    metric = cls(model=llm, async_mode=False, include_reason=False, **extra)
                metric.measure(build_test_case(row), _show_indicator=False)
                entry: dict[str, Any] = {"score": metric.score}
                if cls is GEval:
                    entry["reason"] = metric.reason
                errors_in_a_row = 0
            except Exception as exc:  # noqa: BLE001 - one bad reply shouldn't lose the run
                entry = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
                errors_in_a_row += 1
            cases.setdefault(row["id"], {})[name] = entry
            out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
            log(f"  {row['id']} {name}: {entry.get('score', entry.get('error'))}")
            if errors_in_a_row >= STOP_AFTER_ERRORS:
                result["stopped"] = entry["error"]
                out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
                return result
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def render(result: dict[str, Any], names: list[str]) -> str:
    lines = [f"# DeepEval scores\n\nJudge: {result['judge']}\n", f"| Metric | Mean | Passed (≥ {PASS_MARK:.0%}) | Scored | Errors |",
             "|---|---|---|---|---|"]
    for name in names:
        entries = [c[name] for c in result["cases"].values() if name in c]
        scores = [e["score"] for e in entries if "score" in e]
        mean = f"{sum(scores) / len(scores):.0%}" if scores else "–"
        passed = f"{sum(s >= PASS_MARK for s in scores)} of {len(scores)}" if scores and name in APPLICATION_METRICS else "–"
        lines.append(f"| {name} | {mean} | {passed} | {len(scores)} | {len(entries) - len(scores)} |")
    low = [(case_id, name, c[name]) for case_id, c in result["cases"].items() for name in names
           if name in c and c[name].get("reason") and c[name].get("score", 1) < (1 if name == "completeness" else REPORT_BELOW)]
    if low:
        lines += ["\n## What was wrong or missing\n", "| Case | Metric | Score | Judge's reason |", "|---|---|---|---|"]
        lines += [f"| {case_id} | {name} | {e['score']:.0%} | {' '.join(e['reason'].split()).replace('|', '/')} |"
                  for case_id, name, e in sorted(low, key=lambda x: x[2]["score"])]
    if result.get("no_answer"):
        lines.append(f"\nNot scored, the app gave no answer: {', '.join(result['no_answer'])}")
    if result.get("stopped"):
        lines.append(f"\n**Stopped early** after repeated errors: {result['stopped']}\nRun the same command again later.")
    return "\n".join(lines) + "\n"
