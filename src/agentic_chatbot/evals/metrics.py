"""
Deterministic metrics: no model involved, so the same answers always get the
same scores.

* Retrieval: does a retrieved passage contain a gold span? → hit@k, recall@k,
  MRR, nDCG@k.
* Answers: route accuracy, required strings, whether citations point at gold
  passages, whether an unanswerable question was declined.
* Judge vs human: % agreement and Cohen's kappa.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from agentic_chatbot.evals.dataset import GoldSpan

_WS = re.compile(r"\s+")
_TOKEN = re.compile(r"[a-z0-9]+(?:[.,][0-9]+)*%?")


_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.replace("’", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    text = text.replace("\u2010", "-").replace("\u2011", "-")  # typographic hyphens: models write KQ\u2011507
    return _WS.sub(" ", text).strip()


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(normalise(text))


def span_in(span: str, passage: str, min_overlap: float = 0.85) -> bool:
    """True when ``passage`` contains ``span``: exactly (after normalising), or nearly
    (≥ 85 % of the span's words in one window of the passage, in case the PDF text
    extraction split or merged a word)."""
    s, p = normalise(span), normalise(passage)
    if not s:
        return False
    if s in p:
        return True
    want = tokens(span)
    have = tokens(passage)
    if not want or len(have) < len(want) * min_overlap:
        return False
    need = Counter(want)
    width = len(want) + 2
    for start in range(0, max(1, len(have) - width + 1)):
        window = Counter(have[start:start + width])
        hit = sum(min(c, window[w]) for w, c in need.items())
        if hit / len(want) >= min_overlap:
            return True
    return False


def passage_matches(gold: GoldSpan, passage: dict[str, Any]) -> bool:
    if gold.source and normalise(gold.source) != normalise(str(passage.get("source_name") or "")):
        return False
    return span_in(gold.contains, str(passage.get("text") or ""))


def relevance(gold: Sequence[GoldSpan], passages: Sequence[dict[str, Any]]) -> list[list[int]]:
    """For each passage (in rank order), the indexes of the gold spans it contains."""
    return [[i for i, g in enumerate(gold) if passage_matches(g, p)] for p in passages]


def retrieval_scores(gold: Sequence[GoldSpan], passages: Sequence[dict[str, Any]], k: int | None = None) -> dict[str, Any]:
    """hit@k, recall@k, MRR and nDCG@k for one question. Empty gold → nothing to score."""
    if not gold:
        return {}
    ranked = list(passages)[:k] if k else list(passages)
    rel = relevance(gold, ranked)
    first = next((rank for rank, found in enumerate(rel, start=1) if found), None)
    covered = {i for found in rel for i in found}
    # nDCG with binary relevance: a passage counts once, if it holds any gold span not seen higher up.
    seen: set[int] = set()
    dcg = 0.0
    for rank, found in enumerate(rel, start=1):
        new = set(found) - seen
        if new:
            dcg += 1 / math.log2(rank + 1)
            seen |= new
    ideal = sum(1 / math.log2(r + 1) for r in range(1, min(len(gold), len(ranked) or 1) + 1))
    return {
        "hit": 1.0 if first else 0.0,
        "recall": len(covered) / len(gold),
        "mrr": 1 / first if first else 0.0,
        "ndcg": dcg / ideal if ideal else 0.0,
        "first_relevant_rank": first,
        "relevant_ranks": [rank for rank, found in enumerate(rel, start=1) if found],
    }


def mean(values: Iterable[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def aggregate(rows: Sequence[dict[str, Any]], keys: Sequence[str]) -> dict[str, float | None]:
    return {key: mean(r.get(key) for r in rows if key in r) for key in keys}


# ── answer checks ─────────────────────────────────────────────────────────────

_CITATION = re.compile(r"\[(\d{1,2})\](?!\()")
_DECLINE = re.compile(
    r"(not (?:mentioned|stated|covered|specified|included|found|provided|described|in (?:the|your) (?:documents?|passages?|files?))"
    r"|(?:doesn't|does not|don't|do not|didn't|did not) (?:say|mention|specify|contain|include|cover|state|have|provide|appear)"
    r"|no (?:information|mention|details?|passages?) (?:about|on|regarding|for)"
    r"|(?:couldn't|could not|can't|cannot|unable to) (?:find|locate|determine|answer)"
    r"|isn't (?:mentioned|covered|stated|specified|in)"
    r"|there is no (?:information|mention))",
    re.I,
)


def includes_all(answer: str, required: Sequence[str]) -> float | None:
    """Share of the required strings that appear in the answer (case- and spacing-insensitive)."""
    if not required:
        return None
    text = normalise(answer)
    return sum(1 for r in required if _includes(text, normalise(r))) / len(required)


def _includes(text: str, required: str) -> bool:
    """A bare number must stand on its own: "4" is not found in "2026", "3.4" or the citation "[4]"."""
    if not _NUMBER.fullmatch(required):
        return required in text
    text = _CITATION.sub(" ", text)
    return re.search(rf"(?<![\w.,-]){re.escape(required)}(?![\w-]|[.,]\d)", text) is not None


def cited_indexes(answer: str) -> list[int]:
    return sorted({int(n) for n in _CITATION.findall(answer or "")})


def citation_scores(answer: str, sources: Sequence[dict[str, Any]], gold: Sequence[GoldSpan]) -> dict[str, Any]:
    """Do the answer's [n] markers point at real sources, and at gold passages?"""
    cited = cited_indexes(answer)
    by_index = {int(s["index"]): s for s in sources if s.get("index") is not None}
    valid = [n for n in cited if n in by_index]
    out: dict[str, Any] = {"cited": cited, "citations_valid": (len(valid) / len(cited)) if cited else None}
    if gold and valid:
        good = [n for n in valid if any(passage_matches(g, by_index[n]) for g in gold)]
        out["citation_precision"] = len(good) / len(valid)
    return out


def declined(answer: str) -> bool:
    """Heuristic: does the answer say the documents don't contain this? (The judge checks it more carefully.)"""
    return bool(_DECLINE.search(answer or ""))


# ── agreement ─────────────────────────────────────────────────────────────────

def cohen_kappa(a: Sequence[Any], b: Sequence[Any]) -> float | None:
    """Agreement between two raters beyond what chance would give (1 = perfect, 0 = chance level)."""
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    if not pairs:
        return None
    n = len(pairs)
    observed = sum(1 for x, y in pairs if x == y) / n
    ca, cb = Counter(x for x, _ in pairs), Counter(y for _, y in pairs)
    expected = sum(ca[label] * cb[label] for label in set(ca) | set(cb)) / (n * n)
    if expected >= 1.0:
        return 1.0 if observed == 1.0 else 0.0
    return (observed - expected) / (1 - expected)


def percent_agreement(a: Sequence[Any], b: Sequence[Any]) -> float | None:
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    return sum(1 for x, y in pairs if x == y) / len(pairs) if pairs else None
