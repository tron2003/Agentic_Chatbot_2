"""Claim check for Deep research reports (services/claim_check.py) and the research regression eval
(evals/research.py). The examples come from a real report about Nvidia's November 2026 fall,
checked by hand against the sources. No network: web search and the writer are stubbed."""

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from agentic_chatbot.evals.research import load_cases, report_body, score
from agentic_chatbot.nodes import research_nodes
from agentic_chatbot.pipelines.chatbot_pipeline import ChatbotPipeline
from agentic_chatbot.services.claim_check import annotate, check_report

ROOT = Path(__file__).resolve().parents[1]

SOURCES = {
    1: "Nvidia stock fell 9.3% on Thursday, November 5, 2026, while the S&P 500 lost 4.4%.",
    2: "Nvidia shares fell as much as 14.3% on November 12. The stock dropped to an intraday low of $148.80, "
       "then finished at approximately $164.66, down 5.2%. NVIDIA will report its third-quarter fiscal 2027 "
       "results on November 17.",
    3: "The 2-year Treasury yield rose 17 basis points on November 10, 2026, closing at 4.73%.",
    4: "The stock rose 31.5% on November 23, the day its board said Jensen Huang was back as chief executive.",
}


def _problems(report: str) -> list[str]:
    return [p.describe() for c in check_report(report, SOURCES).flagged for p in c.problems]


def test_figures_found_in_the_cited_source_pass_including_rounding_and_hedges():
    report = ("Nvidia fell 9% on Nov 5 [1](https://a.example/1). It fell as much as 14% to ≈$149, "
              "then closed around $166 [2](https://a.example/2). The two-year yield closed at 4.73% [3]. "
              "On Nov 23 the stock rose 31% [4].")
    result = check_report(report, SOURCES)
    assert result.flagged == [], _problems(report)
    assert result.summary()["claims_checked"] == 4


def test_wrong_quarter_label_is_flagged():
    assert _problems("Q2 earnings on Nov 17 beat forecasts [2].") == ["Q2: not found in [2]"]
    assert _problems("Fiscal Q3 results came on Nov 17 [2].") == [], "'third-quarter' in the source matches Q3"


def test_figure_missing_from_its_source_or_uncited_is_flagged():
    assert _problems("Two-year yields rose ~18 bp to 4.73% [3].") == ["18 bp: not found in [3]"]
    assert _problems("Ten-year yields rose to 4.99% [Source 3].") == ["4.99%: not found in [3]"]
    assert _problems("It closed at $125.53 on Nov 20.") == ["$125.53: no source cited"]


def test_citation_to_a_source_that_does_not_exist_is_flagged():
    assert _problems("The stock jumped 31% on Nov 23 [9].") == ["cites [9], which isn't one of the sources"]


def test_citation_formats_tables_and_paragraph_level_citations():
    report = (
        "| Date | Event | Move |\n|---|---|---|\n"
        "| Nov 5 | Midterm selloff | -9.3% [1] |\n"
        "| Nov 12 | Huang resigns | -5.2% [Sources 2, 4] |\n\n"
        "The stock fell 9.3% on Nov 5. It bounced 31.5% on Nov 23 [1-4].\n"
    )
    assert check_report(report, SOURCES).flagged == [], "the first sentence borrows the paragraph's citation [1-4]"


def test_years_days_and_small_counts_are_not_checked():
    result = check_report("In November 2026, over 3 weeks, the stock fell on Nov 5 and Nov 12 [1].", SOURCES)
    assert result.summary()["figures_checked"] == 0 and result.flagged == []


def test_days_in_any_date_format_are_not_figures_but_amounts_next_to_them_are():
    # From a live Groq report: days before the month, day lists, and a range with a non-breaking hyphen.
    report = ("A probe announced on 9 Nov, the resignation on 12 Nov and the 17 Nov earnings [2]. "
              "The drops (Nov 5, 9, 12, 20) erased roughly $1.6 trillion [2]. Margins were cut to 71‑72 % [2].")
    assert _problems(report) == ["$1.6 trillion: not found in [2]", "72 %: not found in [2]"]
    assert _problems("Market share rose 12 points [1].") == ["12: not found in [1]"], "'market' isn't 'March'"
    assert _problems("Nvidia lagged the S&P 500 and the Nasdaq-100 while the S&P 500 lost 4.4% [1].") == []


def test_annotate_lists_unverified_claims_under_the_report():
    report = "## Nvidia\n\nQ2 earnings beat forecasts [2]. The yield rose 18 bp [3]."
    annotated = annotate(report, check_report(report, SOURCES))
    assert annotated.startswith(report)
    assert "### Couldn't verify" in annotated and "Q2: not found in [2]" in annotated and "18 bp" in annotated
    clean = "## Nvidia\n\nThe yield rose 17 bp [3]."
    assert annotate(clean, check_report(clean, SOURCES)) == clean


# ── in the research route ──────────────────────────────────────────────────────

