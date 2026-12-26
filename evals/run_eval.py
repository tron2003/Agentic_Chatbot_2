"""
Evaluate document Q&A against a running server.

    python evals/run_eval.py                                   # golden dataset, judge = your answer model
    python evals/run_eval.py --judge-provider openrouter --judge-model openai/gpt-oss-120b:free
    python evals/run_eval.py evals/datasets/mine --no-ablation --judge-runs 3
    python evals/run_eval.py --retrieval-only                  # fast: no answers, no judge

Start the server first (python run.py). Results go to evals/results/<time>/
(report.md to read, report.json with every detail). See evals/README.md.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("dataset", nargs="?",
                        help="Folder with cases.jsonl and docs/ (default: EVAL_DATASET in .env, else the golden dataset)")
    parser.add_argument("--url", default=os.getenv("EVAL_URL", "http://127.0.0.1:8001"), help="Server address")
    parser.add_argument("--api-key", default=os.getenv("EVAL_API_KEY"), help="If the server has API_KEYS set")
    parser.add_argument("--retrieval-only", action="store_true", help="Only score retrieval (no answers, no judge)")
    parser.add_argument("--answers-only", action="store_true", help="Skip the retrieval comparison")
    parser.add_argument("--no-ablation", action="store_true",
                        help="Score retrieval only with the server's settings, not all four combinations")
    parser.add_argument("--k", type=int, default=None, help="Passages per question (default: rag.k)")
    parser.add_argument("--no-judge", action="store_true", help="Deterministic checks only")
    parser.add_argument("--judge-provider", default=os.getenv("EVAL_JUDGE_PROVIDER"),
                        help="claude | openai | openrouter | ollama | local (default: the answer model)")
    parser.add_argument("--judge-model", default=os.getenv("EVAL_JUDGE_MODEL"), help="Model id for the judge")
    parser.add_argument("--judge-runs", type=int, default=1, help="Ask the judge N times to measure its stability")
    parser.add_argument("--limit", type=int, default=None, help="Only the first N cases")
    parser.add_argument("--warmup", type=int, default=3,
                        help="Requests sent and discarded first, so cold start isn't timed (default 3; 0 = off)")
    parser.add_argument("--tag", action="append", default=[], help="Only cases with this tag (repeatable)")
    parser.add_argument("--fresh", action="store_true", help="Re-create the eval project and re-index its documents")
    parser.add_argument("--cleanup", action="store_true", help="Delete the eval project afterwards")
    parser.add_argument("--keep-chats", action="store_true", help="Keep the eval's conversations (to read them in the UI)")
    parser.add_argument("--out", default=str(ROOT / "evals" / "results"), help="Where to write the report")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    from agentic_chatbot.core.settings import load_env_file

    load_env_file()  # judge API keys come from .env, like the server's
    from agentic_chatbot.evals.client import EvalClient, ServerError
    from agentic_chatbot.evals.dataset import DatasetError, load_dataset
    from agentic_chatbot.evals.judge import build_judge
    from agentic_chatbot.evals.report import render
    from agentic_chatbot.evals.runner import EvalRunner, RunOptions

    try:
        # Read after .env is loaded. A relative folder is relative to the project, wherever you run this from.
        chosen = args.dataset or os.getenv("EVAL_DATASET")
        dataset = load_dataset(ROOT / chosen if chosen else ROOT / "evals" / "datasets" / "golden")
    except DatasetError as exc:
        print(f"Dataset problem: {exc}")
        return 2

    judge = None
    if not (args.no_judge or args.retrieval_only):
        try:
            judge = build_judge(args.judge_provider, args.judge_model, runs=args.judge_runs)
        except Exception as exc:  # noqa: BLE001
            print(f"Couldn't set up the judge model: {getattr(exc, 'public_message', None) or exc}")
            return 2
        if not args.judge_provider:
            print("Note: the judge is the same model that writes the answers. Judges grade their own model more kindly;"
                  " pass --judge-provider/--judge-model for a different, stronger one.")

    client = EvalClient.connect(args.url, args.api_key)
    client.on_wait = lambda s: print(f"  (server rate limit: waiting {s:.0f} s; set RATE_LIMIT_PER_MINUTE=0 in .env "
                                     "while evaluating to skip this)")
    try:
        client.meta()
    except Exception as exc:  # noqa: BLE001
        print(f"Can't reach the server at {args.url} ({exc}). Start it with: python evals/serve_local.py")
        return 2

    opts = RunOptions(retrieval=not args.answers_only, answers=not args.retrieval_only, ablation=not args.no_ablation,
                      k=args.k, judge=judge, fresh=args.fresh, cleanup=args.cleanup, keep_chats=args.keep_chats,
                      limit=args.limit, tags=args.tag, warmup=max(0, args.warmup))
    try:
        report = EvalRunner(client, dataset, opts).run()
    except ServerError as exc:
        print(f"Server error: {exc}")
        return 1

    out = Path(args.out) / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    markdown = render(report)
    (out / "report.md").write_text(markdown, encoding="utf-8")
    print()
    print(markdown)
    print(f"\nSaved {out / 'report.md'} and report.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
