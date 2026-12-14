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

Live (``--url``): against a running server, e.g. the Render deploy:

* cold start: time for the first /health answer (a sleeping free service wakes up);
* time to first token and full answer for chat turns (p50 / p95);
* document search latency (p50 / p95).

    python scripts/measure.py                       # local, offline, 3 runs
    python scripts/measure.py --runs 5 --json workspace/measure.json
    python scripts/measure.py --url https://reittia.onrender.com --api-key KEY --turns 5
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


def run_live(url: str, api_key: str, turns: int, searches: int) -> dict[str, Any]:
    import httpx

    headers = {"X-API-Key": api_key} if api_key else {}
    out: dict[str, Any] = {"url": url}
    with httpx.Client(base_url=url.rstrip("/"), headers=headers, timeout=120) as client:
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

        ttft, total, errors = [], [], 0
        for i in range(turns):
            started, first = time.perf_counter(), None
            try:
                with client.stream("POST", "/api/chat/stream", json={"message": f"In one sentence, what is {i + 2} squared?"}) as res:
                    if res.status_code != 200:
                        errors += 1
                        continue
                    for line in res.iter_lines():
                        if first is None and line.startswith("data:") and '"token"' in line:
                            first = time.perf_counter() - started
                ttft.append(first if first is not None else time.perf_counter() - started)
                total.append(time.perf_counter() - started)
            except httpx.HTTPError:
                errors += 1
        out["chat"] = {"turns": turns, "errors": errors, "ttft_p50_s": _pct(ttft, 0.5), "ttft_p95_s": _pct(ttft, 0.95),
                       "total_p50_s": _pct(total, 0.5), "total_p95_s": _pct(total, 0.95)}

        lat = []
        for _ in range(searches):
            t = time.perf_counter()
            r = client.post("/api/documents/search", json={"query": "limit", "all_documents": True})
            if r.status_code == 200:
                lat.append(time.perf_counter() - t)
        out["search"] = {"n": len(lat), "p50_s": _pct(lat, 0.5), "p95_s": _pct(lat, 0.95)}
    return out


def print_live(s: dict[str, Any]) -> None:
    print(f"Live: {s['url']}")
    print(f"  first /health (cold start if it was asleep): {s['first_health_s']:.2f} s  (status {s['health_status']})")
    print(f"  warm /health p50: {s['warm_health_p50_s']} s")
    c = s["chat"]
    print(f"  chat ({c['turns']} turns, {c['errors']} errors): first token p50 {c['ttft_p50_s']} s, p95 {c['ttft_p95_s']} s; "
          f"full answer p50 {c['total_p50_s']} s, p95 {c['total_p95_s']} s")
    q = s["search"]
    print(f"  document search ({q['n']}): p50 {q['p50_s']} s, p95 {q['p95_s']} s")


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
    parser.add_argument("--api-key", default="", help="live: an API key, if the server needs one")
    parser.add_argument("--turns", type=int, default=5, help="live: chat turns")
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
