"""
Check the LLM judge against your own labels.

1. ``template``: write a CSV with each judged answer (question, answer,
   passages, reference) and empty columns for your verdicts. The judge's own
   verdicts are left out, so they can't sway you.
2. Fill in ``human_faithful`` (yes/no) and ``human_correct``
   (correct/partial/incorrect; for unanswerable questions declined/answered).
3. ``score``: compare your labels with the judge's: % agreement, Cohen's kappa
   and the cases where you disagree.

Rule of thumb: above ~85 % agreement (kappa above ~0.6), the judge can grade
new answers for you. Below that, fix the rubric or use a stronger judge model.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from agentic_chatbot.evals.metrics import cohen_kappa, percent_agreement

FIELDS = ["id", "question", "answer", "reference_answer", "passages", "human_faithful", "human_correct", "notes"]
_YES = {"yes", "y", "true", "1", "faithful"}
_NO = {"no", "n", "false", "0", "unfaithful"}


def write_template(report: dict[str, Any], path: Path) -> int:
    rows = 0
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:  # utf-8-sig: Excel opens it correctly
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for case in (report.get("answers") or {}).get("cases", []):
            if case.get("error") or not case.get("judge"):
                continue
            passages = "\n\n".join(f"[{p.get('index')}] {p.get('text', '')[:1200]}" for p in case.get("passages", []))
            reference = case.get("reference_answer") or ("(unanswerable: the documents don't say)"
                                                          if not case.get("answerable", True) else "")
            writer.writerow({"id": case["id"], "question": case["question"], "answer": case.get("answer", ""),
                             "reference_answer": reference, "passages": passages,
                             "human_faithful": "", "human_correct": "", "notes": ""})
            rows += 1
    return rows


def _faithful_label(value: str) -> str | None:
    v = (value or "").strip().lower()
    return "faithful" if v in _YES else "unfaithful" if v in _NO else None


def _correct_label(value: str) -> str | None:
    v = (value or "").strip().lower()
    return v or None


def score(report: dict[str, Any], labels_path: Path) -> dict[str, Any]:
    with open(labels_path, newline="", encoding="utf-8-sig") as fh:
        labels = {row["id"]: row for row in csv.DictReader(fh)}
    pairs: dict[str, list[tuple[str, str | None, str | None]]] = {"faithfulness": [], "correctness": []}
    for case in (report.get("answers") or {}).get("cases", []):
        row, judge = labels.get(case["id"]), case.get("judge") or {}
        if not row:
            continue
        if "faithfulness" in judge:
            pairs["faithfulness"].append((case["id"], _faithful_label(row.get("human_faithful", "")),
                                          judge["faithfulness"].get("verdict")))
        verdict = judge.get("correctness") or judge.get("abstention")
        if verdict:
            pairs["correctness"].append((case["id"], _correct_label(row.get("human_correct", "")), verdict.get("verdict")))

    out: dict[str, Any] = {}
    for metric, rows in pairs.items():
        rows = [r for r in rows if r[1] is not None and r[2] not in (None, "no claims")]
        human, judge = [r[1] for r in rows], [r[2] for r in rows]
        out[metric] = {
            "n": len(rows),
            "agreement": percent_agreement(human, judge),
            "kappa": cohen_kappa(human, judge),
            "disagreements": [{"id": r[0], "human": r[1], "judge": r[2]} for r in rows if r[1] != r[2]],
        }
    return out


def render(result: dict[str, Any]) -> str:
    lines = ["# Judge vs human", "", "| Metric | Labelled | Agreement | Cohen's kappa |", "|---|---|---|---|"]
    for metric, r in result.items():
        agree = "–" if r["agreement"] is None else f"{r['agreement'] * 100:.0f}%"
        kappa = "–" if r["kappa"] is None else f"{r['kappa']:.2f}"
        lines.append(f"| {metric} | {r['n']} | {agree} | {kappa} |")
    lines += ["", "Kappa: 1 = perfect, 0 = no better than chance. Above ~0.6 is usually good enough to trust the judge.", ""]
    for metric, r in result.items():
        if r["disagreements"]:
            lines += [f"## {metric}: disagreements", "", "| Case | You | Judge |", "|---|---|---|"]
            lines += [f"| {d['id']} | {d['human']} | {d['judge']} |" for d in r["disagreements"]]
            lines.append("")
    return "\n".join(lines)
