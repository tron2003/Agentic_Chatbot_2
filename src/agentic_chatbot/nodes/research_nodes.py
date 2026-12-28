"""
Deep research route (route id ``agent``, shown as "Deep research").

    research_plan ──quick──▶ agent (tool-using ReAct loop, for simple look-ups)
          │
          └─deep─▶ research_worker × N (parallel, one per sub-question, via Send)
                        │
                   research_review ──gaps──▶ research_worker × M (one follow-up round)
                        │
                   research_write (streams a cited Markdown report, then checks its figures
                                   against the sources it cites: services/claim_check.py)

A request is "deep" when the user turned on Deep research in the composer, or
asks for research, a report, a comparison or an analysis. Quick look-ups
("weather in Pune", "who won yesterday") skip planning and go straight to the
tool agent, so they stay fast.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Send
from pydantic import BaseModel, Field

from agentic_chatbot.components.llm_loader import get_llm
from agentic_chatbot.core.settings import config_section
from agentic_chatbot.entity.chat_state import Chatbot
from agentic_chatbot.exception.exception import LLMConfigError
from agentic_chatbot.logging.logging_utils import ExecutionTimer
from agentic_chatbot.nodes.answer_guard import answer_config, finish_answer
from agentic_chatbot.nodes.events import emit, step
from agentic_chatbot.prompts.research_prompt import NO_SOURCES, PLAN_PROMPT, REFLECT_PROMPT, WRITE_PROMPT, today
from agentic_chatbot.services.claim_check import annotate, check_report
from agentic_chatbot.services.knowledge_base import get_knowledge_base
from agentic_chatbot.services.move_days import day_questions, is_move_question, move_days, timeline_question
from agentic_chatbot.services.prompt_guard import PRIVATE_SECTION, with_reminder
from agentic_chatbot.services.source_quality import rank_results, source_tier
from agentic_chatbot.services.spreadsheets import mentions_sheets, sheets_available
from agentic_chatbot.services.untrusted import TRUST_SECTION, fence, report, with_data
from agentic_chatbot.tools.web_tool import PROVIDER_LABELS, search_results, web_search_available
from agentic_chatbot.utils.message_builder import context_window, latest_user_text, message_text, strip_think, transcript
from agentic_chatbot.utils.structured import structured_invoke

logger = logging.getLogger(__name__)

PLAN_EXAMPLE = '{"sub_questions": [{"question": "<focused sub-question>", "query": "<3 to 8 word search query>"}]}'
REFLECT_EXAMPLE = (
    '{"sufficient": false, "follow_ups": [{"question": "<sub-question for a gap>", "query": "<search query>"}]}\n'
    'or, when the notes are enough: {"sufficient": true, "follow_ups": []}'
)

# Requests that deserve a planned, multi-search report rather than a quick look-up.
DEEP_INTENT = re.compile(
    r"\b(research|investigat\w*|deep[- ]?dive|in[- ]depth|comprehensive|thorough|detailed|"
    r"report (?:on|about)|write (?:a|an|me a) (?:report|analysis|overview|brief)|compare|comparison|versus|vs\.?|"
    r"pros and cons|analy[sz]e|analysis|landscape|overview of|state of|everything about)\b",
    re.I,
)
SEARCH_TIMEOUT_SECONDS = 40.0
# Search the document library too only when the request is about the user's files;
# otherwise unrelated passages (a system-design PDF in a question about Vanguard) crowd out the web sources.
DOC_INTENT = re.compile(r"\b(document|docs|pdf|paper|report i (?:uploaded|attached)|file|uploaded|attached|my notes|library|knowledge base)\b", re.I)
TIMELINE_HINT = re.compile(r"\b(timeline|day[- ]by[- ]day|daily moves|biggest (?:moves|drops|falls|gains))\b", re.I)


class SubQuestion(BaseModel):
    question: str = Field(description="A focused sub-question")
    query: str = Field(description="A short web search query for it")


class ResearchPlan(BaseModel):
    """Sub-questions that together answer the request."""

    sub_questions: list[SubQuestion] = Field(default_factory=list)


class Reflection(BaseModel):
    """Whether the research so far is enough to write the report."""

    sufficient: bool = Field(True, description="True when the notes already cover the request well")
    follow_ups: list[SubQuestion] = Field(default_factory=list, description="New sub-questions for the gaps")


class ResearchTask(TypedDict, total=False):
    index: int
    round: int
    question: str
    query: str
    use_docs: bool  # also search the document library


def _cfg() -> dict[str, Any]:
    return config_section("research")


async def _can_research() -> bool:
    return web_search_available() or await get_knowledge_base().has_documents()


async def choose_depth(state: Chatbot) -> str:
    if not await _can_research():
        return "quick"  # nothing to search: the agent explains that web search is off
    if state.mode == "deep_research":
        return "deep"
    text = latest_user_text(state.messages)
    if sheets_available() and mentions_sheets(text):
        return "quick"  # "analyse my refund sheet" is a calculation for the SQL tool, not web research
    return "deep" if DEEP_INTENT.search(text) else "quick"


def fallback_plan(question: str, count: int) -> list[SubQuestion]:
    """Used when the model can't produce a plan: a few generic angles on the question."""
    q = " ".join(question.split())[:160]
    year = datetime.now().year
    angles = [
        SubQuestion(question=q, query=q[:100]),
        SubQuestion(question=f"Latest developments: {q}", query=f"{q[:80]} latest {year}"),
        SubQuestion(question=f"Key facts and figures: {q}", query=f"{q[:80]} facts statistics"),
        SubQuestion(question=f"Different views and criticism: {q}", query=f"{q[:80]} analysis criticism"),
    ]
    return angles[: max(1, count)]


