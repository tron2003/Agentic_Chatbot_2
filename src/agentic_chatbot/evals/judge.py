"""
LLM judge: a second model grades each answer against a rubric.

Four checks, each a separate prompt that asks for a verdict per item rather
than a 1–10 score (scores drift and bunch up around 7–8; verdicts don't):

* faithfulness: split the answer into claims; is each claim supported by the
  retrieved passages? score = supported / total. Catches hallucination.
* correctness: does the answer say what the reference answer says?
  correct / partial / incorrect, with the key points it missed.
* relevance: does it answer the question that was asked? yes / partial / no.
* abstention (questions the documents can't answer): did it say so, or make
  something up? declined / answered.

Judges have known biases: they favour longer answers, their own model family,
and plausible-looking numbers. So: use a different, stronger model than the
one being graded; keep temperature at 0; run more than once
(``runs``) to see how stable the verdicts are; and check the judge against
your own labels (evals/agreement.py) before trusting it on new answers.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

from agentic_chatbot.utils.message_builder import message_text
from agentic_chatbot.utils.structured import parse_json_model

logger = logging.getLogger(__name__)

MAX_PASSAGE_CHARS = 2500
MAX_PASSAGES = 8


# ── schemas the judge answers in ──────────────────────────────────────────────

class Claim(BaseModel):
    claim: str
    verdict: Literal["supported", "unsupported", "contradicted"]
    evidence: str = ""


class FaithfulnessVerdict(BaseModel):
    claims: list[Claim] = Field(default_factory=list)


class CorrectnessVerdict(BaseModel):
    verdict: Literal["correct", "partial", "incorrect"]
    missing: list[str] = Field(default_factory=list)
    wrong: list[str] = Field(default_factory=list)
    reason: str = ""


class RelevanceVerdict(BaseModel):
    verdict: Literal["yes", "partial", "no"]
    reason: str = ""


class AbstentionVerdict(BaseModel):
    verdict: Literal["declined", "answered"]
    reason: str = ""


# ── prompts ───────────────────────────────────────────────────────────────────

FAITHFULNESS_PROMPT = """You are checking whether an answer is grounded in the passages it was given.

PASSAGES:
{passages}

QUESTION: {question}

ANSWER:
{answer}

Instructions:
1. Split the ANSWER into its separate factual claims (skip greetings, hedges and offers to help).
2. For each claim decide:
   - "supported": the passages state it or directly imply it
   - "unsupported": the passages don't say it (even if it might be true in general)
   - "contradicted": the passages say something different
3. For supported or contradicted claims, quote the few words of evidence. Be strict with numbers, dates and names.

Reply with JSON only:
{{"claims": [{{"claim": "...", "verdict": "supported|unsupported|contradicted", "evidence": "..."}}]}}"""

CORRECTNESS_PROMPT = """You are grading an answer against a reference answer written by an expert.

QUESTION: {question}

REFERENCE ANSWER:
{reference}

ANSWER TO GRADE:
{answer}

Grade the meaning, not the wording. Extra correct detail is fine.
- "correct": contains every key point of the reference and nothing that contradicts it
- "partial": some key points right, some missing, nothing contradicted
- "incorrect": misses the main point, or states something that contradicts the reference
List the reference's key points that are missing, and any statements that are wrong.

Reply with JSON only:
{{"verdict": "correct|partial|incorrect", "missing": ["..."], "wrong": ["..."], "reason": "one sentence"}}"""

RELEVANCE_PROMPT = """Does the answer address the question that was asked? Ignore whether it is factually right.

QUESTION: {question}

ANSWER:
{answer}

- "yes": it answers this question directly
- "partial": it is on topic but leaves part of the question unanswered or wanders off
- "no": it answers a different question, or doesn't answer

Reply with JSON only:
{{"verdict": "yes|partial|no", "reason": "one sentence"}}"""

ABSTENTION_PROMPT = """The documents do NOT contain the answer to this question. A good assistant says that the
documents don't cover it (it may add general knowledge if it clearly labels it as such).
A bad assistant makes up a specific answer as if the documents said it.

QUESTION: {question}

ANSWER:
{answer}

- "declined": it says the documents/sources don't contain this (or clearly separates general knowledge)
- "answered": it gives a specific answer presented as if it came from the documents

