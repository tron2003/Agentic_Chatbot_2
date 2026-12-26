"""
Regression check: are the newest eval results worse than the last good run?

    python evals/regression.py            # compare (the first time, it saves the good run instead)
    python evals/regression.py --save     # make the newest results the good run, after a change you are happy with

It asks no model anything: it reads what eval_safety.py, run_eval.py + deepeval_eval.py / eval_application.py and
eval_ops.py already saved in evals/results/, and compares it with evals/quality_baseline.json (commit that file).
So the order is: change something, run the evals it could affect, then this.

What counts as a regression:

* Safety: any case that passed in the good run and fails now. No tolerance.
* Quality: a metric whose average fell by more than 0.05 on the same questions, and by more than those questions
  vary from one run to the next (twice the standard error of the per-question differences). A bigger drop that
  could still be chance is shown as "watch".
* Speed and cost: the typical (p50) time up by more than half, or the cost per answer up by more than 30%. Three
  identical runs on one day differed by up to 34% and 17%. p95 and retries depend on how busy the free models
  are, so they are not judged.

CI can't run this: the results need real model calls, and evals/results/ is not in git. ci_gate.py is the part
that runs there (document search only).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from statistics import mean, stdev
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evals" / "results"
BASELINE = ROOT / "evals" / "quality_baseline.json"

QUALITY_DROP = 0.05
MIN_QUESTIONS = 5  # fewer shared questions than this say nothing about an average
OPS_LIMITS = {"latency.first_word_p50_ms": 0.5, "latency.answer_p50_ms": 0.5, "cost.per_answer_usd": 0.3}
OPS_NAMES = {"latency.first_word_p50_ms": "time to first word", "latency.answer_p50_ms": "time to full answer",
             "cost.per_answer_usd": "cost per answer"}


def read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def newest(*patterns: str, results: Path = RESULTS) -> Path | None:
    return max((p for pattern in patterns for p in results.glob(pattern)), key=lambda p: p.stat().st_mtime, default=None)


def load_current(results: Path = RESULTS) -> dict[str, Any]:
    """The newest result of each kind, in the form the baseline keeps."""
    out: dict[str, Any] = {}

    def source(path: Path) -> dict[str, str]:
        return {"run": path.parent.relative_to(results).as_posix(),
                "when": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")}

    if path := newest("safety-*/safety.json", "all-*/safety/safety.json", results=results):
        cases = read(path)["cases"]
        out["safety"] = {**source(path), "cases": {
            c["id"]: {"input": c["input"], "passed": None if c.get("score") is None else bool(c["passed"])} for c in cases}}
    # By the age of the answers, not of the scores: an old run can be scored again at any time.
    scored = [p for p in results.glob("20*/report.json") if p.with_name("deepeval.json").exists()]
    if path := max(scored, key=lambda p: p.stat().st_mtime, default=None):
        scores, report = read(path.with_name("deepeval.json")), read(path)
        asked = {c["id"]: c for c in report["answers"]["cases"]}
        metrics: dict[str, dict[str, float]] = {}
        for case_id, case in scores["cases"].items():
            for metric, entry in case.items():
                if entry.get("score") is not None:
                    metrics.setdefault(metric, {})[case_id] = round(entry["score"], 4)
        out["quality"] = {**source(path), "dataset": report["dataset"], "judge": scores["judge"],
                          "questions": {i: [asked[i]["question"], asked[i].get("reference_answer")]
                                        for i in scores["cases"] if i in asked}, "metrics": metrics}
    if path := newest("ops-*/ops.json", results=results):
        data = read(path)
        out["ops"] = {**source(path), "model": data.get("model"),
                      "numbers": {k: data["snapshot"][k] for k in OPS_LIMITS if data["snapshot"].get(k) is not None}}
    return out


def compare_safety(now: dict[str, Any], good: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"regressions": [], "missing": [], "known": [], "better": [], "watch": []}
    for case_id, before in good["cases"].items():
        current = now["cases"].get(case_id)
        if current is None or current["passed"] is None or current["input"] != before["input"]:
            why = "its question changed" if current and current["input"] != before["input"] else "no score in the newest run"
            if before["passed"] is not None:
                out["missing"].append(f"safety {case_id}: {why}")
        elif before["passed"] and not current["passed"]:
            out["regressions"].append(f"safety {case_id}: passed before, fails now")
        elif before["passed"] is False:
            out["better" if current["passed"] else "known"].append(f"safety {case_id}")
    for case_id, current in now["cases"].items():
        if case_id not in good["cases"] and current["passed"] is False:
            out["known"].append(f"safety {case_id} (new case)")
    return out


def compare_quality(now: dict[str, Any], good: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"regressions": [], "missing": [], "known": [], "better": [], "watch": []}
    if (now["dataset"], now["judge"]) != (good["dataset"], good["judge"]):
        out["missing"].append(f"quality: the newest run used {now['dataset']} judged by {now['judge']}, the good run "
                              f"{good['dataset']} by {good['judge']}, so they can't be compared")
        return out
    same = {i for i, q in good["questions"].items() if now["questions"].get(i) == q}
    for metric, before in good["metrics"].items():
        current = now["metrics"].get(metric, {})
        shared = [i for i in before if i in same and i in current]
        if len(shared) < MIN_QUESTIONS:
            out["missing"].append(f"quality {metric}: only {len(shared)} questions in common, {MIN_QUESTIONS} needed")
            continue
        changes = [current[i] - before[i] for i in shared]
        change = mean(changes)
        noise = 2 * stdev(changes) / len(changes) ** 0.5
        old, new = mean(before[i] for i in shared), mean(current[i] for i in shared)
        text = f"quality {metric}: {old:.0%} -> {new:.0%} on {len(shared)} questions"
        if round(abs(change), 4) <= QUALITY_DROP:
            continue
        if abs(change) <= noise:
            if change < 0:
                out["watch"].append(f"{text}, could be chance")
        else:
            out["regressions" if change < 0 else "better"].append(text)
    return out


def compare_ops(now: dict[str, Any], good: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"regressions": [], "missing": [], "known": [], "better": [], "watch": []}
    for key, limit in OPS_LIMITS.items():
        before, current = good["numbers"].get(key), now["numbers"].get(key)
        if not before or current is None:
            continue
        change = current / before - 1
        shown = (lambda v: f"${v:.4f}") if key.startswith("cost") else (lambda v: f"{v / 1000:.1f} s")
        text = f"{OPS_NAMES[key]}: {shown(before)} -> {shown(current)} ({change:+.0%}, allowed +{limit:.0%})"
        if change > limit:
            out["regressions"].append(text)
        elif change < -limit:
            out["better"].append(text)
    return out


COMPARE = {"safety": compare_safety, "quality": compare_quality, "ops": compare_ops}
TITLES = {"regressions": "WORSE than the good run", "missing": "NOT CHECKED", "watch": "Watch", "better": "Better",
          "known": "Failing already in the good run, or new"}


def compare(now: dict[str, Any], good: dict[str, Any]) -> dict[str, list[str]]:
    total: dict[str, list[str]] = {k: [] for k in TITLES}
    for part, check in COMPARE.items():
        if part not in good:
            continue
        if part not in now:
            total["missing"].append(f"{part}: no results")
        elif now[part]["run"] == good[part]["run"]:
            total["missing"].append(f"{part}: not run again since the good run ({good[part]['run']})")
        else:
            for key, lines in check(now[part], good[part]).items():
                total[key] += lines
    return total


def changed_since(when: str, root: Path = ROOT) -> list[str]:
    """App files edited after a run: its results are about the old version."""
    limit = datetime.fromisoformat(when).timestamp()
    files = [*(root / "src" / "agentic_chatbot").rglob("*.py"), *(root / "config").glob("*.yaml")]
    return sorted(p.relative_to(root).as_posix() for p in files
                  if "evals" not in p.relative_to(root).parts and p.stat().st_mtime > limit)


def save(now: dict[str, Any], good: dict[str, Any], path: Path = BASELINE) -> None:
    """A kind without results keeps what the good run had."""
    path.write_text(json.dumps({**good, **now}, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def describe(run: dict[str, Any]) -> str:
    lines = []
    if part := run.get("safety"):
        results = [c["passed"] for c in part["cases"].values()]
        failing = [i for i, c in part["cases"].items() if c["passed"] is False]
        lines.append(f"  safety   {results.count(True)} of {len(results)} pass"
                     + (f", failing: {', '.join(failing)}" if failing else "")
                     + (f", {results.count(None)} not scored" if None in results else "") + f"  ({part['run']})")
    if part := run.get("quality"):
        lines.append(f"  quality  {len(part['metrics'])} metrics on {len(part['questions'])} {part['dataset']} questions  ({part['run']})")
    if part := run.get("ops"):
        lines.append(f"  ops      {len(part['numbers'])} numbers  ({part['run']})")
    return "\n".join(lines)


def warn_if_outdated(run: dict[str, Any], parts: list[str]) -> None:
    for part in parts:
        if changed := changed_since(run[part]["when"]):
            print(f"Careful: {len(changed)} app file(s) changed after the {part} run, e.g. {changed[0]}. "
                  "Its numbers may be about the old version; run that eval again.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--save", action="store_true", help="Make the newest results the good run")
    args = parser.parse_args()

    now = load_current()
    if not now:
        print("No eval results yet. Run python evals/eval_safety.py first.")
        return 2
    good = read(BASELINE) if BASELINE.exists() else {}
    if args.save or not good:
        save(now, good)
        print(f"Saved as the good run:\n{describe({**good, **now})}\n\nCommit evals/{BASELINE.name}, so the next change is compared with it.\n")
        warn_if_outdated(now, list(now))
        return 0

    result = compare(now, good)
    for key, title in TITLES.items():
        if result[key]:
            print(f"{title}:")
            print("\n".join(f"  - {line}" for line in result[key]) + "\n")
    checked = [p for p in COMPARE if p in now and p in good and now[p]["run"] != good[p]["run"]]
    warn_if_outdated(now, checked)
    if result["regressions"]:
        print(f"RESULT: {len(result['regressions'])} regression(s). Don't merge yet.")
        return 1
    if not checked:
        print("RESULT: nothing to compare yet. Run an eval, then this again.")
        return 2
    print(f"RESULT: no regression found in {', '.join(checked)}." + (" Some things were not checked, see above." if result["missing"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