def _stub_research(monkeypatch, report_text: str):
    async def fake_search(query):
        return "tavily", None, [
            {"title": "Nvidia earnings date", "url": "https://news.example/earnings",
             "content": "NVIDIA will report its third-quarter fiscal 2027 results on November 17."},
            {"title": "Yields jump", "url": "https://news.example/yields",
             "content": "The 2-year Treasury yield rose 17 basis points to 4.73%."},
        ], ""

    class Writer:
        async def ainvoke(self, messages, config=None):
            return AIMessage(content=report_text)

    real = research_nodes.get_llm
    monkeypatch.setattr(research_nodes, "search_results", fake_search)
    monkeypatch.setattr(research_nodes, "web_search_available", lambda: True)
    monkeypatch.setattr(research_nodes, "get_llm", lambda role="main": Writer() if role == "main" else real(role))


def _drain(pipeline, thread, message, **kw):
    async def go():
        return [e async for e in pipeline.stream(thread, message, **kw)]

    return asyncio.run(go())


def test_research_report_with_a_wrong_figure_gets_a_couldnt_verify_section(monkeypatch):
    _stub_research(monkeypatch, "## Nvidia\n\n**Summary.** Q2 earnings came on Nov 17 "
                                "[1](https://news.example/earnings). Yields rose 18 bp to 4.73% "
                                "[2](https://news.example/yields).")
    pipeline = ChatbotPipeline(InMemorySaver(), store=InMemoryStore())
    events = _drain(pipeline, "cc1", "why did nvidia fall", mode="deep_research")

    check = next(e for e in events if e["type"] == "claim_check")
    assert check["claims_checked"] == 2 and len(check["unverified"]) == 2
    assert any(e["type"] == "draft_reset" for e in events), "the streamed report is replaced by the annotated one"
    answer = next(e for e in events if e["type"] == "answer")["content"]
    assert "### Couldn't verify" in answer and "Q2: not found in [1]" in answer
    stop = [e["step"] for e in events if e["type"] == "step" and e["step"]["id"] == "research-check"][-1]
    assert stop["status"] == "error" and stop["title"] == "Couldn't verify 2 claims"


def test_research_report_that_matches_its_sources_is_left_alone(monkeypatch):
    text = ("## Nvidia\n\n**Summary.** Fiscal Q3 results came on Nov 17 [1](https://news.example/earnings). "
            "Yields rose 17 bp to 4.73% [2](https://news.example/yields).")
    _stub_research(monkeypatch, text)
    pipeline = ChatbotPipeline(InMemorySaver(), store=InMemoryStore())
    events = _drain(pipeline, "cc2", "why did nvidia fall", mode="deep_research")
    assert next(e for e in events if e["type"] == "answer")["content"] == text
    assert not any(e["type"] == "draft_reset" for e in events)
    assert next(e for e in events if e["type"] == "claim_check")["unverified"] == []


def test_claim_check_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(research_nodes, "_cfg", lambda: {"claim_check": False})
    assert research_nodes.claim_check("Q2 earnings [1].", {1: "third quarter"}) == "Q2 earnings [1]."


def test_claim_check_is_saved_in_the_message_metadata(client, stream, monkeypatch):
    _stub_research(monkeypatch, "## Nvidia\n\nQ2 earnings came on Nov 17 [1](https://news.example/earnings).")
    events = stream({"message": "why did nvidia fall", "mode": "deep_research"})
    meta = next(e for e in events if e["type"] == "done")["message"]["metadata"]
    assert meta["claim_check"]["claims_checked"] == 1
    assert meta["claim_check"]["unverified"][0]["problems"] == ["Q2: not found in [1]"]


# ── the regression eval ────────────────────────────────────────────────────────

def test_nvidia_regression_case_fails_the_original_report_and_passes_a_correct_one():
    case = next(c for c in load_cases(ROOT / "evals" / "datasets" / "research" / "cases.jsonl")
                if c.id == "nvidia-nov-2026-selloff")
    original = ("Nasdaq fell after the mid-term elections. Google launched two AI chips. Treasury yields rose. "
                "Jensen Huang resigned on Nov 12. Q2 earnings on Nov 17 beat forecasts. The board reinstated Huang, "
                "confirming that the leadership shock was the dominant catalyst.")
    bad = score(case, original, {"claim_check": {"claims_checked": 6, "unverified": [{}] * 4}})
    assert not bad["passed"]
    assert any("Anthropic" in m for m in bad["missing"])
    assert len(bad["mistakes"]) == 2 and any("unverified" in f for f in bad["failures"])

    fixed = ("After the midterm election, chip stocks fell. Google added two TPU systems. Treasury yields jumped. "
             "Huang resigned on 12 Nov. Fiscal third-quarter results came on 17 Nov. On 20 Nov the stock fell 14% "
             "after Anthropic's IPO failed to lift AI stocks. The board reinstated Huang on 23 Nov."
             "\n\n### Couldn't verify\n- \"Q2 earnings\" (Q2: not found in [2])")
    good = score(case, fixed, {"claim_check": {"claims_checked": 7, "unverified": [{}]}})
    assert good["passed"], good["failures"]
    assert "Couldn't verify" not in report_body(fixed), "the claim check's own section isn't scored"
