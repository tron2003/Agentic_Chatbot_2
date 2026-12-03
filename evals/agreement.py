"""
Check the LLM judge against your own labels.

    python evals/agreement.py template evals/results/<run>/report.json
        → writes labels.csv next to the report: fill in human_faithful (yes/no)
          and human_correct (correct/partial/incorrect, or declined/answered)
    python evals/agreement.py score evals/results/<run>/report.json
        → compares your labels with the judge: agreement, Cohen's kappa, disagreements
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["template", "score"])
    parser.add_argument("report", help="report.json from evals/run_eval.py")
    parser.add_argument("--labels", help="Labels CSV (default: labels.csv next to the report)")
    args = parser.parse_args()

    from agentic_chatbot.evals.agreement import render, score, write_template

    report_path = Path(args.report)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    labels = Path(args.labels) if args.labels else report_path.with_name("labels.csv")

    if args.command == "template":
        if labels.exists():
            print(f"{labels} already exists; delete it first or pass --labels.")
            return 1
        n = write_template(report, labels)
        print(f"Wrote {n} answers to {labels}. Fill in human_faithful and human_correct, then run:\n"
              f"  python evals/agreement.py score {report_path}")
        return 0

    if not labels.exists():
        print(f"No labels at {labels}. Run the template command first.")
        return 1
    result = score(report, labels)
    markdown = render(result)
    report_path.with_name("agreement.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
