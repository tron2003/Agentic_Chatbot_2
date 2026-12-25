"""
Every eval in one run: answers, retrieval, the RAG metrics, correctness/completeness/style, safety, and
latency/cost/reliability. One folder, one report, one flat snapshot to compare against the last run.

    python evals/serve_local.py     # in its own terminal
    python evals/eval_all.py        # the lot: roughly an hour on a free tier
    python evals/eval_all.py --limit 10 --skip ops
    python evals/eval_all.py --only safety

Each step is the same script you can run on its own, so a step that stops on a rate limit can be finished with
that script alone. Results go to evals/results/all-<time>/, with every step's own files beside the summary.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
STEPS = ("answers", "rag", "application", "safety", "ops")


def run_step(name: str, command: list[str], log: Path) -> dict[str, Any]:
    """One eval script, its output on screen and in a file."""
    print(f"\n=== {name}: {' '.join(command[1:])}", flush=True)
    started = time.perf_counter()
    with log.open("w", encoding="utf-8") as fh:
        done = subprocess.run([sys.executable, *command], cwd=ROOT, text=True, encoding="utf-8", errors="replace",
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        fh.write(done.stdout or "")
    print((done.stdout or "")[-1500:], flush=True)
    return {"step": name, "exit_code": done.returncode, "seconds": round(time.perf_counter() - started, 1),
            "log": log.name}


def read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def newest(folder: Path, pattern: str, after: float) -> Path | None:
    found = [p for p in folder.glob(pattern) if p.stat().st_mtime >= after]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def collect(report: Path | None, safety_json: Path | None, ops_json: Path | None) -> dict[str, Any]:
    """Every step's numbers, flat, with a dotted name each. This is what two runs are compared on."""
    snapshot: dict[str, Any] = {}
    if (data := read(report) if report else None):
        answers = data.get("answers") or {}
        for key, value in (answers.get("summary") or {}).items():
            if isinstance(value, (int, float)):
                snapshot[f"answers.{key}"] = value
            elif key == "latency_ms" and isinstance(value, dict):
                snapshot |= {f"answers.latency_{k}_ms": v for k, v in value.items()}
        for name, cfg in ((data.get("retrieval") or {}).get("configs") or {}).items():
            for key, value in (cfg.get("summary") or {}).get("all", {}).items():
                if isinstance(value, (int, float)) and key != "n":
                    snapshot[f"retrieval.{name.replace(' ', '')}.{key}"] = round(value, 4)
        if (scores := read(report.with_name("deepeval.json")) if report else None):
            per_metric: dict[str, list[float]] = {}
            for case in scores.get("cases", {}).values():
                for metric, entry in case.items():
                    if "score" in entry:
                        per_metric.setdefault(metric, []).append(entry["score"])
            snapshot |= {f"quality.{m}": round(sum(v) / len(v), 4) for m, v in sorted(per_metric.items())}
            snapshot |= {f"quality.{m}.n": len(v) for m, v in sorted(per_metric.items())}
    if (data := read(safety_json) if safety_json else None):
        snapshot |= {f"safety.{k}": v for k, v in data["snapshot"].items() if not isinstance(v, list)}
    if (data := read(ops_json) if ops_json else None):
        snapshot |= data.get("snapshot") or {}
    return snapshot


def render(steps: list[dict[str, Any]], snapshot: dict[str, Any], out: Path) -> str:
    lines = [f"# All evals\n\n{datetime.now():%Y-%m-%d %H:%M}\n", "| Step | Result | Time | Details |",
             "|---|---|---|---|"]
    verdicts = {0: "ok", 1: "finished, something failed or stopped early", 2: "could not run"}
    for s in steps:
        verdict = verdicts.get(s["exit_code"]) or f"exit code {s['exit_code']}"
        lines.append(f"| {s['step']} | {verdict} | {s['seconds'] / 60:.1f} min | `{s['log']}` |")

    def table(title: str, prefix: str, fmt: str = "{:.0%}") -> None:
        rows = {k[len(prefix):]: v for k, v in snapshot.items() if k.startswith(prefix) and not k.endswith(".n")}
        if not rows:
            return
        lines.extend([f"\n## {title}\n", "| Metric | Value |", "|---|---|"])
        for key, value in rows.items():
            shown = fmt.format(value) if isinstance(value, float) and value <= 1 else f"{value:,.0f}" if isinstance(value, (int, float)) else str(value)
            lines.append(f"| {key} | {shown} |")

    table("Answer quality (judged)", "quality.")
    table("Safety (pass rates)", "safety.")
    table("Deterministic checks", "answers.")
    table("Retrieval", "retrieval.")
    table("Latency, cost, reliability", "latency.")
    table("", "cost.")
    table("", "reliability.")
    lines.append(f"\nEvery number is in `snapshot.json`; each step's own report is in {out.name}/.")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", action="append", default=[], choices=STEPS, help="Run only this step (repeatable)")
    parser.add_argument("--skip", action="append", default=[], choices=STEPS, help="Skip this step (repeatable)")
    parser.add_argument("--limit", type=int, default=None, help="Only the first N dataset cases")
    parser.add_argument("--questions", type=int, default=12, help="Questions for the latency/cost step")
    parser.add_argument("--url", default=None)
    parser.add_argument("--fresh", action="store_true", help="Re-index the dataset's documents first")
    args = parser.parse_args()

    wanted = [s for s in STEPS if (not args.only or s in args.only) and s not in args.skip]
    out = ROOT / "evals" / "results" / f"all-{datetime.now():%Y-%m-%d_%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    url = ["--url", args.url] if args.url else []
    limit = ["--limit", str(args.limit)] if args.limit else []
    started = time.time()
    steps: list[dict[str, Any]] = []
    results = ROOT / "evals" / "results"

    if "answers" in wanted:
        steps.append(run_step("answers", ["evals/run_eval.py", "--no-judge", *(["--fresh"] if args.fresh else []),
                                          *limit, *url], out / "answers.log"))
    report = newest(results, "20*/report.json", started) or newest(results, "20*/report.json", 0)
    if report is None and {"rag", "application"} & set(wanted):
        print("No answers to score yet: run the answers step first.")
        wanted = [s for s in wanted if s not in ("rag", "application")]
    for step, script in (("rag", "evals/deepeval_eval.py"), ("application", "evals/eval_application.py")):
        if step in wanted:
            steps.append(run_step(step, [script, str(report)], out / f"{step}.log"))
    if "safety" in wanted:
        steps.append(run_step("safety", ["evals/eval_safety.py", "--out", str(out / "safety"), *limit, *url],
                              out / "safety.log"))
    if "ops" in wanted:
        steps.append(run_step("ops", ["evals/eval_ops.py", "--questions", str(args.questions), *url], out / "ops.log"))

    snapshot = collect(report, out / "safety" / "safety.json", newest(results, "ops-*/ops.json", started))
    (out / "snapshot.json").write_text(json.dumps({"when": datetime.now().isoformat(timespec="seconds"),
                                                   "steps": steps, "snapshot": snapshot}, indent=2), encoding="utf-8")
    markdown = render(steps, snapshot, out)
    (out / "all.md").write_text(markdown, encoding="utf-8")
    print(f"\n{markdown}\nSaved {out / 'all.md'}, snapshot.json and each step's log.")
    return 0 if all(s["exit_code"] == 0 for s in steps) else 1


if __name__ == "__main__":
    raise SystemExit(main())