def _dedupe(questions: list[SubQuestion], seen: set[str], limit: int) -> list[SubQuestion]:
    out: list[SubQuestion] = []
    for sq in questions:
        query = " ".join((sq.query or sq.question).split())[:160]
        key = query.casefold()
        if not query or key in seen:
            continue
        seen.add(key)
        out.append(SubQuestion(question=" ".join(sq.question.split())[:240] or query, query=query))
        if len(out) >= limit:
            break
    return out


async def research_plan(state: Chatbot, config: RunnableConfig) -> dict:
    """Decide quick vs deep; for deep, break the request into sub-questions."""
    depth = await choose_depth(state)
    reset = {"research_notes": None, "research_questions": [], "research_round": 0}
    if depth == "quick":
        return {"research_depth": "quick", **reset}

    with ExecutionTimer("research_plan", logger_instance=logger):
        question = latest_user_text(state.messages)
        count = int(_cfg().get("max_sub_questions", 4))
        step("thinking", "Planning the research", question[:200], step_id="research-plan", status="running")

        history = context_window(state.messages[:-1], max_tokens=800)
        context = ""
        if state.summary or history:
            context = "\nConversation so far:\n" + (state.summary + "\n" if state.summary else "") + transcript(history, 400) + "\n"
        prompt = PLAN_PROMPT.format(today=today(), count=count, context=context, question=question)
        try:
            plan = await structured_invoke(ResearchPlan, prompt, PLAN_EXAMPLE, config=config)
            questions = _dedupe(plan.sub_questions, set(), count)
        except LLMConfigError:
            raise
        except Exception as exc:
            logger.warning("Research planning failed (%s: %s); using generic angles", type(exc).__name__, exc)
            questions = []
        if not questions:
            questions = _dedupe(fallback_plan(question, count), set(), count)
        if is_move_question(question) and not any(TIMELINE_HINT.search(q.query) for q in questions):
            # "Why did X fall in November?" is several days with different causes: start from the timeline,
            # and the gap check adds one search per big-move day it finds (services/move_days.py).
            text, query = timeline_question(question)
            questions = _dedupe([SubQuestion(question=text, query=query), *questions], set(), count)

        step("thinking", f"Planned {len(questions)} sub-question{'s' if len(questions) != 1 else ''}",
             "\n".join(f"{i}. {q.question}" for i, q in enumerate(questions, 1)), step_id="research-plan")
        use_docs = bool(DOC_INTENT.search(question)) or not web_search_available()
        tasks = [{"index": i, "round": 1, "question": q.question, "query": q.query, "use_docs": use_docs}
                 for i, q in enumerate(questions)]
        return {**reset, "research_depth": "deep", "research_round": 1, "research_questions": tasks}


