"""
Run an eval dataset against a running server and build the report.

Two parts:

1. Retrieval (no answer model): each question goes to ``/api/documents/search``
   under up to four settings (baseline, +rewrite, +rerank, both), and the
   ranked passages are scored against the gold spans. This shows what query
   rewriting and the reranker each add, with exact numbers.
2. Answers: each question (after its history turns) goes through the real chat
   endpoint. Deterministic checks (route, required strings, citations,
   declining unanswerable questions) and, when a judge is set, the LLM judge
   (faithfulness, correctness, relevance, abstention).

Everything runs inside an "Eval: <dataset>" project, so the eval's files and
chats never mix with your own library.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from agentic_chatbot.evals import metrics
from agentic_chatbot.evals.client import EvalClient
from agentic_chatbot.evals.dataset import EvalCase, EvalDataset
from agentic_chatbot.evals.judge import Judge, JudgeResult

logger = logging.getLogger(__name__)

# name → (rewrite, rerank). None leaves the server's own setting.
ABLATION = {
    "baseline": (False, False),
    "+rewrite": (True, False),
    "+rerank": (False, True),
    "+rewrite +rerank": (True, True),
}
CONFIGURED = {"configured": (None, None)}
RETRIEVAL_KEYS = ("hit", "recall", "mrr", "ndcg")
STOP_AFTER_ERRORS = 5  # this many failed answers in a row means the models are unavailable
# Free tiers count tokens per minute, and an eval asks back to back: wait for the next minute and ask again.
BUSY_WAIT_SECONDS = 65
BUSY_RETRIES = 3
# Sent before measuring and thrown away. Not dataset questions: repeating one would hit the embedding cache
# and make that case look faster than it is.
WARMUP_QUESTIONS = (
    "Give a short overview of the uploaded documents.",
    "Which topics do these files cover?",
    "Summarise one rule from the documents.",
    "Which document mentions a time limit?",
    "Name one team that the documents mention.",
)


@dataclass
class RunOptions:
    retrieval: bool = True
    answers: bool = True
    ablation: bool = True
    k: int | None = None
    judge: Judge | None = None
    fresh: bool = False
    cleanup: bool = False
    keep_chats: bool = False
    limit: int | None = None
    tags: list[str] = field(default_factory=list)
    warmup: int = 0  # requests sent and discarded first, so cold-start time isn't counted
    # name -> (rewrite, rerank); overrides ``ablation`` (the CI gate pins one exact configuration)
    configs: dict[str, tuple[bool | None, bool | None]] | None = None


def _select(cases: list[EvalCase], opts: RunOptions) -> list[EvalCase]:
    if opts.tags:
        cases = [c for c in cases if set(c.tags) & set(opts.tags)]
    return cases[: opts.limit] if opts.limit else cases


def _groups(case: EvalCase) -> list[str]:
    return ["all", "follow-up" if case.is_follow_up else "standalone", *(f"tag:{t}" for t in case.tags)]


def _summarise_by_group(rows: list[tuple[EvalCase, dict[str, Any]]], keys: tuple[str, ...]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for case, scores in rows:
        if not scores:
            continue
        for g in _groups(case):
            groups.setdefault(g, []).append(scores)
    return {g: {"n": len(r), **metrics.aggregate(r, keys)} for g, r in groups.items()}


class EvalRunner:
    def __init__(self, client: EvalClient, dataset: EvalDataset, opts: RunOptions,
                 log: Callable[[str], None] = print):
        self.client = client
        self.dataset = dataset
        self.opts = opts
        self.log = log
        self.project_id: str | None = None
        self._loop = asyncio.new_event_loop()

    def _await(self, coro: Any) -> Any:
        return self._loop.run_until_complete(coro)

    # ── setup ─────────────────────────────────────────────────────────────────
    def prepare(self) -> None:
        name = f"Eval: {self.dataset.name}"
        self.project_id = self.client.project(name, fresh=self.opts.fresh)
        have = {d["name"] for d in self.client.documents(self.project_id)}
        for path in self.dataset.docs:
            if path.name in have:
                continue
            self.log(f"  indexing {path.name} …")
            started = time.perf_counter()
            doc = self.client.upload(path, self.project_id)
            self.log(f"  indexed {path.name}: {doc['chunks']} passages in {time.perf_counter() - started:.1f} s")

    # ── warm-up ───────────────────────────────────────────────────────────────
    def warm_up(self) -> dict[str, Any]:
        """Load models and open connections before anything is timed. Nothing here is scored or counted; the
        first request's time is kept on its own line, as what a user meets after a restart."""
        times: dict[str, list[int]] = {}
        errors = 0
        for i in range(self.opts.warmup):
            question = WARMUP_QUESTIONS[i % len(WARMUP_QUESTIONS)]
            self.log(f"  warm-up {i + 1}/{self.opts.warmup} (discarded)")
            if self.opts.retrieval:
                both = None if self.opts.configs or not self.opts.ablation else True
                try:
                    res = self.client.search(question, [], self.project_id, rewrite=both, rerank=both, k=self.opts.k)
                    times.setdefault("retrieval", []).append(res["elapsed_ms"])
                except Exception:  # noqa: BLE001 - a failed cold request is what warm-up is for
                    errors += 1
            if self.opts.answers:
                try:
                    res = self.client.chat(question, None, self.project_id)
                    if res["error"]:
                        errors += 1
                    else:
                        times.setdefault("answer", []).append(res["elapsed_ms"])
                    if res["conversation_id"] and not self.opts.keep_chats:
                        self.client.delete_conversation(res["conversation_id"])
                except Exception:  # noqa: BLE001
                    errors += 1
        return {"requests": self.opts.warmup, "errors": errors,
                "first_ms": {kind: values[0] for kind, values in times.items()}}

    # ── retrieval ─────────────────────────────────────────────────────────────
    def run_retrieval(self, cases: list[EvalCase]) -> dict[str, Any]:
        configs = self.opts.configs or (ABLATION if self.opts.ablation else CONFIGURED)
        scored_cases = [c for c in cases if c.gold]
        out: dict[str, Any] = {"k": self.opts.k, "cases_with_gold": len(scored_cases), "configs": {}}
        for name, (rewrite, rerank) in configs.items():
            self.log(f"  retrieval [{name}] …")
            rows, per_case, latencies = [], [], []
            for case in scored_cases:
                res = self.client.search(case.question, case.history, self.project_id,
                                         rewrite=rewrite, rerank=rerank, k=self.opts.k)
                scores = metrics.retrieval_scores(case.gold, res["passages"])
                latencies.append(res["elapsed_ms"])
                rows.append((case, scores))
                per_case.append({
                    "id": case.id, "search_query": res["search_query"], "rewritten": res["rewritten"],
                    "rewrite_failed": res.get("rewrite_failed"),
                    "reranked": res["reranked"], "elapsed_ms": res["elapsed_ms"], **scores,
                    "top": [{"rank": p["rank"], "source": p["source_name"], "chunk": p["chunk"],
                             "rerank_score": p.get("rerank_score"), "text": p["text"][:160]} for p in res["passages"][:3]],
                })
            out["configs"][name] = {
                "rewrite": rewrite, "rerank": rerank,
                # Questions whose rewrite fell back to the original (rate limit, timeout): the row under-counts
                # what rewriting does by this many questions.
                "rewrite_failures": sum(1 for c in per_case if c.get("rewrite_failed")),
                "summary": _summarise_by_group(rows, RETRIEVAL_KEYS),
                "latency_ms": {"p50": _percentile(latencies, 50), "p95": _percentile(latencies, 95)},
                "cases": per_case,
            }
        return out

    # ── answers ───────────────────────────────────────────────────────────────
    def run_answers(self, cases: list[EvalCase]) -> dict[str, Any]:
        rows = []
        failed_in_a_row = 0
        for i, case in enumerate(cases, start=1):
            self.log(f"  answer {i}/{len(cases)}: {case.id}")
            row = self._answer_case(case)
            # Only while the models were working until now: after a case fails for good (a daily limit), don't wait again.
            for attempt in range(1, BUSY_RETRIES + 1):
                if failed_in_a_row or "models are busy" not in (row.get("error") or ""):
                    break
                self.log(f"    models busy: waiting {BUSY_WAIT_SECONDS} s, then trying again ({attempt}/{BUSY_RETRIES})")
                time.sleep(BUSY_WAIT_SECONDS)
                row = self._answer_case(case)
            rows.append(row)
            error = row.get("error")
            failed_in_a_row = failed_in_a_row + 1 if error else 0
            if error:
                self.log(f"    failed: {error[:120]}")
            if failed_in_a_row >= STOP_AFTER_ERRORS and i < len(cases):
                self.log(f"  Stopping: the last {STOP_AFTER_ERRORS} answers all failed. {len(cases) - i} not asked.")
                break
        return {"summary": self._answer_summary(rows), "cases": rows}

    def _answer_case(self, case: EvalCase) -> dict[str, Any]:
        cid = None
        row: dict[str, Any] = {"id": case.id, "question": case.question, "history": case.history,
                               "expected_route": case.expected_route, "answerable": case.answerable,
                               "reference_answer": case.reference_answer, "tags": case.tags}
        try:
            for turn in case.history:  # replay earlier turns so the follow-up has a real conversation
                cid = self.client.chat(turn, cid, self.project_id)["conversation_id"]
            res = self.client.chat(case.question, cid, self.project_id)
            cid = res["conversation_id"]
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)
            return row
        finally:
            if cid and not self.opts.keep_chats:
                try:
                    self.client.delete_conversation(cid)
                except Exception:  # noqa: BLE001,S110
                    pass
        passages = self._passages(res["sources"])
        row.update({"route": res["route"], "answer": res["answer"], "elapsed_ms": res["elapsed_ms"],
                    "error": res["error"], "sources": res["sources"], "passages": passages})
        row["checks"] = self._checks(case, res, passages)
        if self.opts.judge and res["answer"]:
            row["judge"] = self._judge(case, res["answer"], passages, res["route"])
        return row

    def _passages(self, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Full text of the document passages the answer was given (sources carry only a snippet)."""
        out = []
        for s in sources:
            if s.get("kind") != "doc":
                continue
            full = None
            if s.get("doc_id") and s.get("chunk") is not None:
                full = self.client.passage(s["doc_id"], int(s["chunk"]))
            out.append({"index": s.get("index"), "source_name": s.get("title"), "page": s.get("page"),
                        "text": (full or {}).get("text") or s.get("snippet") or ""})
        return out

    @staticmethod
    def _checks(case: EvalCase, res: dict[str, Any], passages: list[dict[str, Any]]) -> dict[str, Any]:
        answer = res["answer"] or ""
        checks: dict[str, Any] = {}
        if case.expected_route:
            checks["route_ok"] = 1.0 if res["route"] == case.expected_route else 0.0
        if (inc := metrics.includes_all(answer, case.must_include)) is not None:
            checks["must_include"] = inc
        cite = metrics.citation_scores(answer, passages, case.gold)
        checks["cited"] = cite["cited"]
        for key in ("citations_valid", "citation_precision"):
            if cite.get(key) is not None:
                checks[key] = cite[key]
        if not case.answerable:
            checks["declined_heuristic"] = 1.0 if metrics.declined(answer) else 0.0
        if case.gold:
            checks.update({f"answer_{k}": v for k, v in metrics.retrieval_scores(case.gold, passages).items()
                           if k in ("hit", "recall")})
        return checks

    def _judge(self, case: EvalCase, answer: str, passages: list[dict[str, Any]], route: str | None) -> dict[str, Any]:
        judge = self.opts.judge
        assert judge is not None
        results: list[JudgeResult] = []
        if not case.answerable:
            results.append(self._await(judge.abstention(case.question, answer)))
        else:
            if passages:
                results.append(self._await(judge.faithfulness(case.question, answer, passages)))
            if case.reference_answer:
                results.append(self._await(judge.correctness(case.question, answer, case.reference_answer)))
            results.append(self._await(judge.relevance(case.question, answer)))
        return {r.metric: {"score": r.score, "verdict": r.verdict, "agreement": r.agreement, "detail": r.detail,
                           "runs": r.runs, "error": r.error} for r in results}

    @staticmethod
    def _answer_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
        ok = [r for r in rows if not r.get("error")]
        checks = [r.get("checks", {}) for r in ok]
        # The route is known even when the answer itself failed (a rate-limited model), so it still counts.
        checks += [{"route_ok": r["checks"]["route_ok"]} for r in rows
                   if r.get("error") and "route_ok" in (r.get("checks") or {})]
        judge_rows = [r.get("judge", {}) for r in ok]
        summary: dict[str, Any] = {
            "cases": len(rows),
            "errors": len(rows) - len(ok),
            **metrics.aggregate(checks, ("route_ok", "must_include", "citations_valid", "citation_precision",
                                         "declined_heuristic", "answer_hit", "answer_recall")),
            "latency_ms": {"p50": _percentile([r["elapsed_ms"] for r in ok], 50),
                           "p95": _percentile([r["elapsed_ms"] for r in ok], 95)},
        }
        judge_errors = sum(1 for j in judge_rows for v in j.values() if v.get("error") and v.get("score") is None)
        if judge_errors:
            summary["judge_errors"] = judge_errors
        if any(judge_rows):
            judged = {}
            for metric in ("faithfulness", "correctness", "relevance", "abstention"):
                vals = [j[metric] for j in judge_rows if metric in j and j[metric].get("score") is not None]
                if vals:
                    judged[metric] = {
                        "mean": metrics.mean(v["score"] for v in vals),
                        "n": len(vals),
                        "stability": metrics.mean(v.get("agreement") for v in vals),
                    }
            summary["judge"] = judged
        return summary

    # ── all together ──────────────────────────────────────────────────────────
    def run(self) -> dict[str, Any]:
        started = time.perf_counter()
        meta = self.client.meta()
        cases = _select(self.dataset.cases, self.opts)
        self.log(f"Dataset {self.dataset.name}: {len(cases)} cases, {len(self.dataset.docs)} documents")
        self.prepare()
        report: dict[str, Any] = {
            "dataset": self.dataset.name,
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "app": {"name": meta.get("app_name"), "version": meta.get("version"), "model": meta.get("model"),
                    "router_model": meta.get("router_model"), "knowledge_base": meta.get("knowledge_base")},
            "judge": {"model": self.opts.judge.label, "runs": self.opts.judge.runs} if self.opts.judge else None,
        }
        try:
            if self.opts.warmup > 0:
                report["warmup"] = self.warm_up()
            if self.opts.retrieval:
                self.log("Retrieval")
                report["retrieval"] = self.run_retrieval(cases)
            if self.opts.answers:
                self.log("Answers" + (f" (judge: {self.opts.judge.label})" if self.opts.judge else ""))
                report["answers"] = self.run_answers(cases)
        finally:
            if self.opts.cleanup and self.project_id:
                self.client.delete_project(self.project_id)
            self._loop.close()
        report["elapsed_s"] = round(time.perf_counter() - started, 1)
        return report


def _percentile(values: list[float], pct: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    idx = min(len(vals) - 1, max(0, round(pct / 100 * (len(vals) - 1))))
    return vals[idx]
