"""
Score saved eval answers with DeepEval's five RAG metrics. (Correctness, completeness, style: eval_application.py.)

    pip install -r requirements-eval.txt
    python evals/run_eval.py --no-judge   # 1. answers to the golden set (server running)
    python evals/deepeval_eval.py         # 2. scores the newest report (no server needed)

Scores are saved after every call to ``deepeval.json`` beside the report; run the same command again to carry
on after a free-tier limit. See evals/README.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def latest_report(results: Path) -> Path | None:
    """The newest run_eval report that has answers. Other runs (research-..., retrieval only) are passed over."""
    for path in sorted(results.glob("20*/report.json"), reverse=True):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("answers"):
                return path
        except ValueError:
            continue
    return None


def main(group: str = "RAG_METRICS", description: str | None = __doc__) -> int:
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", nargs="?", help="report.json written by evals/run_eval.py (default: the newest one)")
    parser.add_argument("--judge-provider", default=None,
                        help="gemini | groq | openrouter | claude | openai | ollama (default: EVAL_JUDGE_PROVIDER, else gemini)")
    parser.add_argument("--judge-model", default=os.getenv("EVAL_JUDGE_MODEL"))
    parser.add_argument("--metric", action="append", help="Only this metric (repeatable), e.g. --metric faithfulness")
    parser.add_argument("--limit", type=int, default=None, help="Only the first N answers")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    from agentic_chatbot.core.settings import load_env_file

    load_env_file()  # judge API keys come from .env, like the server's
    try:
        from agentic_chatbot.evals import deepeval_adapter
        from agentic_chatbot.evals.deepeval_adapter import METRICS, JudgeLLM, render, score_report
    except ImportError as exc:
        print(f"{exc}. Install the eval dependencies: pip install -r requirements-eval.txt")
        return 2
    from agentic_chatbot.evals.judge import build_judge

    provider = args.judge_provider or os.getenv("EVAL_JUDGE_PROVIDER") or "gemini"
    names = args.metric or list(getattr(deepeval_adapter, group))
    if unknown := [n for n in names if n not in METRICS]:
        print(f"Unknown metric {unknown[0]!r}. Choose from: {', '.join(METRICS)}")
        return 2
    report = Path(args.report) if args.report else latest_report(ROOT / "evals" / "results")
    if report is None or not report.is_file():
        print(f"No such report: {report}" if report else "No report yet. Run: python evals/run_eval.py --no-judge")
        return 2
    print(f"Scoring {report}")
    try:
        llm = JudgeLLM(build_judge(provider, args.judge_model or os.getenv("EVAL_JUDGE_MODEL")))
        result = score_report(report, llm, names, limit=args.limit)
    except Exception as exc:  # noqa: BLE001
        print(f"Couldn't score the report: {getattr(exc, 'public_message', None) or exc}")
        return 2
    markdown = render(result, names)
    # The file keeps every metric scored so far, whichever command scored it.
    scored = [n for n in METRICS if any(n in case for case in result["cases"].values())]
    report.with_name("deepeval.md").write_text(render(result, scored), encoding="utf-8")
    print(f"\n{markdown}\n{llm.calls} judge calls this run. Saved {report.with_name('deepeval.md')}")
    return 1 if result["stopped"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
