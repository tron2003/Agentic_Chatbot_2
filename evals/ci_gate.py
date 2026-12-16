"""
Retrieval quality gate: fail CI when document search gets worse than the recorded baseline.

Runs the app in-process (no server, no database, no LLM calls), indexes the sample dataset's documents with
the embeddings production uses (Gemini), asks each case's question through ``/api/documents/search`` with
query rewriting and reranking off, and scores Hit@k, Recall@k, MRR and nDCG@k against the gold passages.
Then compares with ``evals/baseline.json``: any metric more than ``tolerance`` below the baseline fails. Gemini's
embeddings are repeatable (two runs gave identical numbers), so the tolerance of 0.05 is one case in 20: one
question losing its passage passes, two fail.

Each run makes about 45 embedding calls. Give CI its own Gemini key (another Google project), so pushes never
spend production's ~1,000 free requests a day.

    python evals/ci_gate.py                 # compare (CI)
    python evals/ci_gate.py --update        # measure and write the baseline (after a deliberate change)

Needs ``GEMINI_API_KEY`` (from .env locally, a repository secret in CI). Without it the gate is skipped with a
warning, as it is when Gemini itself fails (rate limit, outage): an outside service being down shouldn't block a
merge. ``--strict`` fails in those cases too.

Why rewrite and rerank are off: rewriting calls an LLM (not repeatable) and the reranker is off on Render
(memory). What's gated is what production does: chunking, embeddings, the vector search and its filters.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

BASELINE = ROOT / "evals" / "baseline.json"
DATASET = ROOT / "evals" / "datasets" / "sample"
METRICS = ("hit", "recall", "mrr", "ndcg")
K = 5
TOLERANCE = 0.05

# Same isolation as the tests: nothing reaches a database, a bucket, email, tracing or the model picker.
ISOLATED = {
    "ENVIRONMENT": "development", "LLM_PROVIDER": "demo", "ROUTER_PROVIDER": "", "LLM_FALLBACK": "",
    "EMBEDDING_PROVIDER": "gemini", "ENABLE_MCP": "false", "SERVE_FRONTEND": "false", "DB_URI": "",
    "VECTOR_DB_URI": "", "WEB_SEARCH_PROVIDER": "off", "OLLAMA_AUTOSTART": "false", "RAG_RERANK": "false",
    "HEALTHCHECK_ON_START": "false", "API_KEYS": "", "AUTH_ENABLED": "false", "RATE_LIMIT_PER_MINUTE": "0",
    "DEMO_TOKEN_DELAY": "0", "LOG_LEVEL": "WARNING", "BREVO_API_KEY": "", "SMTP_HOST": "", "FILE_STORAGE": "local",
    "SUPABASE_URL": "", "SUPABASE_SERVICE_KEY": "", "TRACING": "off", "LANGSMITH_API_KEY": "",
    "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false", "WEBHOOK_URL": "",
    "INTEGRATIONS_CONFIG_PATH": str(ROOT / "tests" / "_no_integrations.yaml"),
}


class Skip(Exception):
    """The gate can't run here (no key, or the embedding service failed)."""


def measure(log: Any = print) -> dict[str, Any]:
    """Index the sample documents and score retrieval. Returns the numbers the baseline keeps."""
    with tempfile.TemporaryDirectory(prefix="reittia-gate-") as ws:
        os.environ.pop("JUNCTION_DOTENV_KEYS", None)
        os.environ.update(ISOLATED)
        os.environ.update({"WORKSPACE_DIR": ws, "MODEL_SELECTION_PATH": str(Path(ws) / "ms.json"),
                           "CONNECTIONS_PATH": str(Path(ws) / "conn.json")})
        from agentic_chatbot.core.settings import get_settings  # loads .env for whatever is still unset

        if not (os.getenv("GEMINI_API_KEY") or getattr(get_settings(), "gemini_api_key", "")):
            raise Skip("GEMINI_API_KEY is not set")

        from fastapi.testclient import TestClient

        from agentic_chatbot.api.app import create_app
        from agentic_chatbot.evals.client import EvalClient, ServerError
        from agentic_chatbot.evals.dataset import load_dataset
        from agentic_chatbot.evals.runner import EvalRunner, RunOptions

        dataset = load_dataset(DATASET)
        opts = RunOptions(answers=False, k=K, configs={"gate": (False, False)}, cleanup=True)
        started = time.perf_counter()
        try:
            with TestClient(create_app()) as http:
                report = EvalRunner(EvalClient(http), dataset, opts, log=log).run()
        except (ServerError, RuntimeError, KeyError) as exc:
            raise Skip(f"indexing or search failed: {str(exc)[:300]}") from exc

    from agentic_chatbot.core.settings import config_section

    gemini = config_section("embeddings").get("gemini") or {}
    gate = report["retrieval"]["configs"]["gate"]
    summary = gate["summary"]["all"]
    return {
        "dataset": report["dataset"], "k": K, "cases": summary["n"],
        "embeddings": f"gemini {gemini.get('model')} ({gemini.get('dimensions')} dims)",
        "metrics": {m: round(summary[m], 4) for m in METRICS if summary.get(m) is not None},
        "by_group": {g: {m: round(v[m], 4) for m in METRICS if v.get(m) is not None} | {"n": v["n"]}
                     for g, v in gate["summary"].items() if g != "all"},
        "latency_ms_p50": gate["latency_ms"]["p50"],
        "misses": [c["id"] for c in gate["cases"] if not c.get("hit")],
        "seconds": round(time.perf_counter() - started, 1),
    }


