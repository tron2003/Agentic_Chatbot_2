"""
Distinctive terms of a document, so routing knows what the library is about.

The router used to see only file names. "What is the maximum Kestrel message
size?" went to plain chat and was answered about ASP.NET's Kestrel web server,
even though ``kestrel-handbook.md`` was in the library: nothing told the router
that "Kestrel" is a word from the user's documents.

At indexing time we keep up to 20 terms per document that look like names or
codes rather than ordinary words:

* capitalised words used as names: capitalised in the middle of a sentence at
  least twice, more often than written in lowercase, and not a common English
  word (Kestrel, Ledgerline, Bayes, Redis). Words that only start a sentence or
  a heading ("Messages") and form labels ("City", "Name", "Year") drop out.
  "Common" means a Zipf frequency of 3.5 or more (data/common_words_en.txt,
  from wordfreq). Words with capitals inside (MuRAG, NoSQL) always count;
* acronyms, unless generic (PDF, API, UTC) or a very common word in capitals
  (GET, POST, PRIVATE); GATE and REALM stay;
* codes with a digit (KQ-429, IN-2026-000123 is too long and is skipped);
* words from the file name that also appear capitalised in the text.

The router lists them next to each file and sends a chat-looking question that
mentions one of them to document search.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path

MAX_KEYWORDS = 20
# Bump when the rules change: documents with an older version get their keywords again at startup.
KEYWORDS_VERSION = 3
COMMON_WORD = 35       # Zipf x10: capitalised words at least this common are ordinary words, not names
VERY_COMMON_WORD = 50  # acronyms that spell a word at least this common (GET, POST) are dropped
_WORD = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-'][A-Za-z0-9]+)*\b")
_CODE = re.compile(r"\b[A-Z]{1,6}-?\d{2,5}\b(?![-\d])")
# A capitalised word preceded by a lowercase word, a digit or a comma: inside a sentence, so likely a name.
# Mixed case is allowed (MuRAG, LangGraph, WebQA): it starts with a capital and has a lowercase letter.
_MID_SENTENCE = re.compile(r"(?<=[a-z0-9,;:)'\]])[ \t]+([A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*)\b")
_ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]{2,7}\b")
# Acronyms that appear in all kinds of documents and say nothing about this one.
_COMMON_ACRONYMS = {
    "PDF", "API", "APIS", "URL", "URI", "UTC", "GMT", "TLS", "SSL", "HTTP", "HTTPS", "JSON", "XML", "HTML", "CSS", "SQL",
    "CPU", "GPU", "RAM", "SSD", "USB", "FAQ", "CEO", "CTO", "CFO", "LLM", "LLMS", "NLP", "AND", "THE", "FOR", "NOT",
    "TODO", "NOTE", "USD", "EUR", "INR", "GBP", "ISO", "UUID", "ID", "IDS", "OK", "YES", "PST", "IST", "EST", "VAT", "GST",
    "AWS", "GCP", "SDK", "CLI", "UI", "UX", "MB", "GB", "TB", "KB", "SLA", "KPI", "ROI", "PR", "QA", "HR", "IT",
    "README", "LICENSE", "CHANGELOG", "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "SELECT", "INSERT",
    "UPDATE", "FROM", "WHERE", "JOIN", "NULL", "TRUE", "FALSE", "VARCHAR", "INTEGER", "INT", "TEXT", "BOOLEAN", "FOO", "BAR",
}
# Capitalised words that are still too common to say anything about a document.
_COMMON = {
    "the", "this", "that", "these", "those", "there", "then", "than", "when", "where", "which", "while", "what", "who",
    "why", "how", "if", "for", "from", "with", "without", "into", "onto", "after", "before", "during", "each", "every",
    "all", "any", "some", "most", "many", "more", "less", "only", "also", "and", "but", "or", "not", "no", "yes", "it",
    "its", "they", "their", "them", "we", "our", "you", "your", "he", "she", "his", "her", "a", "an", "in", "on", "at",
    "by", "of", "to", "as", "is", "are", "was", "were", "be", "been", "can", "could", "should", "would", "will", "may",
    "must", "do", "does", "did", "use", "used", "using", "see", "note", "notes", "example", "examples", "section",
    "chapter", "table", "figure", "page", "appendix", "introduction", "overview", "summary", "conclusion", "contents",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february", "march",
    "april", "june", "july", "august", "september", "october", "november", "december", "first", "second", "third",
    "next", "last", "new", "old", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "never", "always", "however", "because", "although", "unless", "until", "once", "since", "here", "now",
}
_GENERIC_FILE_WORDS = {
    "handbook", "guide", "notes", "note", "report", "paper", "document", "doc", "docs", "final", "draft", "copy",
    "file", "data", "sheet", "book", "manual", "readme", "summary", "version", "sample", "test", "new", "old", "my",
    "pdf", "docx", "xlsx", "csv", "txt", "md", "v1", "v2", "v3", "and", "the", "of", "for",
}


@lru_cache(maxsize=1)
def _word_frequencies() -> dict[str, int]:
    path = Path(__file__).resolve().parents[1] / "data" / "common_words_en.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    out = {}
    for line in lines:
        if line and not line.startswith("#"):
            word, _, score = line.partition(" ")
            out[word] = int(score or 0)
    return out


def word_frequency(word: str) -> int:
    """Zipf frequency x10 of an English word (0 when it isn't among the common ones)."""
    return _word_frequencies().get(word.lower(), 0)


def _is_common(word: str) -> bool:
    if re.search(r"[a-z][A-Z]", word):  # capitals inside: MuRAG, NoSQL, LangGraph
        return False
    return word_frequency(word) >= COMMON_WORD or word_frequency(word.rstrip("s")) >= COMMON_WORD


def _body(text: str) -> str:
    """The text without Markdown heading lines (headings capitalise ordinary words)."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _lowercase_uses(word: str, lower_words: Counter) -> int:
    """How often the word (or its singular/plural) appears in lowercase."""
    w = word.lower()
    forms = {w, w + "s", w + "es", w[:-1] if w.endswith("s") else w, w[:-2] if w.endswith("es") else w}
    return sum(lower_words[f] for f in forms)


def extract_keywords(texts: Iterable[str], file_name: str = "", limit: int = MAX_KEYWORDS) -> list[str]:
    text = _body("\n".join(texts))
    exact = Counter(_WORD.findall(text))
    lower_words = Counter(w for w in exact.elements() if w.islower())
    mid = Counter(_MID_SENTENCE.findall(text))
    scores: Counter = Counter()

    for word, n in mid.items():
        if word.lower() in _COMMON or len(word) < 3 or _is_common(word) or word.upper() in {"FOO", "BAR", "BAZ"}:
            continue
        if re.fullmatch(r"[A-Z]{2,}s", word) and word[:-1] in _COMMON_ACRONYMS:  # APIs, URLs
            continue
        if n >= 2 and n > _lowercase_uses(word, lower_words):
            scores[word] += exact[word]

    for acronym, n in Counter(_ACRONYM.findall(text)).items():
        if (n >= 2 and acronym not in _COMMON_ACRONYMS and not acronym[:1].isdigit()
                and word_frequency(acronym) < VERY_COMMON_WORD):
            scores[acronym] += n

    for code, n in Counter(_CODE.findall(text)).items():
        if n >= 1 and not re.fullmatch(r"(19|20)\d{2}", code):
            scores[code] += n + 1

    stem_words = re.split(r"[^A-Za-z0-9]+", Path(file_name).stem)
    capitalised_in_text = {w.lower(): w for w in mid if _lowercase_uses(w, lower_words) < mid[w]}
    for part in stem_words:
        key = part.lower()
        if len(key) >= 3 and key not in _GENERIC_FILE_WORDS and key in capitalised_in_text and not _is_common(part):
            scores[capitalised_in_text[key]] += 5  # named in the file name: a strong signal

    return [w for w, _ in scores.most_common(limit)]


def mentioned_keywords(question: str, documents: Iterable[dict]) -> list[tuple[str, str]]:
    """(keyword, document name) pairs for the documents' keywords that the question mentions, whole words only."""
    found = []
    for doc in documents:
        for kw in doc.get("keywords") or []:
            if len(kw) >= 3 and re.search(rf"(?<![\w-]){re.escape(kw)}(?![\w-])", question, re.I):
                found.append((kw, doc.get("name") or "a document"))
    return found