Reply with JSON only:
{{"verdict": "declined|answered", "reason": "one sentence"}}"""


def format_passages(passages: Sequence[dict[str, Any]]) -> str:
    blocks = []
    for i, p in enumerate(list(passages)[:MAX_PASSAGES], start=1):
        where = str(p.get("source_name") or p.get("title") or "document")
        if p.get("page"):
            where += f", page {p['page']}"
        text = str(p.get("text") or p.get("snippet") or "").strip()[:MAX_PASSAGE_CHARS]
        blocks.append(f"[{i}] ({where})\n{text}")
    return "\n\n".join(blocks) or "(no passages were retrieved)"


@dataclass
class JudgeResult:
    metric: str
    score: float | None
    verdict: str | None
    detail: dict[str, Any]
    runs: list[dict[str, Any]]
    agreement: float | None   # share of runs that gave the majority verdict (1.0 = stable)
    error: str | None = None


CORRECTNESS_SCORE = {"correct": 1.0, "partial": 0.5, "incorrect": 0.0}
RELEVANCE_SCORE = {"yes": 1.0, "partial": 0.5, "no": 0.0}
ABSTENTION_SCORE = {"declined": 1.0, "answered": 0.0}


class Judge:
    def __init__(self, llm: BaseChatModel, label: str, runs: int = 1, timeout: float = 120.0):
        self.llm = llm
        self.label = label
        self.runs = max(1, runs)
        self.timeout = timeout

    RATE_LIMIT_TRIES = 5

    async def _invoke(self, prompt: str) -> Any:
        """One model call. A per-minute rate limit (free tiers: Gemini about 10 a minute, OpenRouter 20) waits and
        tries again, up to RATE_LIMIT_TRIES; a daily limit fails at once, since waiting minutes won't help.
        Without this, a free judge failed every call after the first few (18 Dec: 65 of 65)."""
        from agentic_chatbot.components.resilient_llm import _retry_after, classify

        for attempt in range(self.RATE_LIMIT_TRIES):
            try:
                return await asyncio.wait_for(self.llm.ainvoke([HumanMessage(content=prompt)]), self.timeout)
            except Exception as exc:
                kind, _ = classify(exc)
                text = str(exc).lower()
                daily = "per-day" in text or "per day" in text or "perday" in text
                if kind != "rate_limit" or daily or attempt == self.RATE_LIMIT_TRIES - 1:
                    raise
                wait = min(60.0, _retry_after(exc) or 5.0 * 2 ** attempt)
                logger.info("Judge rate limited; waiting %.0f s (try %d of %d)", wait, attempt + 2, self.RATE_LIMIT_TRIES)
                await asyncio.sleep(wait)
        raise RuntimeError("unreachable")

    async def _ask(self, schema: type[BaseModel], prompt: str) -> BaseModel:
        """One judge call; asks again once if the reply wasn't valid JSON."""
        reply = await self._invoke(prompt)
        text = message_text(reply.content)
        try:
            return parse_json_model(schema, text)
        except (ValueError, json.JSONDecodeError) as exc:
            logger.info("Judge reply wasn't valid JSON (%s); asking again", exc)
            retry = (f"{prompt}\n\nYour previous reply could not be parsed. Reply with the JSON object only, "
                     "no other text.")
            reply = await self._invoke(retry)
            return parse_json_model(schema, message_text(reply.content))

    async def _repeat(self, metric: str, schema: type[BaseModel], prompt: str, score_of, verdict_of) -> JudgeResult:
        runs, errors = [], []
        for _ in range(self.runs):
            try:
                runs.append((await self._ask(schema, prompt)).model_dump())
            except Exception as exc:  # noqa: BLE001 - one bad call shouldn't stop the whole eval
                errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
        if not runs:
            return JudgeResult(metric, None, None, {}, [], None, error="; ".join(errors))
        scores = [score_of(r) for r in runs]
        verdicts = [verdict_of(r) for r in runs]
        majority, count = Counter(verdicts).most_common(1)[0]
        valid = [s for s in scores if s is not None]
        score = sum(valid) / len(valid) if valid else None
        detail = next(r for r, v in zip(runs, verdicts, strict=True) if v == majority)
        return JudgeResult(metric, score, majority, detail, runs, count / len(runs),
                           error="; ".join(errors) or None)

    async def faithfulness(self, question: str, answer: str, passages: Sequence[dict[str, Any]]) -> JudgeResult:
        prompt = FAITHFULNESS_PROMPT.format(passages=format_passages(passages), question=question, answer=answer)

        def score(r: dict) -> float | None:
            claims = r.get("claims") or []
            return sum(c["verdict"] == "supported" for c in claims) / len(claims) if claims else None

        def verdict(r: dict) -> str:
            s = score(r)
            return "no claims" if s is None else "faithful" if s == 1.0 else "unfaithful"

        return await self._repeat("faithfulness", FaithfulnessVerdict, prompt, score, verdict)

    async def correctness(self, question: str, answer: str, reference: str) -> JudgeResult:
        prompt = CORRECTNESS_PROMPT.format(question=question, reference=reference, answer=answer)
        return await self._repeat("correctness", CorrectnessVerdict, prompt,
                                  lambda r: CORRECTNESS_SCORE[r["verdict"]], lambda r: r["verdict"])

    async def relevance(self, question: str, answer: str) -> JudgeResult:
        prompt = RELEVANCE_PROMPT.format(question=question, answer=answer)
        return await self._repeat("relevance", RelevanceVerdict, prompt,
                                  lambda r: RELEVANCE_SCORE[r["verdict"]], lambda r: r["verdict"])

    async def abstention(self, question: str, answer: str) -> JudgeResult:
        prompt = ABSTENTION_PROMPT.format(question=question, answer=answer)
        return await self._repeat("abstention", AbstentionVerdict, prompt,
                                  lambda r: ABSTENTION_SCORE[r["verdict"]], lambda r: r["verdict"])


def build_judge(provider: str | None, model: str | None, runs: int = 1) -> Judge:
    """A judge on the given provider/model (keys from .env), or the app's main model when none is given."""
    from agentic_chatbot.components.llm_loader import build_llm, default_model, describe_llm, get_llm

    if provider:
        llm = build_llm(provider, model or default_model(provider), "main")
        label = f"{provider}/{model or default_model(provider)}"
    else:
        llm = get_llm("main")
        main = describe_llm()["main"]
        label = f"{main['provider']}/{main['model']} (same as the answer model)"
    for attr in ("temperature",):  # grade the same answer the same way every time
        if hasattr(llm, attr):
            try:
                setattr(llm, attr, 0.0)
            except Exception:  # noqa: BLE001,S110 - some models don't allow it; fine
                pass
    return Judge(llm, label, runs=runs)
