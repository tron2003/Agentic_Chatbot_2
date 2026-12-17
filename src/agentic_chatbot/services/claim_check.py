"""Claim check for Deep research reports: are the report's figures in the sources it cites?

The report writer is told to use only its numbered sources, but small models still
round, guess or relabel (a fiscal Q3 report written up as "Q2 earnings"). This check
runs after the report is written, with no model call, so it is fast, free and gives
the same verdict every time:

1. Split the report into claims: sentences, bullet points and table rows.
2. Find each claim's citations: ``[3](url)``, ``[3]``, ``[2, 5]`` and ``[Source 2, 3]``.
   A sentence without one borrows the next citation in the same paragraph, since
   writers often cite once at the end of a paragraph.
3. Pull out the checkable parts: numbers (prices, percentages, counts, days) and
   quarter labels (Q1-Q4).
4. A number is supported when a cited source has the same number at the claim's
   precision ($149 matches 148.80; 9% matches 9.3%), within 1%, or within 5% when
   the claim is hedged ("about", "~", "nearly"). A quarter is supported when a cited
   source names the same quarter ("Q3" or "third quarter").

What it can't do: judge claims without numbers ("the leadership shock was the main
cause"), or notice a number that is in the source but means something else there.
Those need an LLM judge; this check is the cheap first line.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

# ── citations ────────────────────────────────────────────────────────────────
_LINKED = re.compile(r"\[(\d{1,3})\]\((?:https?://|/)[^)\s]*\)")
_BARE = re.compile(r"\[(?:sources?\s*)?(\d{1,3}(?:\s*(?:,|and|&|-|–|‑)\s*\d{1,3})*)\](?!\()", re.I)
_LINK_TEXT = re.compile(r"\[([^\]]*)\]\((?:https?://|/)[^)\s]*\)")  # other Markdown links: keep their text

# ── figures ──────────────────────────────────────────────────────────────────
_NUMBER = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?![\w])")
_QUARTER = re.compile(r"\b(?:fiscal\s+)?Q([1-4])\b", re.I)
_ORDINAL = {"1": "first", "2": "second", "3": "third", "4": "fourth"}
_HEDGE = re.compile(r"(?:~|≈|\babout|\baround|\broughly|\bnearly|\balmost|\bapproximately|\bsome|\bover|\bmore than"
                    r"|\bas much as|\bup to|\bclose to)\s*[$€£₹]?\s*$", re.I)
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?"
          r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_LIST_SEP = r"\s*(?:,|and|&)\s*"
_DAY_AFTER_MONTH = re.compile(rf"\b{_MONTH}\s*(?:\d{{1,2}}{_LIST_SEP})*$", re.I)  # "Nov 12", "Nov 5, 9, 12"
_DAY_BEFORE_MONTH = re.compile(rf"(?:{_LIST_SEP}\d{{1,2}})*\s*{_MONTH}", re.I)  # "12 Nov", "5, 9 and 12 Nov"
_DASH = "[-–—‑‐]"  # hyphen-minus, en and em dash, non-breaking and Unicode hyphen
_UNIT = re.compile(r"\s?(%|percent|per cent|bps?\b|basis points|x\b|[kmb]n?\b|trillion|billion|million)", re.I)
# Numbers that are part of a name: "S&P 500", "Nasdaq-100", "FTSE 100", "Russell 2000", "Nifty 50".
_INDEX_NAME = re.compile(r"\b(?:S&P|Nasdaq|FTSE|Russell|Nikkei|Stoxx|CAC|DAX|ASX|Sensex|Nifty|Dow Jones|Hang Seng)"
                         r"(?:\s+Composite)?\s*-?\s*$", re.I)
_LIST_MARKER = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z*\"'(\[])")


@dataclass
class Problem:
    figure: str
    reason: str  # "not_in_sources" | "no_citation" | "bad_citation"
    cited: list[int] = field(default_factory=list)

    def describe(self) -> str:
        if self.reason == "no_citation":
            return f"{self.figure}: no source cited"
        if self.reason == "bad_citation":
            return f"cites {self.figure}, which isn't one of the sources"
        refs = ", ".join(f"[{n}]" for n in self.cited)
        return f"{self.figure}: not found in {refs}"


@dataclass
class Claim:
    text: str
    cited: list[int]
    figures: list[str]
    problems: list[Problem] = field(default_factory=list)


@dataclass
class CheckResult:
    claims: list[Claim] = field(default_factory=list)

    @property
    def checked(self) -> list[Claim]:
        return [c for c in self.claims if c.figures or any(p.reason == "bad_citation" for p in c.problems)]

    @property
    def flagged(self) -> list[Claim]:
        return [c for c in self.claims if c.problems]

    def summary(self) -> dict[str, Any]:
        checked, flagged = self.checked, self.flagged
        return {
            "claims_checked": len(checked),
            "claims_supported": len(checked) - len([c for c in flagged if c in checked]),
            "figures_checked": sum(len(c.figures) for c in checked),
            "unverified": [{"text": _short(c.text), "problems": [p.describe() for p in c.problems]} for c in flagged],
        }


# ── parsing ──────────────────────────────────────────────────────────────────

def _citations(text: str) -> list[int]:
    found: list[int] = [int(n) for n in _LINKED.findall(text)]
    for group in _BARE.findall(text):
        parts = re.split(r"\s*(?:,|and|&)\s*", group)
        for part in parts:
            if re.fullmatch(rf"\d+\s*{_DASH}\s*\d+", part):
                a, b = (int(x) for x in re.split(rf"\s*{_DASH}\s*", part))
                if 0 < b - a < 10:
                    found.extend(range(a, b + 1))
                    continue
            found.extend(int(x) for x in re.findall(r"\d+", part))
    return list(dict.fromkeys(found))


def _strip_citations(text: str) -> str:
    text = _LINKED.sub(" ", text)
    text = _BARE.sub(" ", text)
    return _LINK_TEXT.sub(r"\1", text)


def _claims(report: str) -> list[tuple[str, list[int]]]:
    """The report as (claim, citations): sentences of prose, bullet points and table rows.

    Headings and code are skipped. A sentence without a citation borrows the next
    one's in the same paragraph, since writers often cite once at a paragraph's end.
    """
    out: list[tuple[str, list[int]]] = []
    in_code = False
    for raw in report.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line or line.startswith("#"):
            continue
        if line.startswith("|"):
            if not re.fullmatch(r"\|?[\s:|-]+\|?", line):  # skip the |---|---| row
                out.append((line, _citations(line)))
            continue
        parts = [p for p in _SENTENCE_END.split(_LIST_MARKER.sub("", line)) if p.strip()]
        cites = [_citations(p) for p in parts]
        later: list[int] = []
        for i in range(len(cites) - 1, -1, -1):
            if cites[i]:
                later = cites[i]
            else:
                cites[i] = list(later)
        out.extend(zip(parts, cites, strict=True))
    return out


def _figures(text: str) -> list[tuple[str, float, int, bool]]:
    """(as written, value, decimals, hedged) for each number worth checking."""
    clean = _strip_citations(text)
    out: list[tuple[str, float, int, bool]] = []
    for m in _NUMBER.finditer(clean):
        whole, frac = m.group(1), m.group(2) or ""
        value = float(whole.replace(",", "") + ("." + frac if frac else ""))
        before = clean[max(0, m.start() - 30):m.start()]
        after = clean[m.end():m.end() + 30]
        unit = _UNIT.match(after)
        money = bool(re.search(r"[$€£₹]\s*$", before))
        if not frac and not unit and not money and _INDEX_NAME.search(before):
            continue  # "S&P 500" names an index; it isn't a figure
        if not frac and not unit and not money:
            if 1900 <= value <= 2100:
                continue  # a year: dates are written too many ways to check reliably
            if value < 10:
                continue  # small counts ("4 sources", "2 rounds") aren't worth flagging
            if value <= 31 and (_DAY_AFTER_MONTH.search(before) or _DAY_BEFORE_MONTH.match(after)):
                continue  # a day: "Nov 12", "12 Nov", "Nov 5, 9 and 12"
            if re.match(rf"\s*{_DASH}\s*\d", after) or re.search(rf"\d\s*{_DASH}\s*$", before):
                continue  # a range of days or rows ("5-9")
        label = (before[-1:] if money else "") + m.group(0) + (unit.group(0) if unit else "")
        out.append((label.strip(), value, len(frac), bool(_HEDGE.search(before))))
    return out


def _source_numbers(text: str) -> list[float]:
    return [float(m.group(1).replace(",", "") + ("." + m.group(2) if m.group(2) else ""))
            for m in _NUMBER.finditer(text)]


def _number_supported(value: float, decimals: int, hedged: bool, numbers: list[float]) -> bool:
    tolerance = 0.05 if hedged else 0.01
    for s in numbers:
        scaled = s * 10**decimals
        if round(s, decimals) == round(value, decimals) or math.trunc(scaled) == round(value * 10**decimals):
            return True  # rounded or cut short: 148.80 → $149, 31.5% → 31%
        if abs(s - value) <= tolerance * max(abs(value), 1e-9):
            return True
    return False


def _quarter_supported(q: str, text: str) -> bool:
    return bool(re.search(rf"\bQ{q}\b", text, re.I) or re.search(rf"\b{_ORDINAL[q]}[-\s]quarter\b", text, re.I))


# ── public API ───────────────────────────────────────────────────────────────

def check_report(report: str, sources: dict[int, str]) -> CheckResult:
    """Check every figure in ``report`` against the text of the sources it cites.

    ``sources`` maps each source number to the text the writer was given for it
    (title and excerpt), so a figure only counts as supported if the writer could
    have read it.
    """
    result = CheckResult()
    numbers = {n: _source_numbers(t) for n, t in sources.items()}
    for text, cited in _claims(report):
        figures = _figures(text)
        quarters = list(dict.fromkeys(_QUARTER.findall(_strip_citations(text))))
        claim = Claim(text=text, cited=cited, figures=[f[0] for f in figures] + [f"Q{q}" for q in quarters])
        bad = [n for n in cited if n not in sources]
        for n in bad:
            claim.problems.append(Problem(f"[{n}]", "bad_citation"))
        good = [n for n in cited if n in sources]
        if claim.figures and not cited:
            claim.problems.extend(Problem(f, "no_citation") for f in claim.figures)
        elif good:
            pool = [x for n in good for x in numbers[n]]
            joined = "\n".join(sources[n] for n in good)
            for label, value, decimals, hedged in figures:
                if not _number_supported(value, decimals, hedged, pool):
                    claim.problems.append(Problem(label, "not_in_sources", good))
            for q in quarters:
                if not _quarter_supported(q, joined):
                    claim.problems.append(Problem(f"Q{q}", "not_in_sources", good))
        result.claims.append(claim)
    return result


def annotate(report: str, result: CheckResult, max_items: int = 8) -> str:
    """The report with a short "Couldn't verify" section listing the flagged claims (unchanged if none)."""
    flagged = result.flagged
    if not flagged:
        return report
    lines = ["", "", "### Couldn't verify",
             "An automatic check couldn't find these figures in the sources they cite, so treat them with care:", ""]
    for claim in flagged[:max_items]:
        problems = "; ".join(p.describe() for p in claim.problems[:4])
        lines.append(f"- \"{_short(claim.text)}\" ({problems})")
    if len(flagged) > max_items:
        lines.append(f"- …and {len(flagged) - max_items} more.")
    return report.rstrip() + "\n".join(lines)


def _short(text: str, limit: int = 140) -> str:
    text = " ".join(_strip_citations(text).replace("**", "").replace("|", " ").split())
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
