"""
Eval datasets: a folder with ``cases.jsonl`` (one question per line) and a
``docs/`` folder with the files the questions are about.

A case::

    {"id": "snap-1",
     "question": "How long are snapshots kept?",
     "history": ["What is Nimbus Ledger?"],          # earlier user turns (follow-ups)
     "expected_route": "rag",                        # chat | rag | agent (optional)
     "answerable": true,                             # false = the docs don't say; the bot should say so
     "reference_answer": "35 days by default ...",  # for the judge's correctness check
     "gold": [{"contains": "snapshots are kept for 35 days"}],  # passages that answer it
     "must_include": ["35 days"],                    # exact strings the answer must contain
     "tags": ["numbers", "follow-up"]}

``gold`` spans are short quotes from the source documents (5–15 words). A
retrieved passage counts as relevant when it contains the span, so labels keep
working when the chunk size changes. Add ``"source": "file.md"`` to a gold item
to also require the file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROUTES = {"chat", "rag", "agent"}


@dataclass
class GoldSpan:
    contains: str
    source: str | None = None


@dataclass
class EvalCase:
    id: str
    question: str
    history: list[str] = field(default_factory=list)
    expected_route: str | None = None
    answerable: bool = True
    reference_answer: str | None = None
    gold: list[GoldSpan] = field(default_factory=list)
    must_include: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

    @property
    def is_follow_up(self) -> bool:
        return bool(self.history)


@dataclass
class EvalDataset:
    name: str
    root: Path
    cases: list[EvalCase]
    docs: list[Path]


class DatasetError(ValueError):
    pass


def _case(raw: dict[str, Any], line: int) -> EvalCase:
    where = f"cases.jsonl line {line}"
    if not raw.get("id") or not raw.get("question"):
        raise DatasetError(f"{where}: every case needs an id and a question")
    route = raw.get("expected_route")
    if route is not None and route not in ROUTES:
        raise DatasetError(f"{where}: expected_route must be one of {sorted(ROUTES)}")
    gold = []
    for g in raw.get("gold") or []:
        if isinstance(g, str):
            g = {"contains": g}
        if not g.get("contains"):
            raise DatasetError(f"{where}: gold items need a 'contains' quote")
        gold.append(GoldSpan(contains=str(g["contains"]), source=g.get("source")))
    history = raw.get("history") or []
    if not all(isinstance(h, str) for h in history):
        raise DatasetError(f"{where}: history is a list of earlier user messages (strings)")
    return EvalCase(
        id=str(raw["id"]),
        question=str(raw["question"]),
        history=list(history),
        expected_route=route,
        answerable=bool(raw.get("answerable", True)),
        reference_answer=raw.get("reference_answer"),
        gold=gold,
        must_include=[str(s) for s in raw.get("must_include") or []],
        tags=[str(t) for t in raw.get("tags") or []],
    )


def load_dataset(path: str | Path) -> EvalDataset:
    root = Path(path)
    cases_file = root / "cases.jsonl" if root.is_dir() else root
    if not cases_file.is_file():
        raise DatasetError(f"No cases.jsonl in {root}")
    root = cases_file.parent
    cases, seen = [], set()
    for n, line in enumerate(cases_file.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DatasetError(f"cases.jsonl line {n}: not valid JSON ({exc.msg})") from exc
        case = _case(raw, n)
        if case.id in seen:
            raise DatasetError(f"cases.jsonl line {n}: duplicate id {case.id!r}")
        seen.add(case.id)
        cases.append(case)
    docs_dir = root / "docs"
    docs = sorted(p for p in docs_dir.iterdir() if p.is_file()) if docs_dir.is_dir() else []
    return EvalDataset(name=root.name, root=root, cases=cases, docs=docs)