def compare(current: dict[str, Any], baseline: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(regressions, notes). A regression: a metric more than the tolerance below the baseline."""
    tolerance = float(baseline.get("tolerance", TOLERANCE))
    regressions, notes = [], []
    if current.get("k") != baseline.get("k") or current.get("cases") != baseline.get("cases"):
        notes.append(f"k or case count changed (now k={current.get('k')}, {current.get('cases')} cases; baseline "
                     f"k={baseline.get('k')}, {baseline.get('cases')} cases): run with --update if that's intended")
    for m in METRICS:
        now, base = current["metrics"].get(m), (baseline.get("metrics") or {}).get(m)
        if now is None or base is None:
            continue
        # Rounded: 0.9 - 0.05 is 0.8500000000000001 in floats, which would fail a drop of exactly the tolerance.
        drop = round(base - now, 4)
        if drop > tolerance:
            regressions.append(f"{m} fell from {base:.3f} to {now:.3f} (allowed {base - tolerance:.3f})")
        elif -drop > tolerance:
            notes.append(f"{m} improved from {base:.3f} to {now:.3f}: run with --update to raise the bar")
    new_misses = sorted(set(current.get("misses") or []) - set(baseline.get("misses") or []))
    if new_misses:
        notes.append("no gold passage in the top results for: " + ", ".join(new_misses))
    return regressions, notes


def render(current: dict[str, Any] | None, baseline: dict[str, Any] | None, regressions: list[str],
           notes: list[str], skipped: str = "") -> str:
    lines = ["### Retrieval gate", ""]
    if skipped:
        return "\n".join(lines + [f"Skipped: {skipped}.", ""])
    lines += [f"Dataset `{current['dataset']}`, {current['cases']} cases with gold passages, k={current['k']}, "
              "rewrite and rerank off.", "", "| metric | baseline | now |", "|---|---|---|"]
    for m in METRICS:
        base = (baseline or {}).get("metrics", {}).get(m)
        now = current["metrics"].get(m)
        lines.append(f"| {m}@{current['k']} | {'-' if base is None else f'{base:.3f}'} | "
                     f"{'-' if now is None else f'{now:.3f}'} |")
    lines += ["", f"Search p50 {current['latency_ms_p50']} ms; run took {current['seconds']} s.", ""]
    lines += [f"- FAIL: {r}" for r in regressions] + [f"- {n}" for n in notes]
    if not regressions:
        lines.append("Retrieval is at least as good as the baseline.")
    return "\n".join(lines) + "\n"


def _summary(text: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when retrieval quality drops below the baseline.")
    parser.add_argument("--update", action="store_true", help="measure and write evals/baseline.json")
    parser.add_argument("--strict", action="store_true", help="fail (not skip) without a key or on API errors")
    parser.add_argument("--baseline", default=str(BASELINE))
    args = parser.parse_args(argv)

    try:
        current = measure(log=lambda msg: print(msg, flush=True))
    except Skip as exc:
        print(f"::warning::Retrieval gate skipped: {exc}")
        _summary(render(None, None, [], [], skipped=str(exc)))
        return 1 if args.strict else 0

    path = Path(args.baseline)
    if args.update:
        old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        record = {**current, "tolerance": old.get("tolerance", TOLERANCE),
                  "measured_at": time.strftime("%Y-%m-%d")}
        record.pop("seconds", None)
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        print(render(current, old or None, [], []))
        print(f"Baseline written to {path}")
        return 0

    if not path.exists():
        print(f"::error::No baseline at {path}: run `python evals/ci_gate.py --update` and commit it.")
        return 1
    baseline = json.loads(path.read_text(encoding="utf-8"))
    regressions, notes = compare(current, baseline)
    text = render(current, baseline, regressions, notes)
    print(text)
    _summary(text)
    for r in regressions:
        print(f"::error::Retrieval regression: {r}")
    return 1 if regressions else 0


if __name__ == "__main__":
    raise SystemExit(main())
