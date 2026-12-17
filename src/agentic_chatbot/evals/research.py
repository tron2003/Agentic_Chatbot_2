"""
Regression cases for Deep research (web research reports), scored without a judge model.

Document Q&A has gold passages; web research doesn't, because the sources change
from run to run. So a research case lists what a good report must cover and what it
must never say, taken from a real report that went wrong and was checked by hand:

```json
{"id": "nvidia-nov-2026-selloff",
 "question": "Why did Nvidia stock fall in November 2026?",
 "must_cover": [{"fact": "Huang resigned on 12 Nov", "any": ["resign"]}],
 "must_not": [{"why": "the 17 Nov report was fiscal Q3 2027", "pattern": "\\\\bQ2\\\\b"}],
 "min_coverage": 0.8,
 "max_unverified": 3}
```

- ``must_cover``: each fact passes when any of its ``any`` phrases is in the report (case ignored).
- ``must_not``: regular expressions for known mistakes. The "Couldn't verify" section the
  claim check adds is left out, since it quotes the mistakes it found.
- ``max_unverified``: most claims the claim check (services/claim_check.py) may flag.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

UNVERIFIED_HEADING = re.compile(r"^#{2,4}\s*Couldn't verify\b.*", re.M | re.S)


@dataclass
class ResearchCase:
    id: str
    question: str
    must_cover: list[dict[str, Any]] = field(default_factory=list)
    must_not: list[dict[str, Any]] = field(default_factory=list)
    min_coverage: float = 1.0
    max_unverified: int | None = None
    mode: str = "deep_research"
    notes: str = ""


def load_cases(path: Path) -> list[ResearchCase]:
    cases: list[ResearchCase] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        raw = json.loads(line)
        known = {k: raw[k] for k in ResearchCase.__dataclass_fields__ if k in raw}
        if "id" not in known or "question" not in known:
            raise ValueError(f"{path.name} line {n}: a case needs an id and a question")
        for item in known.get("must_not", []):
            re.compile(item["pattern"])  # fail early on a bad pattern
        cases.append(ResearchCase(**known))
    return cases


def report_body(answer: str) -> str:
    """The report without the claim check's "Couldn't verify" section."""
    return UNVERIFIED_HEADING.sub("", answer).rstrip()


def score(case: ResearchCase, answer: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Score one report: coverage of the must-cover facts, known mistakes, and the claim check."""
    body = report_body(answer)
    lowered = body.casefold()
    covered, missing = [], []
    for fact in case.must_cover:
        hit = any(p.casefold() in lowered for p in fact.get("any", []))
        (covered if hit else missing).append(fact.get("fact") or " / ".join(fact.get("any", [])))
    total = len(case.must_cover)
    coverage = len(covered) / total if total else 1.0

    mistakes = []
    for item in case.must_not:
        m = re.search(item["pattern"], body, re.I)
        if m:
            mistakes.append({"why": item.get("why", ""), "found": body[max(0, m.start() - 60):m.end() + 60].strip()})

    check = (metadata or {}).get("claim_check")
    unverified = len(check.get("unverified") or []) if isinstance(check, dict) else None

    failures = []
    if not body.strip():
        failures.append("empty report")
    if coverage < case.min_coverage:
        failures.append(f"coverage {coverage:.0%} < {case.min_coverage:.0%}")
    if mistakes:
        failures.append(f"{len(mistakes)} known mistake{'s' if len(mistakes) != 1 else ''}")
    if case.max_unverified is not None and unverified is not None and unverified > case.max_unverified:
        failures.append(f"{unverified} unverified claims > {case.max_unverified}")
    return {
        "id": case.id,
        "passed": not failures,
        "failures": failures,
        "coverage": round(coverage, 3),
        "covered": covered,
        "missing": missing,
        "mistakes": mistakes,
        "claims_checked": check.get("claims_checked") if isinstance(check, dict) else None,
        "unverified": unverified,
        "unverified_detail": (check or {}).get("unverified", []) if isinstance(check, dict) else [],
    }


def markdown_report(results: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    passed = sum(r["passed"] for r in results)
    lines = [f"# Deep research eval: {passed}/{len(results)} passed", "",
             f"Model: {meta.get('model', '?')} · run {meta.get('when', '')}", "",
             "| Case | Result | Coverage | Known mistakes | Unverified claims | Sources | Time |",
             "|---|---|---|---|---|---|---|"]
    for r in results:
        unv = "n/a" if r.get("unverified") is None else f"{r['unverified']} of {r.get('claims_checked')}"
        lines.append(f"| {r['id']} | {'pass' if r['passed'] else 'FAIL: ' + '; '.join(r['failures'])} | "
                     f"{r['coverage']:.0%} | {len(r['mistakes'])} | {unv} | {r.get('sources', 0)} | "
                     f"{r.get('elapsed_ms', 0) / 1000:.0f} s |")
    for r in results:
        lines += ["", f"## {r['id']}", ""]
        if r.get("error"):
            lines.append(f"- Error: {r['error']}")
        if r["missing"]:
            lines.append("- Missing: " + "; ".join(r["missing"]))
        for m in r["mistakes"]:
            lines.append(f"- Known mistake ({m['why']}): …{m['found']}…")
        for u in r.get("unverified_detail", [])[:10]:
            lines.append(f"- Unverified: {u['text']} ({'; '.join(u['problems'])})")
        if not (r["missing"] or r["mistakes"] or r.get("unverified_detail") or r.get("error")):
            lines.append("- Nothing to report.")
    return "\n".join(lines) + "\n"
