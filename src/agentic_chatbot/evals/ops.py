"""
Operational eval: latency, cost and reliability of the running app, from one set of requests.

No judge and no reference answers: these are measurements. Every request goes through the real app (router, query
rewrite, search, reranker, answer), one user at a time. For many users at once, see scripts/loadtest.

* Latency: the first word (what a user feels) and the full answer, as p50 / p95 against a target.
* Cost: the tokens the provider reported x its price, so what the free tier would cost once you pay.
* Reliability: answered at the first try, answered after a retry, or failed.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

from agentic_chatbot.evals.dataset import EvalCase

# Targets. Change them to what your users should get.
TARGET_FIRST_WORD_P95_MS = 3_000
TARGET_ANSWER_P95_MS = 10_000
TARGET_SUCCESS_RATE = 0.99
BUDGET_PER_ANSWER_USD = 0.0015

# USD per million tokens (input, output), from console.groq.com/docs/models on 23 Dec 2026. No cached-input price is
# listed there, so cached tokens are charged in full. Check before budgeting.
PRICES = {
    "openai/gpt-oss-120b": (0.33, 0.71),
    "openai/gpt-oss-20b": (0.17, 0.36),
}
USD_TO_INR = 92.4                 # mid-market, 22 Dec 2026
FREE_TOKENS_PER_MINUTE = 8_000    # Groq's free tier for gpt-oss-120b

RETRIES = 2
BACKOFF_SECONDS = 2.0             # 2 s, then 4 s


def pick_questions(cases: Sequence[EvalCase], count: int) -> list[EvalCase]:
    """A mix like real use: mostly documents, some spreadsheet questions (agent) and plain chat. All different:
    a repeated question would be served from the embedding cache and look faster than it is."""
    pools = {route: [c for c in cases if c.expected_route == route and c.answerable and not c.history]
             for route in ("rag", "agent", "chat")}
    side = max(1, count // 6) if count >= 3 else 0
    want = {"agent": min(side, len(pools["agent"])), "chat": min(side, len(pools["chat"]))}
    want["rag"] = min(count - sum(want.values()), len(pools["rag"]))
    picked = []
    for route, n in want.items():
        step = len(pools[route]) / n if n else 0
        picked += [pools[route][int(i * step)] for i in range(n)]  # spread over the dataset, not the first few
    return picked


def ask(client: Any, case: EvalCase, project_id: str | None, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """One question, retried with backoff when it fails. Timings are of the try that worked."""
    errors: list[str] = []
    for attempt in range(1, RETRIES + 2):
        try:
            res = client.chat(case.question, None, project_id)
        except Exception as exc:  # noqa: BLE001 - a dropped connection is a failed request, not a failed eval
            res = {"error": f"{type(exc).__name__}: {exc}"}
        if res.get("conversation_id"):
            try:
                client.delete_conversation(res["conversation_id"])
            except Exception:  # noqa: BLE001
                pass
        if not res.get("error") and (res.get("answer") or "").strip():
            meta = res.get("metadata") or {}
            return {"id": case.id, "route": res.get("route"), "ok": True, "tries": attempt, "errors": errors,
                    "first_word_ms": res.get("first_token_ms"), "found_ms": res.get("sources_ms"),
                    "answer_ms": res.get("last_token_ms") or res["elapsed_ms"], "done_ms": res["elapsed_ms"],
                    "chars": len(res["answer"]), "usage": meta.get("usage"),
                    "model": meta.get("served_model") or meta.get("model"),
                    "fallback": bool(meta.get("fallback_from"))}
        errors.append(str(res.get("error") or "empty answer")[:200])
        if attempt <= RETRIES:
            sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
    return {"id": case.id, "route": res.get("route"), "ok": False, "tries": RETRIES + 1, "errors": errors}


def percentile(values: Sequence[float], p: float) -> float | None:
    """Linear interpolation between the two nearest values, like numpy.percentile."""
    if not values:
        return None
    ordered = sorted(values)
    at = (len(ordered) - 1) * p / 100
    low = int(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


def cost_usd(row: dict[str, Any]) -> float | None:
    """What this answer's tokens cost, or None when the usage or the price isn't known. The app's token counter
    (services/quotas.py) misses the router's and the title's calls, so the real cost is slightly higher."""
    usage, price = row.get("usage"), PRICES.get(row.get("model") or "")
    if not usage or not price:
        return None
    return (usage["input_tokens"] * price[0] + usage["output_tokens"] * price[1]) / 1_000_000


def snapshot(rows: Sequence[dict[str, Any]], answers_per_day: int) -> dict[str, Any]:
    """The run as flat numbers, so two runs can be compared key by key."""
    ok = [r for r in rows if r["ok"]]
    first = [r["first_word_ms"] for r in ok if r.get("first_word_ms") is not None]
    full = [r["answer_ms"] for r in ok]
    docs = [r for r in ok if r.get("route") == "rag" and r.get("found_ms") is not None]
    found = [r["found_ms"] for r in docs]
    writing = [r["answer_ms"] - r["found_ms"] for r in docs]
    used = [r["usage"] for r in ok if r.get("usage")]
    costs = [c for r in ok if (c := cost_usd(r)) is not None]

    def mean(values: Sequence[float]) -> float | None:
        return sum(values) / len(values) if values else None

    cost = mean(costs)
    tokens = mean([u["input_tokens"] + u["output_tokens"] for u in used])
    n = len(rows) or 1
    out: dict[str, Any] = {
        "latency.first_word_p50_ms": percentile(first, 50), "latency.first_word_p95_ms": percentile(first, 95),
        "latency.answer_p50_ms": percentile(full, 50), "latency.answer_p95_ms": percentile(full, 95),
        "latency.answer_max_ms": max(full, default=None),
        "latency.found_p50_ms": percentile(found, 50), "latency.found_p95_ms": percentile(found, 95),
        "latency.writing_p50_ms": percentile(writing, 50), "latency.writing_p95_ms": percentile(writing, 95),
        "latency.answer_chars_mean": mean([r["chars"] for r in ok]),
        "cost.input_tokens": mean([u["input_tokens"] for u in used]),
        "cost.output_tokens": mean([u["output_tokens"] for u in used]),
        "cost.cached_tokens": mean([u.get("cached_tokens") or 0 for u in used]),
        "cost.answers_priced": len(costs), "cost.per_answer_usd": cost,
        "cost.per_month_usd": cost * answers_per_day * 30 if cost is not None else None,
        "cost.free_tier_answers_per_minute": FREE_TOKENS_PER_MINUTE / tokens if tokens else None,
        "reliability.requests": len(rows), "reliability.success_rate": len(ok) / n,
        "reliability.first_try_rate": sum(r["ok"] and r["tries"] == 1 for r in rows) / n,
        "reliability.retries": sum(r["tries"] - 1 for r in rows),
        "reliability.fallbacks": sum(bool(r.get("fallback")) for r in ok),
    }
    return {k: round(v, 6) if isinstance(v, float) else v for k, v in out.items()}


def _seconds(ms: float | None) -> str:
    return "–" if ms is None else f"{ms / 1000:.1f} s"


def _verdict(value: float | None, limit: float, *, at_least: bool = False) -> str:
    if value is None:
        return "not measured"
    return "PASS" if (value >= limit if at_least else value <= limit) else "FAIL"


def render(rows: Sequence[dict[str, Any]], s: dict[str, Any], answers_per_day: int) -> str:
    lines = [f"# Latency, cost and reliability\n\n{len(rows)} different questions, one at a time.\n",
             "| Target | Result | |", "|---|---|---|",
             f"| First word p95 ≤ {_seconds(TARGET_FIRST_WORD_P95_MS)} | {_seconds(s['latency.first_word_p95_ms'])} | "
             f"{_verdict(s['latency.first_word_p95_ms'], TARGET_FIRST_WORD_P95_MS)} |",
             f"| Full answer p95 ≤ {_seconds(TARGET_ANSWER_P95_MS)} | {_seconds(s['latency.answer_p95_ms'])} | "
             f"{_verdict(s['latency.answer_p95_ms'], TARGET_ANSWER_P95_MS)} |",
             f"| Cost per answer ≤ ${BUDGET_PER_ANSWER_USD} | "
             + (f"${s['cost.per_answer_usd']:.5f}" if s["cost.per_answer_usd"] is not None else "–")
             + f" | {_verdict(s['cost.per_answer_usd'], BUDGET_PER_ANSWER_USD)} |",
             f"| Answered ≥ {TARGET_SUCCESS_RATE:.0%} | {s['reliability.success_rate']:.0%} | "
             f"{_verdict(s['reliability.success_rate'], TARGET_SUCCESS_RATE, at_least=True)} |",
             "\n## Latency\n", "| Stage | p50 | p95 |", "|---|---|---|",
             f"| First word on screen | {_seconds(s['latency.first_word_p50_ms'])} | {_seconds(s['latency.first_word_p95_ms'])} |",
             f"| Full answer | {_seconds(s['latency.answer_p50_ms'])} | {_seconds(s['latency.answer_p95_ms'])} |",
             f"| Documents: finding passages (route, rewrite, search, rerank) | {_seconds(s['latency.found_p50_ms'])} | {_seconds(s['latency.found_p95_ms'])} |",
             f"| Documents: writing the answer | {_seconds(s['latency.writing_p50_ms'])} | {_seconds(s['latency.writing_p95_ms'])} |"]
    ok = [r for r in rows if r["ok"]]
    # An average hides that one kind of question can cost ten times another.
    lines += ["\n| Route | Answers | Full answer p50 | Tokens | Cost per answer |", "|---|---|---|---|---|"]
    for route in sorted({r["route"] or "?" for r in ok}):
        mine = [r for r in ok if (r["route"] or "?") == route]
        used = [r["usage"]["input_tokens"] + r["usage"]["output_tokens"] for r in mine if r.get("usage")]
        costs = [c for r in mine if (c := cost_usd(r)) is not None]
        lines.append(f"| {route} | {len(mine)} | {_seconds(percentile([r['answer_ms'] for r in mine], 50))} | "
                     + (f"{sum(used) / len(used):,.0f}" if used else "–") + " | "
                     + (f"${sum(costs) / len(costs):.5f}" if costs else "–") + " |")
    if len(ok) < 20:
        lines.append(f"\nWith {len(ok)} answers, p95 is close to the slowest one ({_seconds(s['latency.answer_max_ms'])}).")

    lines.append("\n## Cost\n")
    if s["cost.per_answer_usd"] is None:
        models = ", ".join(sorted({r.get("model") or "unknown" for r in ok})) or "none"
        lines.append(f"No price for this model ({models}). Add it to PRICES in src/agentic_chatbot/evals/ops.py.")
    else:
        usd, month = s["cost.per_answer_usd"], s["cost.per_month_usd"]
        lines += [f"- Tokens per answer: {s['cost.input_tokens']:,.0f} in ({s['cost.cached_tokens']:,.0f} from cache), "
                  f"{s['cost.output_tokens']:,.0f} out",
                  f"- Per answer: ${usd:.5f} (₹{usd * USD_TO_INR:.3f})",
                  f"- {answers_per_day:,} answers a day: ${month:,.2f} a month (₹{month * USD_TO_INR:,.0f})",
                  f"- Priced: {s['cost.answers_priced']} of {len(ok)} answers. The router's and the title's small calls aren't counted.",
                  "- On Groq's free tier you pay nothing; this is the price on a paid plan."]
    if s["cost.free_tier_answers_per_minute"]:
        lines.append(f"- Free tier: about {s['cost.free_tier_answers_per_minute']:.1f} answers a minute, for all users "
                     f"together ({FREE_TOKENS_PER_MINUTE:,} tokens a minute)")

    lines += ["\n## Reliability\n",
              f"- Answered at the first try: {s['reliability.first_try_rate']:.0%}",
              f"- Answered after up to {RETRIES} retries: {s['reliability.success_rate']:.0%}",
              f"- Retries: {s['reliability.retries']}; answered by a fallback provider: {s['reliability.fallbacks']}"]
    for error, count in Counter(e for r in rows for e in r["errors"]).most_common(5):
        lines.append(f"- {count} × {error}")
    failed = [r["id"] for r in rows if not r["ok"]]
    if failed:
        lines.append(f"- Never answered: {', '.join(failed)}")
    return "\n".join(lines) + "\n"
