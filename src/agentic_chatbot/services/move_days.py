"""
"Why did X fall in November?": find the big-move days in the first round of research, so each gets its own search.

A month's fall is usually several days with different causes. Asked why Nvidia fell in November 2026, Deep
research found the 12 Nov resignation and the 23 Nov reinstatement, but its sources' tables also showed 5 Nov
(-9.3%) and 20 Nov (-14%) without saying why, and no search asked about those days. The eval case
``nvidia-nov-2026-selloff`` scored 29% coverage on every run.

So, for a question about a price move over a period, research does two extra things:

* the plan starts with a day-by-day timeline sub-question (``timeline_question``);
* after the first round, ``move_days`` reads the notes for dates that sit next to a percentage or a move
  word ("fell", "surged", "selloff"), keeps those in the asked month, ranks them by how many sources
  mention them and by the size of the move, and ``day_questions`` turns the top few into follow-up searches.

No model call: it is regex over the search results, so it works the same with a small free model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
_MONTH_RE = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
             r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
# "Nov 5", "Nov. 5th", "November 5" / "5 Nov", "5th November" / "2026-11-05"
_MD = re.compile(rf"\b{_MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?!\s*(?:%|,?\s*\d{{3}}\b))", re.I)
_DM = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH_RE}\b", re.I)
_ISO = re.compile(r"\b(20\d\d)-(\d\d)-(\d\d)\b")
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s?(?:%|per\s?cent\b)", re.I)
_MOVE_NEAR = re.compile(
    r"\b(fell|falls?|drop(?:ped|s)?|declin\w*|crash\w*|plung\w*|plummet\w*|slump\w*|tumbl\w*|sank|sinks?|"
    r"slid(?:e|es)?|sell-?offs?|selloffs?|rose|rises?|jump\w*|surg\w*|soar\w*|rall(?:y|ied|ies)|spik\w*|"
    r"climb\w*|gain(?:ed|s)?|lost|wiped)\b",
    re.I,
)
WINDOW = 160  # at most this many characters either side of a date count as "next to" it...
# ...and only within its sentence or table row: "rose 3%. The board meets on 30 Nov" is no move on 30 Nov.
_BOUNDARY = re.compile(r"[.!?]\s+(?=[A-Z\"“(])|\n")

_MOVE_Q = re.compile(
    r"\b(fall|fell|falling|drop\w*|declin\w*|crash\w*|plung\w*|slump\w*|tumbl\w*|sink|sank|slid\w*|sell-?off|"
    r"rise|rose|rising|jump\w*|surg\w*|soar\w*|rall(?:y|ied)|spik\w*|climb\w*|swing\w*|mov(?:e|ed|ing)|"
    r"volatil\w*)\b",
    re.I,
)
_WHY_Q = re.compile(r"\b(why|what (?:caused|drove|made|happened|moved|is behind|was behind)|reasons?|explain|behind)\b", re.I)
_FILLER = re.compile(
    r"\b(why|what|how|did|does|do|is|was|were|has|have|had|caused|cause|drove|made|happened|behind|explain|reasons?|"
    r"the|a|an|in|during|over|on|this|last|past|so|much|of|for|to|and|its|it|been|stock'?s?|shares?)\b",
    re.I,
)
_YEAR = re.compile(r"\b(20\d\d)\b")


def _month(token: str) -> int:
    t = token.lower().rstrip(".")[:3]
    return next(i for i, m in enumerate(MONTHS, start=1) if m.startswith(t))


def is_move_question(text: str) -> bool:
    """A question asking why something moved: "why did Nvidia fall in November", "what drove the rupee's slide"."""
    return bool(_WHY_Q.search(text) and _MOVE_Q.search(text))


def asked_months(text: str) -> list[int]:
    found = []
    for m in re.finditer(rf"\b{_MONTH_RE}\b", text, re.I):
        word = m.group(1).lower()
        if word == "may" and not re.search(r"\bmay\s+(?:20\d\d|\d{1,2}\b)|\bin\s+may\b", text, re.I):
            continue  # "may" as a verb
        n = _month(word)
        if n not in found:
            found.append(n)
    return found


def asked_year(text: str) -> int:
    years = _YEAR.findall(text)
    return int(years[-1]) if years else datetime.now().year


def subject(question: str) -> str:
    """What moved, from the question: "Why did Nvidia stock fall in November 2026?" -> "Nvidia stock"."""
    text = re.sub(rf"\b{_MONTH_RE}\b|\b20\d\d\b|[?!.,;:\"“”]", " ", question, flags=re.I)
    text = _MOVE_Q.sub(" ", text)
    words = [w for w in _FILLER.sub(" ", text).split() if w]
    core = " ".join(words)[:60].strip()
    if re.search(r"\b(stock|shares?)\b", question, re.I) and not re.search(r"\b(stock|shares?|price)\b", core, re.I):
        core = f"{core} stock".strip()
    return core or " ".join(question.split())[:60]


def period(question: str) -> str:
    months = asked_months(question)
    names = [MONTHS[m - 1].capitalize() for m in months]
    years = _YEAR.findall(question)
    return " ".join([*names, *(years[-1:] if years else [])])


def timeline_question(question: str) -> tuple[str, str]:
    """(sub-question, search query) for a day-by-day timeline of the moves in the asked period."""
    what, when = subject(question), period(question)
    return (f"Day-by-day timeline of the biggest moves of {what}{' in ' + when if when else ''}",
            f"{what} biggest daily moves {when} timeline".strip())


@dataclass
class MoveDay:
    month: int
    day: int
    sources: set[str] = field(default_factory=set)
    biggest_pct: float = 0.0
    mentions: int = 0

    @property
    def label(self) -> str:
        return f"{self.day} {MONTHS[self.month - 1].capitalize()}"


def _dates(text: str) -> list[tuple[int, int, int, int]]:
    """(month, day, start, end) for every date in the text."""
    out = []
    for m in _MD.finditer(text):
        out.append((_month(m.group(1)), int(m.group(2)), m.start(), m.end()))
    for m in _DM.finditer(text):
        out.append((_month(m.group(2)), int(m.group(1)), m.start(), m.end()))
    for m in _ISO.finditer(text):
        out.append((int(m.group(2)), int(m.group(3)), m.start(), m.end()))
    return [d for d in out if 1 <= d[0] <= 12 and 1 <= d[1] <= 31]


def _sentence(text: str, start: int, end: int) -> str:
    """The sentence or line around text[start:end], at most WINDOW characters either side."""
    lo, hi = max(0, start - WINDOW), min(len(text), end + WINDOW)
    left = [m.end() for m in _BOUNDARY.finditer(text, lo, start)]
    right = _BOUNDARY.search(text, end, hi)
    return text[left[-1] if left else lo: right.start() + 1 if right else hi]


def _texts(notes: list[dict]) -> list[tuple[str, str]]:
    """(source key, text) for every result and document in the notes, plus the search engine's summaries."""
    out = []
    for n in notes:
        for r in n.get("results", []):
            out.append((r.get("url") or r.get("title") or "", f"{r.get('title', '')}\n{r.get('content', '')}"))
        for d in n.get("docs", []):
            out.append((f"doc:{d.get('title')}:{d.get('page')}", d.get("content", "")))
        if n.get("answer"):
            out.append((f"answer:{n.get('query')}", n["answer"]))
    return out