def _pending(state: Chatbot) -> list[dict]:
    done = {(n.get("round"), n.get("index")) for n in state.research_notes}
    return [q for q in state.research_questions
            if q.get("round") == state.research_round and (q.get("round"), q.get("index")) not in done]


def route_after_plan(state: Chatbot) -> Any:
    if state.research_depth != "deep":
        return "agent"
    tasks = _pending(state)
    return [Send("research_worker", ResearchTask(**t)) for t in tasks] if tasks else "research_write"


def route_after_review(state: Chatbot) -> Any:
    tasks = _pending(state)
    return [Send("research_worker", ResearchTask(**t)) for t in tasks] if tasks else "research_write"


async def research_worker(task: ResearchTask, config: RunnableConfig) -> dict:
    """Search one sub-question (web, plus the document library when it has files). Runs in parallel."""
    cfg = _cfg()
    per_query = int(cfg.get("results_per_query", 5))
    chars = int(cfg.get("note_chars", 1200))
    step_id = f"research-{task['round']}-{task['index']}"
    step("tool", task["question"], task["query"], step_id=step_id, status="running", tool="web_search")

    note: dict[str, Any] = {**task, "provider": None, "answer": None, "results": [], "docs": [], "problem": ""}
    if web_search_available():
        try:
            provider, answer, results, problem = await asyncio.wait_for(
                search_results(task["query"]), timeout=SEARCH_TIMEOUT_SECONDS
            )
            # Filings, official sites and wire services before user-posted pages (services/source_quality.py).
            note.update(provider=provider, answer=answer, problem=problem, results=[
                {"title": r.get("title") or r.get("url", ""), "url": r["url"], "content": (r.get("content") or "").strip()[:chars]}
                for r in rank_results(results)[:per_query]
            ])
        except TimeoutError:
            note["problem"] = f"Search timed out after {SEARCH_TIMEOUT_SECONDS:.0f}s."
        except Exception as exc:
            logger.warning("Research search failed for %r: %s", task["query"], exc)
            note["problem"] = f"Search failed ({type(exc).__name__})."

    kb = get_knowledge_base()
    if task.get("use_docs") and await kb.has_documents():
        try:
            docs = await kb.search(task["question"])
            note["docs"] = [
                {"title": d.metadata.get("source_name", "document"), "page": d.metadata.get("page"),
                 "content": d.page_content.strip()[:chars]}
                for d in docs[:3]
            ]
        except Exception as exc:
            logger.info("Document search skipped in research: %s", exc)

    found = len(note["results"]) + len(note["docs"])
    via = PROVIDER_LABELS.get(note["provider"] or "", "")
    result = f"{found} source{'s' if found != 1 else ''}" + (f" via {via}" if via else "") if found else (note["problem"] or "Nothing found")
    items = [{"title": r["title"][:120], "url": r["url"]} for r in note["results"][:5]]
    items += [{"title": d["title"], "url": None} for d in note["docs"][:2]]
    step("tool", task["question"], task["query"], step_id=step_id, status="done" if found else "error",
         tool="web_search", result=result, items=items)
    return {"research_notes": [note]}


def _findings(notes: list[dict], per_note: int = 3) -> str:
    lines = []
    for n in sorted(notes, key=lambda x: (x.get("round", 0), x.get("index", 0))):
        lines.append(f"- {n['question']} (query: {n['query']})")
        items = n.get("results", [])[:per_note] + n.get("docs", [])[:1]
        if not items:
            lines.append("    nothing found")
        for r in items:
            lines.append(f"    * {r.get('title', '')}: {r.get('content', '')[:220]}")
    return "\n".join(lines)


