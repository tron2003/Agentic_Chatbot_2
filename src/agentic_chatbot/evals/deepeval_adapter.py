"""
DeepEval's five RAG metrics, judged by the app's own model providers.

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
)
from deepeval.models import DeepEvalBaseLLM  # noqa: E402
from deepeval.test_case import LLMTestCase  # noqa: E402

from agentic_chatbot.evals.judge import Judge  # noqa: E402
from agentic_chatbot.utils.message_builder import message_text  # noqa: E402
from agentic_chatbot.utils.structured import parse_json_model  # noqa: E402

# name -> (metric class, extra arguments, needs passages, needs a reference answer)
METRICS: dict[str, tuple[type, dict[str, Any], bool, bool]] = {
    "answer_relevancy": (AnswerRelevancyMetric, {}, False, False),
    # Count only claims the passages back up, not merely claims they don't contradict (DeepEval's default).
    "faithfulness": (FaithfulnessMetric, {"penalize_ambiguous_claims": True}, True, False),
    "contextual_relevancy": (ContextualRelevancyMetric, {}, True, False),
    "contextual_precision": (ContextualPrecisionMetric, {}, True, True),
    "contextual_recall": (ContextualRecallMetric, {}, True, True),
}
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
            metric = cls(model=llm, async_mode=False, include_reason=False, **extra)
            try:
                metric.measure(build_test_case(row), _show_indicator=False)
                entry: dict[str, Any] = {"score": metric.score}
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
    lines = [f"# DeepEval scores\n\nJudge: {result['judge']}\n", "| Metric | Mean | Scored | Errors |", "|---|---|---|---|"]
    for name in names:
        entries = [c[name] for c in result["cases"].values() if name in c]
        scores = [e["score"] for e in entries if "score" in e]
        mean = f"{sum(scores) / len(scores):.0%}" if scores else "–"
        lines.append(f"| {name} | {mean} | {len(scores)} | {len(entries) - len(scores)} |")
    if result.get("no_answer"):
        lines.append(f"\nNot scored, the app gave no answer: {', '.join(result['no_answer'])}")
    if result.get("stopped"):
        lines.append(f"\n**Stopped early** after repeated errors: {result['stopped']}\nRun the same command again later.")
    return "\n".join(lines) + "\n"