def move_days(notes: list[dict], question: str, limit: int = 5) -> list[MoveDay]:
    """Days with a move in the asked period, best first: mentioned by more sources, then the bigger move."""
    months = asked_months(question)
    days: dict[tuple[int, int], MoveDay] = {}
    for key, text in _texts(notes):
        for month, day, start, end in _dates(text):
            if months and month not in months:
                continue
            near = _sentence(text, start, end)
            pcts = [float(p) for p in _PCT.findall(near) if float(p) < 100]
            if not pcts and not _MOVE_NEAR.search(near):
                continue
            entry = days.setdefault((month, day), MoveDay(month, day))
            entry.sources.add(key)
            entry.mentions += 1
            entry.biggest_pct = max([entry.biggest_pct, *pcts])
    ranked = sorted(days.values(), key=lambda d: (-len(d.sources), -d.biggest_pct, d.month, d.day))
    return sorted(ranked[: max(0, limit)], key=lambda d: (d.month, d.day))


def day_questions(question: str, days: list[MoveDay], asked: set[str]) -> list[tuple[str, str]]:
    """(sub-question, query) for each day, skipping queries already run (``asked`` holds casefolded queries)."""
    what, year = subject(question), asked_year(question)
    move = _MOVE_Q.search(question)
    verb = move.group(0).lower() if move else "move"
    out = []
    for d in days:
        month = MONTHS[d.month - 1].capitalize()
        query = f"{what} {month} {d.day} {year} {verb}"
        same_day = re.compile(rf"\b{month}\s+{d.day}\b|\b{d.day}\s+{month}\b", re.I)
        if query.casefold() in asked or any(same_day.search(q) for q in asked):
            continue
        out.append((f"What happened to {what} on {d.day} {month} {year}, and why?", query))
    return out
