"""
Measure what matters for Render's free plan (512 MB, cold starts), so every
optimisation has a before and after number.

Local (default): starts the app in fresh Python processes and reports, as the
median of --runs:

* import time and memory (RSS) after ``import agentic_chatbot.api.app``;
* after ``create_app()``, after startup (the lifespan: stores, pipeline, warm-ups),
  and after first use (one upload of a Markdown file and a CSV, one document
  search and one spreadsheet query);
* which heavy libraries are loaded at each point (pandas, DuckDB, the reranker…).

``--offline`` (the default) uses the demo model, fake embeddings and no database,
so numbers are comparable between machines and commits. ``--real`` uses .env as is.

Live (``--url``): against a running server, e.g. the Render deploy, signed in as described in
``scripts/live_session.py`` (REITTIA_EMAIL / REITTIA_PASSWORD, or an API key):

* cold start: time for the first /health answer (a free service asleep after 15 idle minutes wakes up);
* time to first token and full answer, overall and per route (chat and documents), with which provider
  answered (fallbacks) and every error;
* upload and indexing time of the sample document, and document search latency (client and server side).

Everything runs in a throwaway "Measure …" project, deleted at the end with its chats and documents.

    python scripts/measure.py                       # local, offline, 3 runs
    python scripts/measure.py --runs 5 --json workspace/measure.json
    $env:REITTIA_EMAIL = "test@example.com"         # then, asked for the password:
    python scripts/measure.py --url https://reittia.onrender.com --turns 6 --json workspace/live.json
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# core/settings.py's marker of which variables came from .env. Not imported: importing the app here would
# distort the start-up being measured (tests/test_phase2_runtime.py checks the two names match).
_OWNED_ENV = "JUNCTION_DOTENV_KEYS"
sys.path.insert(0, str(ROOT / "src"))

HEAVY = (
    "pandas", "numpy", "duckdb", "openpyxl", "fpdf", "flashrank", "onnxruntime", "torch",
    "sentence_transformers", "transformers", "sqlalchemy", "langchain_postgres", "psycopg",
    "langgraph", "langchain_openai", "langchain_anthropic", "langchain_ollama", "openai", "anthropic",
    "mcp", "langchain_mcp_adapters", "pypdf", "docx", "tiktoken", "sympy", "scipy", "matplotlib",
)
OFFLINE_ENV = {
    "ENVIRONMENT": "development", "LLM_PROVIDER": "demo", "ROUTER_PROVIDER": "", "EMBEDDING_PROVIDER": "fake",
    "DB_URI": "", "VECTOR_DB_URI": "", "ENABLE_MCP": "false", "SERVE_FRONTEND": "false",
    "WEB_SEARCH_PROVIDER": "off", "OLLAMA_AUTOSTART": "false", "OLLAMA_WARMUP": "false", "RAG_RERANK": "false",
    "HEALTHCHECK_ON_START": "false", "AUTH_ENABLED": "false", "API_KEYS": "", "FILE_STORAGE": "local",
    "DEMO_TOKEN_DELAY": "0", "LOG_LEVEL": "WARNING", "RATE_LIMIT_PER_MINUTE": "1000",
}
# What Render will run, on top of .env (its keys and database stand in for Neon's): Gemini embeddings
# into a throwaway collection, no reranker, no MCP, no Ollama. Needs GEMINI_API_KEY and DB_URI in .env.
RENDER_ENV = {
    "EMBEDDING_PROVIDER": "gemini", "RAG_COLLECTION": "measure_tmp", "RAG_RERANK": "false",
    "ENABLE_MCP": "false", "OLLAMA_AUTOSTART": "false", "OLLAMA_WARMUP": "false", "SERVE_FRONTEND": "false",
    "HEALTHCHECK_ON_START": "false", "AUTH_ENABLED": "false", "API_KEYS": "", "LOG_LEVEL": "WARNING",
    "RATE_LIMIT_PER_MINUTE": "1000", "WEB_SEARCH_PROVIDER": "off",
}


# ── one measured start, in a fresh interpreter ─────────────────────────────────

def _rss_mb() -> float:
    import psutil

    return psutil.Process().memory_info().rss / 1024 / 1024


def _loaded() -> list[str]:
    return [m for m in HEAVY if m in sys.modules]


def child(workspace: str) -> dict[str, Any]:
    os.environ["WORKSPACE_DIR"] = workspace
    os.environ.setdefault("MODEL_SELECTION_PATH", str(Path(workspace) / "model_selection.json"))
    os.environ.setdefault("CONNECTIONS_PATH", str(Path(workspace) / "connections.json"))
    points: dict[str, Any] = {}
    base = _rss_mb()
    t0 = time.perf_counter()

    import agentic_chatbot.api.app as app_module

    points["import"] = {"s": time.perf_counter() - t0, "rss_mb": _rss_mb(), "loaded": _loaded()}
    t1 = time.perf_counter()
    app = app_module.create_app()
    points["create_app"] = {"s": time.perf_counter() - t1, "rss_mb": _rss_mb(), "loaded": _loaded()}

    from fastapi.testclient import TestClient

    t2 = time.perf_counter()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        points["startup"] = {"s": time.perf_counter() - t2, "rss_mb": _rss_mb(), "loaded": _loaded()}

        t3 = time.perf_counter()
        files = [("files", ("notes.md", b"# Notes\n\nThe Kestrel limit is 7 MB.\n", "text/markdown")),
                 ("files", ("sales.csv", b"party,amount\nAcme,100\nBolt,250\n", "text/csv"))]
        res = client.post("/api/documents", files=files)
        assert res.status_code == 200, res.text
        search = client.post("/api/documents/search", json={"query": "Kestrel limit", "all_documents": True})
        assert search.status_code == 200, search.text
        from agentic_chatbot.services import spreadsheets

        table, _ = spreadsheets.run_query("SELECT SUM(amount) AS total FROM sales")
        assert "350" in table
        points["first_use"] = {"s": time.perf_counter() - t3, "rss_mb": _rss_mb(), "loaded": _loaded()}
        # Leave no trace in a real database (--real / --render).
        for item in res.json()["results"]:
            if item.get("document"):
                client.delete(f"/api/documents/{item['document']['id']}")
    points["baseline_rss_mb"] = base
    return points


# ── local report ─────────────────────────────────────────────────────────────

def run_local(runs: int, profile: str) -> dict[str, Any]:
    import tempfile

    results = []
    for i in range(runs):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        overrides = {"offline": OFFLINE_ENV, "render": RENDER_ENV}.get(profile, {})
        env.update(overrides)
        # The child reloads .env, and refreshes every variable marked as coming from it (core/settings.py), which
        # would undo these overrides: with FILE_STORAGE=supabase in .env, the offline run used the real bucket.
        owned = [k for k in env.get(_OWNED_ENV, "").split(",") if k and k not in overrides]
        env[_OWNED_ENV] = ",".join(owned)
        with tempfile.TemporaryDirectory(prefix="reittia-measure-") as ws:
            proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--child", ws], env=env, cwd=ROOT,
                                  capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise SystemExit(f"Measured run {i + 1} failed:\n{proc.stderr[-3000:]}")
        line = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")][-1]
        results.append(json.loads(line))
    stages = ("import", "create_app", "startup", "first_use")
    summary: dict[str, Any] = {"runs": runs, "mode": profile, "python": sys.version.split()[0]}
    for stage in stages:
        summary[stage] = {
            "s": round(statistics.median(r[stage]["s"] for r in results), 3),
            "rss_mb": round(statistics.median(r[stage]["rss_mb"] for r in results), 1),
            "loaded": results[-1][stage]["loaded"],
        }
    summary["ready_s"] = round(sum(summary[s]["s"] for s in ("import", "create_app", "startup")), 3)
    summary["first_runs_s"] = [round(r["import"]["s"] + r["create_app"]["s"] + r["startup"]["s"], 3) for r in results]
    return summary


def print_local(s: dict[str, Any]) -> None:
    print(f"Local, {s['mode']}, median of {s['runs']} run(s), Python {s['python']}")
    print(f"{'stage':<12}{'time':>9}{'memory':>11}  heavy libraries loaded")
    for stage in ("import", "create_app", "startup", "first_use"):
        row = s[stage]
        print(f"{stage:<12}{row['s']:>8.2f}s{row['rss_mb']:>8.0f} MB  {', '.join(row['loaded']) or '-'}")
    print(f"Ready to serve after {s['ready_s']:.2f} s (each run: {', '.join(f'{x:.2f}' for x in s['first_runs_s'])} s)")


# ── live report ──────────────────────────────────────────────────────────────

def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = max(0, min(len(values) - 1, round(q * (len(values) - 1))))
    return round(values[k], 3)


def _send(client: Any, method: str, url: str, waits: list[float], **kwargs: Any) -> Any:
    """One request; on 429 (the per-user limit) wait as told and try again, up to 3 times."""
    for _ in range(3):
        res = client.request(method, url, **kwargs)
        if res.status_code != 429:
            return res
        wait = min(65.0, float(res.headers.get("retry-after") or 10))
        waits.append(wait)
        time.sleep(wait)
    return res


def _chat_turn(client: Any, message: str, project_id: str | None, waits: list[float]) -> Any:
    from live_session import TurnResult, read_turn

    for _ in range(3):
        started = time.perf_counter()
        with client.stream("POST", "/api/chat/stream", json={"message": message, "project_id": project_id}) as res:
            if res.status_code == 429:
                wait = min(65.0, float(res.headers.get("retry-after") or 10))
                waits.append(wait)
                time.sleep(wait)
                continue
            if res.status_code != 200:
                res.read()
                return TurnResult(status=res.status_code, error=f"HTTP {res.status_code}: {res.text[:120]}")
            return read_turn(res.iter_lines(), started)
    return TurnResult(status=429, error="rate limited three times")


def run_live(url: str, api_key: str, turns: int, searches: int, client: Any = None) -> dict[str, Any]:
    """``client``: tests pass a FastAPI TestClient (an httpx.Client) instead of reaching ``url``."""
    import contextlib

    import httpx
    from live_session import QUESTIONS, Credentials, create_project, delete_project, sign_in, upload_sample

    creds = Credentials.from_env(api_key)
    out: dict[str, Any] = {"url": url, "signed_in_as": creds.describe(), "when": time.strftime("%Y-%m-%d %H:%M")}
    waits: list[float] = []
    if client is None:
        client = httpx.Client(base_url=url.rstrip("/"), headers=creds.headers(), timeout=180)
    else:
        client.headers.update(creds.headers())
        client = contextlib.nullcontext(client)
    with client as client:
        t = time.perf_counter()
        r = client.get("/health")
        out["first_health_s"] = round(time.perf_counter() - t, 3)   # includes waking a sleeping service
        out["health_status"] = r.status_code
        warm = []
        for _ in range(3):
            t = time.perf_counter()
            client.get("/health")
            warm.append(time.perf_counter() - t)
        out["warm_health_p50_s"] = _pct(warm, 0.5)
        if not creds.present:
            out["note"] = "Not signed in: set REITTIA_EMAIL (and REITTIA_PASSWORD) or --api-key for chat and search."
            return out

        sign_in(client, creds)
        project_id = create_project(client, f"Measure {time.strftime('%Y-%m-%d %H:%M')}")
        try:
            t = time.perf_counter()
            doc = upload_sample(client, project_id)
            out["upload"] = {"seconds": round(time.perf_counter() - t, 3),
                             "passages": (doc.get("document") or {}).get("chunks")}

            results = []
            for i in range(turns):  # alternate: a general question, then one about the uploaded document
                kind = "rag" if i % 2 else "chat"
                r = _chat_turn(client, QUESTIONS[kind], project_id, waits)
                results.append((kind, r))
            ok = [r for _, r in results if not r.error]
            by_route: dict[str, dict[str, Any]] = {}
            for route in sorted({r.route or "?" for r in ok}):
                rs = [r for r in ok if (r.route or "?") == route]
                by_route[route] = {"n": len(rs), "ttft_p50_s": _pct([r.ttft_s for r in rs], 0.5),
                                   "total_p50_s": _pct([r.total_s for r in rs], 0.5)}
            out["chat"] = {
                "turns": turns, "errors": [r.error for _, r in results if r.error],
                "ttft_p50_s": _pct([r.ttft_s for r in ok], 0.5), "ttft_p95_s": _pct([r.ttft_s for r in ok], 0.95),
                "total_p50_s": _pct([r.total_s for r in ok], 0.5), "total_p95_s": _pct([r.total_s for r in ok], 0.95),
                "by_route": by_route,
                "routing": [{"asked": kind, "route": r.route} for kind, r in results],
                "answered_by": [r.answered_by for r in ok],
                "fallbacks": sum(1 for r in ok if r.fallback_from),
                "model": next((r.model for r in ok if r.model), None),
                # Prompt caching: the share of prompt tokens the providers served from cache, per turn and in all.
                "input_tokens": sum(r.input_tokens for r in ok),
                "cached_tokens": sum(r.cached_tokens for r in ok),
                "cache_hit_per_turn": [round(r.cached_tokens / r.input_tokens, 2) if r.input_tokens else None
                                       for r in ok],
            }
            c = out["chat"]
            c["cache_hit_rate"] = round(c["cached_tokens"] / c["input_tokens"], 3) if c["input_tokens"] else None

            client_s, server_ms = [], []
            for _ in range(searches):
                t = time.perf_counter()
                res = _send(client, "POST", "/api/documents/search", waits, json={
                    "query": "maximum message size", "project_id": project_id, "rewrite": False})
                if res.status_code == 200:
                    client_s.append(time.perf_counter() - t)
                    server_ms.append(float(res.json().get("elapsed_ms") or 0))
            out["search"] = {"n": len(client_s), "p50_s": _pct(client_s, 0.5), "p95_s": _pct(client_s, 0.95),
                             "server_p50_ms": _pct(server_ms, 0.5), "server_p95_ms": _pct(server_ms, 0.95)}
        finally:
            delete_project(client, project_id)
    out["rate_limit_waits_s"] = [round(w, 1) for w in waits]
    return out


def print_live(s: dict[str, Any]) -> None:
    print(f"Live: {s['url']}  ({s.get('when', '')}, signed in as {s.get('signed_in_as')})")
    print(f"  first /health (cold start if it was asleep): {s['first_health_s']:.2f} s  (status {s['health_status']})")
    print(f"  warm /health p50: {s['warm_health_p50_s']} s")
    if s.get("note"):
        print(f"  {s['note']}")
        return
    u = s["upload"]
    print(f"  upload + indexing of the sample document: {u['seconds']:.2f} s ({u['passages']} passages)")
    c = s["chat"]
    print(f"  chat ({c['turns']} turns, {len(c['errors'])} errors, model {c['model']}): first token p50 "
          f"{c['ttft_p50_s']} s, p95 {c['ttft_p95_s']} s; full answer p50 {c['total_p50_s']} s, p95 {c['total_p95_s']} s")
    for route, row in c["by_route"].items():
        print(f"    {route:<6} {row['n']} turns: first token p50 {row['ttft_p50_s']} s, full answer p50 {row['total_p50_s']} s")
    routing = ", ".join(f"{x['asked']}->{x['route']}" for x in c["routing"])
    print(f"    routing: {routing}")
    print(f"    answered by: {', '.join(sorted(set(c['answered_by'])))}; fallbacks: {c['fallbacks']}")
    if c.get("input_tokens"):
        per_turn = ", ".join("-" if x is None else f"{x:.0%}" for x in c["cache_hit_per_turn"])
        print(f"    prompt cache: {c['cached_tokens']:,} of {c['input_tokens']:,} prompt tokens from cache "
              f"({c['cache_hit_rate']:.0%}); per turn: {per_turn}")
    elif c.get("turns"):
        print("    prompt cache: the providers reported no token usage")
    for err in c["errors"]:
        print(f"    error: {err}")
    q = s["search"]
    print(f"  document search ({q['n']}): p50 {q['p50_s']} s, p95 {q['p95_s']} s "
          f"(server {q['server_p50_ms']} / {q['server_p95_ms']} ms)")
    if s.get("rate_limit_waits_s"):
        print(f"  waited for the per-user rate limit: {s['rate_limit_waits_s']} s")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure start-up, memory and latency.")
    parser.add_argument("--child", metavar="WORKSPACE", help=argparse.SUPPRESS)
    parser.add_argument("--runs", type=int, default=3, help="local: fresh processes to measure (median)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", dest="profile", action="store_const", const="offline", default="offline",
                      help="local: demo model, fake embeddings, no database (default)")
    mode.add_argument("--render", dest="profile", action="store_const", const="render",
                      help="local: what Render runs (Gemini embeddings, no reranker, no MCP) with .env's keys and database")
    mode.add_argument("--real", dest="profile", action="store_const", const="real", help="local: use .env as it is")
    parser.add_argument("--url", help="measure a running server instead")
    parser.add_argument("--api-key", default="", help="live: an API key (else REITTIA_EMAIL / REITTIA_PASSWORD)")
    parser.add_argument("--turns", type=int, default=6, help="live: chat turns (half general, half documents)")
    parser.add_argument("--searches", type=int, default=10, help="live: document searches")
    parser.add_argument("--json", help="also write the results to this file")
    args = parser.parse_args(argv)

    if args.child:
        print(json.dumps(child(args.child)))
        return 0
    if args.url:
        result = run_live(args.url, args.api_key, args.turns, args.searches)
        print_live(result)
    else:
        result = run_local(max(1, args.runs), args.profile)
        print_local(result)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"Saved {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
