"""Deep research coverage: source ranking and one search per big-move day (services/source_quality.py,
services/move_days.py, research_nodes). No network, no model: the gap-check model call is stubbed."""

import asyncio

from langchain_core.messages import HumanMessage

from agentic_chatbot.entity.chat_state import Chatbot
from agentic_chatbot.nodes import research_nodes
from agentic_chatbot.services import move_days as md
from agentic_chatbot.services.source_quality import rank_results, source_tier

QUESTION = "Why did Nvidia stock fall in November 2026?"

# Shaped like the notes of the 17 Dec run that missed 5 and 20 Nov: the days are there, the causes aren't.
NOTES = [
    {"round": 1, "index": 0, "question": "timeline", "query": "Nvidia stock biggest daily moves November 2026 timeline",
     "answer": None, "docs": [], "results": [
         {"title": "Nvidia's five worst days", "url": "https://shattered.io/nvidia-worst-days",
          "content": "Nov 5: closed at $181.60, down 9.3%. On 20 Nov the stock fell 14.0% to $125.53. "
                     "The S&P 500 rose 10% this year."},
         {"title": "Nvidia drops after CEO exit", "url": "https://www.reuters.com/technology/nvidia-ceo-2026-11-12/",
          "content": "Shares slid as much as 14% on November 12 after Jensen Huang resigned."},
         {"title": "My take on NVDA", "url": "https://www.linkedin.com/pulse/nvidia-lost-192-billion",
          "content": "On Nov. 9 Nvidia fell 4.3% when the board announced an investigation."},
     ]},
    {"round": 1, "index": 1, "question": "leadership", "query": "Jensen Huang resign November 2026",
     "answer": "Huang resigned on 12 November 2026, sending shares down 14%, and was reinstated on 23 November.",
     "docs": [], "results": [
         {"title": "Nvidia 8-K", "url": "https://www.sec.gov/Archives/edgar/data/1045810/nvda-8k.htm",
          "content": "On November 12, 2026, Jensen Huang notified the board of his resignation."},
         {"title": "Nvidia jumps on Huang return", "url": "https://www.trefis.com/stock/nvda/articles/nvda-up",
          "content": "NVDA surged 31.5% on Nov 23 as the board reinstated Huang. Revenue for October was flat."},
     ]},
]


# ── source quality ─────────────────────────────────────────────────────────

def test_source_tiers():
    assert source_tier("https://www.sec.gov/Archives/edgar/x.htm") == 0
    assert source_tier("https://investor.nvidia.com/news/press-release") == 0
    assert source_tier("https://data.treasury.gov/yields") == 0
    assert source_tier("https://www.reuters.com/markets/x") == 1
    assert source_tier("https://finance.yahoo.com/news/x") == 1
    assert source_tier("https://example-blog.io/post") == 2
    assert source_tier("https://www.linkedin.com/pulse/nvidia-x") == 3
    assert source_tier("https://www.forbes.com/sites/someone/2026/11/12/x") == 3, "contributor post"
    assert source_tier("https://news.ycombinator.com/item?id=1") == 2, "news. is not a newsroom"
    assert source_tier("not a url") == 2


def test_rank_results_keeps_engine_order_within_a_tier():
    results = [{"url": "https://www.linkedin.com/pulse/a"}, {"url": "https://blog.example/b"},
               {"url": "https://www.reuters.com/c"}, {"url": "https://apnews.com/d"}]
    assert [r["url"][-1] for r in rank_results(results)] == ["c", "d", "b", "a"]


def test_user_posted_sources_are_the_first_to_go():
    sources, _ = research_nodes.number_sources(NOTES, max_sources=4, budget_chars=2000)
    urls = [s["url"] for s in sources]
    assert len(urls) == 4
    assert not any("linkedin.com" in u for u in urls), "dropped while better sources were left"
    sources, _ = research_nodes.number_sources(NOTES, max_sources=10, budget_chars=2000)
    assert sources[-1]["url"].startswith("https://www.linkedin.com"), "kept last when there is room"


# ── big-move days ──────────────────────────────────────────────────────────

def test_move_question_detection_and_subject():
    assert md.is_move_question(QUESTION)
    assert md.is_move_question("What drove the rupee's slide in October?")
    assert not md.is_move_question("Write a report on Nvidia's data-centre business")
    assert not md.is_move_question("Why is the sky blue?")
    assert md.subject(QUESTION) == "Nvidia stock"
    assert md.period(QUESTION) == "November 2026"
    assert md.asked_months("Why did gold rise in May 2026?") == [5]
    assert md.asked_months("Why may gold rise?") == []


def test_move_days_finds_every_day_with_a_move_in_the_asked_month():
    days = md.move_days(NOTES, QUESTION, limit=10)
    assert [d.label for d in days] == ["5 November", "9 November", "12 November", "20 November", "23 November"]
    by_label = {d.label: d for d in days}
    assert len(by_label["12 November"].sources) == 2, "Reuters and the search summary; the 8-K has no move nearby"
    assert by_label["20 November"].biggest_pct == 14.0


