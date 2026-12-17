"""
Regression eval for Deep research reports, against a running server.

    python evals/research_eval.py                          # every case in evals/datasets/research
    python evals/research_eval.py --case nvidia-nov-2026-selloff
    python evals/research_eval.py --url https://reittia.onrender.com --api-key <key>

Each case asks one research question with Deep research on and scores the report:
facts it must cover, known mistakes it must not repeat, and how many claims the
claim check couldn't verify. No judge model is needed. Results go to
evals/results/research-<time>/ (report.md and report.json). Exit code 1 when a case fails,
so it can gate a release. See evals/README.md.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="?", default=str(ROOT / "evals" / "datasets" / "research" / "cases.jsonl"),
                        help="A cases.jsonl file (default: evals/datasets/research/cases.jsonl)")
    parser.add_argument("--url", default=os.getenv("EVAL_URL", "http://127.0.0.1:8001"), help="Server address")
    parser.add_argument("--api-key", default=os.getenv("EVAL_API_KEY"), help="If the server has API_KEYS set")
    parser.add_argument("--case", action="append", default=[], help="Only this case id (repeatable)")
    parser.add_argument("--keep-chats", action="store_true", help="Keep the conversations (to read them in the UI)")
    parser.add_argument("--out", default=str(ROOT / "evals" / "results"), help="Where to write the report")
    args = parser.parse_args()

    from agentic_chatbot.evals.client import EvalClient, ServerError
    from agentic_chatbot.evals.research import load_cases, markdown_report, score

    try:
        cases = load_cases(Path(args.cases))
    except (OSError, ValueError) as exc:
        print(f"Dataset problem: {exc}")
        return 2
    if args.case:
        cases = [c for c in cases if c.id in set(args.case)]
    if not cases:
        print("No cases to run.")
        return 2

    client = EvalClient.connect(args.url, args.api_key)
    client.on_wait = lambda s: print(f"  (server rate limit: waiting {s:.0f} s)")
    try:
        meta = client.meta()
    except Exception as exc:  # noqa: BLE001
        print(f"Can't reach the server at {args.url} ({exc}). Start it with: python run.py")
        return 2

    results = []
    for case in cases:
        print(f"- {case.id}: {case.question}")
        try:
            out = client.chat(case.question, mode=case.mode)
        except ServerError as exc:
            out = {"answer": "", "metadata": {}, "sources": [], "error": str(exc), "elapsed_ms": 0}
        result = score(case, out.get("answer") or "", out.get("metadata"))
        result.update(question=case.question, route=out.get("route"), sources=len(out.get("sources") or []),
                      elapsed_ms=out.get("elapsed_ms", 0), error=out.get("error"), answer=out.get("answer"),
                      model=(out.get("metadata") or {}).get("served_model") or (out.get("metadata") or {}).get("model"))
        if out.get("error"):
            result["passed"] = False
            result["failures"].append(f"error: {out['error']}")
        results.append(result)
        print(f"  {'pass' if result['passed'] else 'FAIL: ' + '; '.join(result['failures'])}"
              f" (coverage {result['coverage']:.0%}, {result.get('sources', 0)} sources,"
              f" {result.get('elapsed_ms', 0) / 1000:.0f} s)")
        if out.get("conversation_id") and not args.keep_chats:
            try:
                client.delete_conversation(out["conversation_id"])
            except Exception as exc:  # noqa: BLE001 - tidying up must never lose the results
                print(f"  (couldn't delete the eval's chat: {exc})")

    when = datetime.now()
    model = (meta.get("llm") or {}).get("main", {}).get("model") if isinstance(meta.get("llm"), dict) else None
    report_meta = {"when": when.strftime("%Y-%m-%d %H:%M"), "model": results[0].get("model") or model or "?",
                   "url": args.url}
    folder = Path(args.out) / ("research-" + when.strftime("%Y-%m-%d_%H%M%S"))
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "report.json").write_text(json.dumps({"meta": report_meta, "results": results}, indent=2,
                                                   ensure_ascii=False), encoding="utf-8")
    markdown = markdown_report(results, report_meta)
    (folder / "report.md").write_text(markdown, encoding="utf-8")
    print()
    print(markdown)
    print(f"Saved {folder / 'report.md'} and report.json")
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