async def research_review(state: Chatbot, config: RunnableConfig) -> dict:
    """Gap check: one model call deciding whether a follow-up round is worth it."""
    cfg = _cfg()
    if state.research_round >= int(cfg.get("max_rounds", 2)):
        return {}
    count = max(1, int(cfg.get("max_sub_questions", 4)) // 2)
    step("thinking", "Checking for gaps", "Reading what the searches found", step_id="research-review", status="running")
    prompt = REFLECT_PROMPT.format(
        today=today(),
        question=latest_user_text(state.messages),
        covered="\n".join(f"- {q['question']} (query: {q['query']})" for q in state.research_questions),
        findings=fence(_findings(state.research_notes)[:9000], "search results", kind="web").text,
        count=count,
    )
    seen = {q["query"].casefold() for q in state.research_questions}
    # One search per big-move day found in the notes, whatever the model decides below: a model reading
    # snippets tends to call a month's fall "covered" once it has found one cause (services/move_days.py).
    days = _move_day_follow_ups(state, seen)
    try:
        reflection = await structured_invoke(Reflection, prompt, REFLECT_EXAMPLE, config=config)
        model_follow = [] if reflection.sufficient else reflection.follow_ups
    except LLMConfigError:
        raise
    except Exception as exc:
        if not days:
            logger.warning("Research gap check failed (%s); writing the report", exc)
            step("thinking", "Checked for gaps", "Skipped: the model couldn't review the notes.", step_id="research-review")
            return {}
        logger.warning("Research gap check failed (%s); searching the big-move days only", exc)
        model_follow = []

    follow = [*days, *_dedupe(model_follow, seen, count)]
    if not follow:
        step("thinking", "Checked for gaps", "The sources cover the request.", step_id="research-review")
        return {}
    step("thinking", f"Found {len(follow)} gap{'s' if len(follow) != 1 else ''} to fill",
         "\n".join(f"- {q.question}" for q in follow), step_id="research-review")
    start = len(state.research_questions)
    nxt = state.research_round + 1
    use_docs = any(q.get("use_docs") for q in state.research_questions)
    tasks = [{"index": start + i, "round": nxt, "question": q.question, "query": q.query, "use_docs": use_docs}
             for i, q in enumerate(follow)]
    return {"research_round": nxt, "research_questions": [*state.research_questions, *tasks]}


def _move_day_follow_ups(state: Chatbot, seen: set[str]) -> list[SubQuestion]:
    """For "why did X fall/rise in <period>": a sub-question for each big-move day in the notes (``seen`` is
    updated with their queries so the model's follow-ups can't repeat them)."""
    question = latest_user_text(state.messages)
    limit = int(_cfg().get("max_move_days", 5))
    if limit <= 0 or state.research_round != 1 or not is_move_question(question):
        return []
    days = move_days(state.research_notes, question, limit=limit)
    out = []
    for text, query in day_questions(question, days, seen):
        seen.add(query.casefold())
        out.append(SubQuestion(question=text, query=query))
    if days:
        logger.info("Big-move days found: %s", ", ".join(f"{d.label} ({len(d.sources)} sources)" for d in days))
    return out


def _interleave(lists: list[list[tuple[dict, dict, str]]]) -> list[tuple[dict, dict, str]]:
    out: list[tuple[dict, dict, str]] = []
    for rank in range(max((len(x) for x in lists), default=0)):
        out.extend(x[rank] for x in lists if rank < len(x))
    return out


def _candidates(notes: list[dict]) -> list[tuple[dict, dict, str]]:
    """Every result as (note, item, kind), interleaved across sub-questions: each one's best result
    first, then each one's second best, and so on, so a size limit keeps every angle covered.
    User-posted pages (social posts, forums, trading apps: tier 3 in services/source_quality.py) come
    after every other source, so they are the first to go when there are more sources than fit."""
    ordered = sorted(notes, key=lambda x: (x.get("round", 0), x.get("index", 0)))
    good, low = [], []
    for n in ordered:
        web = [(n, r, "web") for r in n.get("results", [])]
        good.append([c for c in web if source_tier(c[1].get("url") or "") < 3] + [(n, d, "doc") for d in n.get("docs", [])])
        low.append([c for c in web if source_tier(c[1].get("url") or "") >= 3])
    return _interleave(good) + _interleave(low)


def number_sources(notes: list[dict], max_sources: int | None = None,
                   budget_chars: int | None = None, flagged: list | None = None,
                   texts: dict[int, str] | None = None) -> tuple[list[dict], str]:
    """Number distinct sources across all notes: (sources for the UI, text block for the writer).

    At most ``max_sources`` are kept, and their text is trimmed to share
    ``budget_chars``, so the writer's prompt fits a small model's context window.
    Each source is fenced as untrusted data, its title and address included (they come from the web too);
    sources that look like an injection attempt are added to ``flagged``.
    ``texts`` receives each source's number and the text the writer sees (title and excerpt),
    for the claim check after the report is written.
    """
    cfg = _cfg()
    max_sources = int(max_sources or cfg.get("max_report_sources", 16))
    budget_chars = int(budget_chars or cfg.get("source_budget_chars", 14000))

    picked: list[tuple[dict, dict, str]] = []
    seen: set[str] = set()
    for note, item, kind in _candidates(notes):
        key = item.get("url") if kind == "web" else f"doc:{item.get('title')}:{item.get('page')}:{item.get('content', '')[:40]}"
        if not key or key in seen:
            continue
        seen.add(key)
        picked.append((note, item, kind))
        if len(picked) >= max_sources:
            break

    per_source = max(200, budget_chars // max(len(picked), 1))
    sources: list[dict] = []
    blocks: list[str] = []
    for idx, (note, item, kind) in enumerate(picked, start=1):
        text = (item.get("content") or "")[:per_source]
        if texts is not None:
            texts[idx] = f"{item.get('title') or ''}\n{text}"
        if kind == "web":
            sources.append({"kind": "web", "index": idx, "title": item.get("title") or item["url"], "url": item["url"],
                            "snippet": text[:280]})
            wrapped = fence(f"Title: {item.get('title', '')}\nURL: {item['url']}\n\n{text}", item["url"], kind="web")
            blocks.append(f"[{idx}] Web page, found for: {note['question']}\n{wrapped.text}")
        else:
            where = f"{item.get('title')}, page {item['page']}" if item.get("page") else item.get("title")
            sources.append({"kind": "doc", "index": idx, "title": item.get("title"), "page": item.get("page"),
                            "snippet": text[:280]})
            wrapped = fence(text, str(where), kind="document")
            blocks.append(f"[{idx}] Uploaded document: {where} (cite as [{idx}] without a link)\n{wrapped.text}")
        if flagged is not None and wrapped.scan.suspicious:
            flagged.append(wrapped)
    return sources, "\n\n".join(blocks)


def findings_digest(sources: list[dict]) -> str:
    """Last resort when the model writes nothing: the sources found, so the search isn't wasted."""
    lines = [
        "## Research notes",
        "",
        "The model couldn't write the report this time (it returned an empty answer), so here is what the searches found. "
        "Try again, or pick a larger model in the model picker for full reports.",
        "",
    ]
    for s in sources:
        link = f"[{s['title']}]({s['url']})" if s.get("url") else f"{s['title']}" + (f", page {s['page']}" if s.get("page") else "")
        snippet = " ".join((s.get("snippet") or "").split())[:220]
        lines.append(f"{s['index']}. {link}" + (f": {snippet}" if snippet else ""))
    return "\n".join(lines)


def claim_check(answer: str, texts: dict[int, str]) -> str:
    """Check the report's figures against the sources it cites (services/claim_check.py).

    Adds a timeline stop and a ``claim_check`` event (saved in the message's metadata).
    With ``research.claim_check: annotate`` (the default), figures not found in their
    sources are listed under the report in a "Couldn't verify" section, replacing what
    was streamed; ``off`` skips the check.
    """
    cfg = _cfg()
    mode = str(cfg.get("claim_check", "annotate")).strip().lower()
    if mode in {"off", "false", "0", "no", "none"} or not texts or not answer:
        return answer
    try:
        result = check_report(answer, texts)
    except Exception:  # noqa: BLE001 - a checker bug must never cost the user their report
        logger.exception("Claim check failed; keeping the report as written")
        return answer
    summary = result.summary()
    emit({"type": "claim_check", **summary})
    checked, unverified = summary["claims_checked"], len(summary["unverified"])
    if not unverified:
        detail = (f"All {checked} claim{'s' if checked != 1 else ''} with figures match their sources."
                  if checked else "The report has no figures to check.")
        step("thinking", "Checked the figures", detail, step_id="research-check")
        return answer
    step("thinking", f"Couldn't verify {unverified} claim{'s' if unverified != 1 else ''}",
         "\n".join(f"- {u['text']} ({'; '.join(u['problems'])})" for u in summary["unverified"][:8]),
         step_id="research-check", status="error")
    logger.info("Claim check: %d of %d claims with figures not found in their sources", unverified, checked)
    annotated = annotate(answer, result, max_items=int(cfg.get("claim_check_max_items", 8)))
    emit({"type": "draft_reset"})
    emit({"type": "token", "text": annotated})
    return annotated


async def research_write(state: Chatbot, config: RunnableConfig) -> dict:
    """Write the cited report. Its tokens stream to the client as the answer.

    Small models sometimes return nothing when the prompt is long, so an empty
    answer is retried once with half the sources and shorter excerpts; if that
    is empty too, the user still gets the list of sources found.
    """
    with ExecutionTimer("research_write", logger_instance=logger):
        cfg = _cfg()
        max_sources = int(cfg.get("max_report_sources", 16))
        budget = int(cfg.get("source_budget_chars", 14000))
        searches = len(state.research_notes)
        question = latest_user_text(state.messages)

        user_context = ""
        if state.user_memories:
            user_context += f"\nAbout the user (from long-term memory):\n{state.user_memories}\n"
        if state.summary:
            user_context += f"\nEarlier in this conversation:\n{state.summary}\n"

        call_config, quiet = answer_config(config, question)
        answer, response_id, sources = "", None, []
        meta: dict[str, Any] = {}
        limit, chars = max_sources, budget
        for attempt in range(2):
            if attempt:  # the retry: half the sources (at least 2), a third of the text
                limit, chars = max(2, len(sources) // 2), budget // 3
            flagged: list = []
            texts: dict[int, str] = {}
            sources, block = number_sources(state.research_notes, limit, chars, flagged=flagged, texts=texts)
            if attempt == 0:
                report(flagged, step_id="safety-research")
            step("thinking", "Writing the report" if attempt == 0 else "Writing the report again, with fewer sources",
                 f"{len(sources)} sources from {searches} searches", step_id="research-write", status="running")
            if sources:
                emit({"type": "sources", "items": sources})
            system = WRITE_PROMPT.format(today=today(), user_context=user_context, question=question,
                                         trust=TRUST_SECTION + PRIVATE_SECTION)
            system = with_reminder(system, question)
            # The sources go into the user turn, fenced as data (services/untrusted.py), not into the system prompt.
            data = "Sources:\n\n" + (block or NO_SOURCES)
            messages = [SystemMessage(content=system), *with_data(context_window(state.messages, max_tokens=1200), data)]
            response = await get_llm("main").ainvoke(messages, config=call_config)
            answer, response_id = strip_think(message_text(response.content)), response.id
            if answer:
                answer, meta = finish_answer(answer, response, question, streamed=not quiet, route="research")
            if answer or not sources:
                break
            logger.warning("Report writer returned nothing (attempt %d, %d sources)", attempt + 1, len(sources))
            emit({"type": "draft_reset"})

        if not answer:
            answer = findings_digest(sources) if sources else "I couldn't find sources for this, so there is no report."
            step("thinking", "Listed the sources found", "The model returned an empty report twice.",
                 step_id="research-write", status="error")
        else:
            step("thinking", "Wrote the report", f"{len(sources)} sources", step_id="research-write")
            answer = claim_check(answer, texts)
        # Notes are only needed for this turn; clearing them keeps the saved thread small.
        return {"messages": [AIMessage(content=answer, id=response_id, response_metadata=meta)], "research_notes": None}
