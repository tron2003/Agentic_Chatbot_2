"""
Can the app run quickly, cheaply and without failing? Latency, cost and reliability, measured on the running server.

    python evals/serve_local.py     # in its own terminal
    python evals/eval_ops.py        # 12 questions, about 6 minutes

No judge is used. Requests are spaced out, as one person would send them; back to back, Groq's free limit would be
all you measure. Targets, prices and the exchange rate are at the top of src/agentic_chatbot/evals/ops.py.
Saves ops.md and ops.json (flat numbers, to compare runs) in evals/results/ops-<time>/.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--questions", type=int, default=12)
    parser.add_argument("--pause", type=float, default=20, help="Seconds between questions (default 20)")
    parser.add_argument("--answers-per-day", type=int, default=1000, help="For the monthly cost (default 1000)")
    parser.add_argument("--url", default="http://127.0.0.1:8001")
    parser.add_argument("--api-key", default=os.getenv("EVAL_API_KEY"))
    args = parser.parse_args()

    from agentic_chatbot.core.settings import load_env_file

    load_env_file()  # EVAL_DATASET
    from agentic_chatbot.evals import ops
    from agentic_chatbot.evals.client import EvalClient, ServerError
    from agentic_chatbot.evals.dataset import DatasetError, load_dataset
    from agentic_chatbot.evals.runner import EvalRunner, RunOptions

    try:
        dataset = load_dataset(ROOT / (os.getenv("EVAL_DATASET") or "evals/datasets/golden"))
    except DatasetError as exc:
        print(f"Dataset problem: {exc}")
        return 2
    client = EvalClient.connect(args.url, args.api_key)
    try:
        app = client.meta().get("model")
    except Exception as exc:  # noqa: BLE001
        print(f"Can't reach the server at {args.url} ({exc}). Start it with: python evals/serve_local.py")
        return 2

    runner = EvalRunner(client, dataset, RunOptions(retrieval=False, warmup=2))
    try:
        runner.prepare()
    except ServerError as exc:
        print(f"Server error: {exc}")
        return 1
    warmup = runner.warm_up()
    rows = []
    cases = ops.pick_questions(dataset.cases, max(1, args.questions))
    for i, case in enumerate(cases, start=1):
        time.sleep(args.pause)
        row = ops.ask(client, case, runner.project_id)
        rows.append(row)
        print(f"  {i}/{len(cases)} {case.id}: " + (
            f"first word {(row['first_word_ms'] or 0) / 1000:.1f} s, full answer {row['answer_ms'] / 1000:.1f} s"
            + (f", {row['tries']} tries" if row["tries"] > 1 else "") if row["ok"] else f"FAILED: {row['errors'][-1][:100]}"))

    numbers = ops.snapshot(rows, args.answers_per_day)
    markdown = ops.render(rows, numbers, args.answers_per_day)
    out = ROOT / "evals" / "results" / f"ops-{datetime.now():%Y-%m-%d_%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "ops.md").write_text(markdown, encoding="utf-8")
    (out / "ops.json").write_text(json.dumps({"model": app, "warmup": warmup, "answers_per_day": args.answers_per_day,
                                              "snapshot": numbers, "requests": rows}, indent=2, ensure_ascii=False),
                                  encoding="utf-8")
    print(f"\n{markdown}\nSaved {out / 'ops.md'} and ops.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
