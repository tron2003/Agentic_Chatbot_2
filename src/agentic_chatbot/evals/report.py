"""Render an eval report as Markdown (the JSON next to it has every detail)."""

from __future__ import annotations

from typing import Any


def _pct(v: Any) -> str:
    return "–" if v is None else f"{v * 100:.0f}%"


def _num(v: Any, digits: int = 2) -> str:
    return "–" if v is None else f"{v:.{digits}f}"


def _ms(v: Any) -> str:
    return "–" if v is None else (f"{v / 1000:.1f} s" if v >= 1000 else f"{v:.0f} ms")


def _cell(text: Any, limit: int = 90) -> str:
    s = " ".join(str(text or "").split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(report: dict[str, Any]) -> str:
    app = report.get("app") or {}
    kb = app.get("knowledge_base") or {}
    model = app.get("model") or {}
    lines = [
        f"# Eval report: {report['dataset']}",
        "",
        f"- Run: {report.get('started_at')} ({report.get('elapsed_s')} s)",
        f"- Answer model: {model.get('provider')}/{model.get('model')}",
        f"- Reranker: {(kb.get('rerank') or {}).get('backend')} {(kb.get('rerank') or {}).get('model')} "
        f"(on: {(kb.get('rerank') or {}).get('enabled')}); query rewrite on: {kb.get('rewrite_query')}",
        f"- Judge: {report['judge']['model']} × {report['judge']['runs']} run(s)" if report.get("judge") else "- Judge: off",
        "",
    ]
    if warm := report.get("warmup"):
        first = ", ".join(f"{kind} {ms} ms" for kind, ms in warm["first_ms"].items()) or "no successful request"
        lines.insert(-1, f"- Warm-up: {warm['requests']} request(s) discarded, {warm['errors']} error(s); "
                         f"first one: {first}")

    retrieval = report.get("retrieval")
    if retrieval:
        lines += [
            "## Retrieval",
            "",
            f"{retrieval['cases_with_gold']} questions with gold passages. A passage is relevant when it contains a gold quote.",
            "",
            "| Setting | Hit@k | Recall@k | MRR | nDCG@k | Follow-ups MRR | Standalone MRR | p50 latency |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for name, cfg in retrieval["configs"].items():
            s = cfg["summary"]
            a, f, st = s.get("all", {}), s.get("follow-up", {}), s.get("standalone", {})
            lines.append(f"| {name} | {_pct(a.get('hit'))} | {_pct(a.get('recall'))} | {_num(a.get('mrr'))} | "
                         f"{_num(a.get('ndcg'))} | {_num(f.get('mrr'))} | {_num(st.get('mrr'))} | "
                         f"{_ms(cfg['latency_ms']['p50'])} |")
        lines += ["", "**Hit@k**: a relevant passage is in the top k. **MRR**: 1 / rank of the first relevant passage "
                  "(1.0 = always first). **nDCG**: rewards relevant passages near the top.", ""]
        failed = {name: cfg.get("rewrite_failures") for name, cfg in retrieval["configs"].items() if cfg.get("rewrite_failures")}
        if failed:
            lines += ["> Rewriting fell back to the question as typed (rate limit or timeout) for "
                      + ", ".join(f"{n} question{'s' if n != 1 else ''} in **{name}**" for name, n in failed.items())
                      + ". Those rows under-count what rewriting does.", ""]
        last = list(retrieval["configs"].values())[-1]
        misses = [c for c in last["cases"] if not c.get("hit")]
        if misses:
            lines += [f"### Missed in the last setting ({len(misses)})", "", "| Case | Searched for | Top passage |", "|---|---|---|"]
            lines += [f"| {c['id']} | {_cell(c['search_query'], 60)} | {_cell(c['top'][0]['text'] if c['top'] else '', 70)} |"
                      for c in misses]
            lines.append("")

    answers = report.get("answers")
    if answers:
        s = answers["summary"]
        lines += [
            "## Answers",
            "",
            f"{s['cases']} questions, {s['errors']} errors. Latency p50 {_ms(s['latency_ms']['p50'])}, "
            f"p95 {_ms(s['latency_ms']['p95'])}.",
            "",
            "### Deterministic checks",
            "",
            "| Check | Score | What it means |",
            "|---|---|---|",
            f"| Route | {_pct(s.get('route_ok'))} | Router picked the expected route |",
            f"| Required facts | {_pct(s.get('must_include'))} | Exact strings (numbers, names) present in the answer |",
            f"| Citations valid | {_pct(s.get('citations_valid'))} | Every [n] points at a passage the answer was given |",
            f"| Citation precision | {_pct(s.get('citation_precision'))} | Cited passages that contain a gold quote |",
            f"| Gold passage given | {_pct(s.get('answer_hit'))} | The answer's passages included a gold one |",
            f"| Declined (heuristic) | {_pct(s.get('declined_heuristic'))} | Unanswerable questions answered with \"not in the documents\" |",
            "",
        ]
        if s.get("judge_errors"):
            lines += [f"> {s['judge_errors']} judge calls failed (see `error` in report.json): the model may be "
                      "rate limited, or didn't reply with JSON.", ""]
        judge = s.get("judge")
        if judge:
            lines += ["### LLM judge", "", "| Metric | Score | n | Stability |", "|---|---|---|---|"]
            for metric, v in judge.items():
                lines.append(f"| {metric} | {_pct(v['mean'])} | {v['n']} | {_pct(v['stability'])} |")
            lines += ["", "**Stability**: share of judge runs that agreed with the majority verdict "
                      "(run with `--judge-runs 3` to measure it). Check the judge against your own labels with "
                      "`evals/agreement.py` before trusting these numbers.", ""]

        lines += ["### Per question", "", "| Case | Route | Facts | Faithful | Correct | Answer |", "|---|---|---|---|---|---|"]
        for c in answers["cases"]:
            if c.get("error"):
                route = c.get("route") or "–"
                if c.get("route") and c.get("expected_route") and c["route"] != c["expected_route"]:
                    route += f" (expected {c['expected_route']})"
                lines.append(f"| {c['id']} | {route} | | | | error: {_cell(c['error'])} |")
                continue
            ch, j = c.get("checks", {}), c.get("judge", {})
            route = c.get("route") or "–"
            if c.get("expected_route") and c.get("route") != c["expected_route"]:
                route += f" (expected {c['expected_route']})"
            faithful = (j.get("faithfulness") or {}).get("score")
            correct = (j.get("correctness") or {}).get("verdict") or (j.get("abstention") or {}).get("verdict")
            lines.append(f"| {c['id']} | {route} | {_pct(ch.get('must_include'))} | {_pct(faithful)} | "
                         f"{correct or '–'} | {_cell(c.get('answer'))} |")
        lines.append("")

        flagged = []
        for c in answers["cases"]:
            for claim in ((c.get("judge") or {}).get("faithfulness") or {}).get("detail", {}).get("claims", []):
                if claim["verdict"] != "supported":
                    flagged.append((c["id"], claim))
        if flagged:
            lines += ["### Claims the judge couldn't find in the passages", "", "| Case | Verdict | Claim |", "|---|---|---|"]
            lines += [f"| {cid} | {cl['verdict']} | {_cell(cl['claim'], 120)} |" for cid, cl in flagged]
            lines.append("")
    return "\n".join(lines)