def test_move_days_limit_keeps_the_best_supported_days():
    days = md.move_days(NOTES, QUESTION, limit=2)
    assert [d.label for d in days] == ["12 November", "23 November"], "two sources each beat one"


def test_dates_outside_the_asked_month_and_without_a_move_are_ignored():
    notes = [{"results": [{"url": "https://x.com/a", "content": "On Oct 6 it hit a record high after rising 3%. "
                           "The board meets on November 30 to discuss governance."}]}]
    assert md.move_days(notes, QUESTION) == [], "October is outside the question; 30 Nov has no move nearby"


def test_day_questions_skip_days_already_searched():
    days = md.move_days(NOTES, QUESTION, limit=10)
    asked = {"nvidia stock november 12 2026 fall", "huang resign 23 november 2026"}
    out = md.day_questions(QUESTION, days, asked)
    queries = [q for _, q in out]
    assert "Nvidia stock November 5 2026 fall" in queries
    assert not any("November 12 " in q or "November 23 " in q for q in queries)
    assert not any(q.endswith("November 1 2026 fall") for q in queries)
    question, _ = out[0]
    assert question == "What happened to Nvidia stock on 5 November 2026, and why?"


# ── the graph steps ────────────────────────────────────────────────────────

def _state(**kw):
    base = {"messages": [HumanMessage(content=QUESTION, id="1")], "research_round": 1,
            "research_questions": [{"index": n["index"], "round": 1, "question": n["question"], "query": n["query"]}
                                   for n in NOTES],
            "research_notes": NOTES}
    return Chatbot(**{**base, **kw})


def test_review_searches_move_days_even_when_the_model_says_enough(monkeypatch):
    async def sufficient(*_a, **_k):
        return research_nodes.Reflection(sufficient=True, follow_ups=[])

    monkeypatch.setattr(research_nodes, "structured_invoke", sufficient)
    out = asyncio.run(research_nodes.research_review(_state(), {}))
    new = [q for q in out["research_questions"] if q["round"] == 2]
    assert out["research_round"] == 2
    assert [q["query"] for q in new] == [f"Nvidia stock November {d} 2026 fall" for d in (5, 9, 12, 20, 23)]


def test_review_adds_model_gaps_after_the_days_and_survives_a_failed_model(monkeypatch):
    async def gaps(*_a, **_k):
        return research_nodes.Reflection(sufficient=False, follow_ups=[
            research_nodes.SubQuestion(question="Analyst views", query="Nvidia analyst downgrade November 2026"),
            research_nodes.SubQuestion(question="Same day again", query="Nvidia stock November 5 2026 fall"),
        ])

    monkeypatch.setattr(research_nodes, "structured_invoke", gaps)
    out = asyncio.run(research_nodes.research_review(_state(), {}))
    queries = [q["query"] for q in out["research_questions"] if q["round"] == 2]
    assert queries[-1] == "Nvidia analyst downgrade November 2026"
    assert queries.count("Nvidia stock November 5 2026 fall") == 1, "the model can't repeat a day query"

    async def broken(*_a, **_k):
        raise ValueError("bad json")

    monkeypatch.setattr(research_nodes, "structured_invoke", broken)
    out = asyncio.run(research_nodes.research_review(_state(), {}))
    assert out["research_round"] == 2, "the days are still searched when the gap check fails"


def test_review_leaves_other_questions_alone(monkeypatch):
    async def sufficient(*_a, **_k):
        return research_nodes.Reflection(sufficient=True, follow_ups=[])

    monkeypatch.setattr(research_nodes, "structured_invoke", sufficient)
    state = _state(messages=[HumanMessage(content="Write a report on Nvidia's data-centre business", id="1")])
    assert asyncio.run(research_nodes.research_review(state, {})) == {}
    monkeypatch.setattr(research_nodes, "_cfg", lambda: {"max_move_days": 0, "max_rounds": 2})
    assert asyncio.run(research_nodes.research_review(_state(), {})) == {}


def test_plan_starts_move_questions_with_a_timeline(monkeypatch):
    async def plan(*_a, **_k):
        return research_nodes.ResearchPlan(sub_questions=[
            research_nodes.SubQuestion(question=f"Angle {i}", query=f"nvidia angle {i}") for i in range(4)])

    async def can(*_a, **_k):
        return True

    monkeypatch.setattr(research_nodes, "structured_invoke", plan)
    monkeypatch.setattr(research_nodes, "_can_research", can)
    state = Chatbot(messages=[HumanMessage(content=QUESTION, id="1")], mode="deep_research")
    out = asyncio.run(research_nodes.research_plan(state, {}))
    queries = [q["query"] for q in out["research_questions"]]
    assert queries[0] == "Nvidia stock biggest daily moves November 2026 timeline"
    assert len(queries) == 4, "the timeline replaces the last angle, the plan doesn't grow"
