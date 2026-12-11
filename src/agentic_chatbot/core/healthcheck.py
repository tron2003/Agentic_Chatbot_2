"""
Health check: is every service the backend needs actually working?

    python run.py --check            # quick checks (a few seconds), exit code 1 if something required is down
    python run.py --check --deep     # also calls the models: one tiny LLM answer, one embedding, one rerank

The server also prints the quick check in its terminal shortly after it starts
(``HEALTHCHECK_ON_START=false`` turns that off), and ``GET /api/health/services``
returns the same results as JSON.

Checked, each with its own time limit so one slow service can't hang the rest:

* Docker and the Postgres container (when the database is on this machine)
* Postgres: reachable, version, the pgvector extension, the app's tables
* LLM: answer model and routing model configured (key set, server reachable,
  model installed); ``--deep`` asks each for a one-word reply
* Embeddings: Ollama running, embedding model installed and loaded;
  ``--deep`` embeds one sentence
* Reranker: FlashRank installed and its model downloaded; ``--deep`` scores two passages
* Web search, workspace folder, MCP servers, external agents, and the API server itself
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from agentic_chatbot.core.flags import as_flag
from agentic_chatbot.core.settings import PROJECT_ROOT, config_section, get_settings

OK, WARN, FAIL, OFF = "ok", "warn", "fail", "off"
QUICK_TIMEOUT = 8.0
DEEP_TIMEOUT = 60.0
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"}


@dataclass
class Check:
    name: str
    status: str                 # ok | warn | fail | off
    detail: str
    fix: str | None = None
    required: bool = False      # a failed required check means the backend can't do its main job
    ms: int | None = None


class Skip(Exception):  # noqa: N818 - control flow, not an error
    """Raised by a check that doesn't apply to this setup."""


# ── helpers ───────────────────────────────────────────────────────────────────

def _http_json(url: str, timeout: float = 3.0, data: dict | None = None) -> Any:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310 - fixed local/configured URLs
        return json.loads(res.read().decode() or "null")


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return (text.splitlines()[0] if text else type(exc).__name__)[:200]


def _host(url: str | None) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def _ollama_url() -> str:
    block = config_section("embeddings").get("ollama") or {}
    return str(block.get("base_url") or "http://127.0.0.1:11434").rstrip("/")


def _ollama_models(base_url: str) -> tuple[set[str], set[str]]:
    """(installed, loaded) model names; raises when Ollama doesn't answer."""
    installed = {m["name"] for m in (_http_json(f"{base_url}/api/tags").get("models") or [])}
    try:
        loaded = {m["name"] for m in (_http_json(f"{base_url}/api/ps").get("models") or [])}
    except Exception:  # noqa: BLE001 - older Ollama without /api/ps
        loaded = set()
    return installed, loaded


def _has_model(names: set[str], model: str) -> bool:
    return model in names or f"{model}:latest" in names or any(n.split(":")[0] == model for n in names if ":" not in model)


# ── checks ────────────────────────────────────────────────────────────────────

def check_config(deep: bool) -> Check:
    s = get_settings()
    env_file = PROJECT_ROOT / ".env"
    if not env_file.exists():
        return Check("Config", WARN, f"{s.environment}; no .env file, using defaults and real environment variables",
                     fix="copy .env.example to .env and fill in your keys")
    return Check("Config", OK, f"{s.environment} · .env loaded · config/config.yaml")


def check_docker(deep: bool) -> Check:
    uri = get_settings().db_uri
    if not uri or _host(uri.replace("postgresql+psycopg", "postgresql")) not in LOCAL_HOSTS:
        raise Skip
    # On Windows, Docker Desktop also puts a shell script called plain "docker" on PATH; run the .exe.
    docker = (shutil.which("docker.exe") if sys.platform == "win32" else None) or shutil.which("docker")
    if not docker:
        return Check("Docker", WARN, "the docker command isn't installed; Postgres must be running some other way")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0  # type: ignore[attr-defined]
    run = {"capture_output": True, "text": True, "timeout": 6, "creationflags": flags}
    info = subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"], **run)  # noqa: S603
    if info.returncode != 0:
        return Check("Docker", FAIL, "Docker isn't running, so the Postgres container can't be up",
                     fix="start Docker Desktop, then: docker compose up -d db", required=True)
    fmt = '{{.Names}}|{{.Status}}|{{.Label "com.docker.compose.project.working_dir"}}'
    ps = subprocess.run([docker, "ps", "-a", "--filter", "label=com.docker.compose.service=db", "--format", fmt], **run)  # noqa: S603
    rows = [line.split("|", 2) for line in ps.stdout.splitlines() if line.count("|") == 2]
    here = str(PROJECT_ROOT).lower().rstrip("\\/")
    mine = [r for r in rows if r[2].lower().rstrip("\\/") == here] or rows
    if not mine:
        return Check("Docker", WARN, f"Docker {info.stdout.strip()} is running, but there's no Postgres container for this project",
                     fix="docker compose up -d db")
    name, status, _ = mine[0]
    if status.lower().startswith("up"):
        return Check("Docker", OK, f"Docker {info.stdout.strip()} · container {name}: {status}")
    return Check("Docker", FAIL, f"container {name} isn't running ({status})", fix="docker compose up -d db", required=True)


def check_postgres(deep: bool) -> Check:
    s = get_settings()
    if not s.db_uri:
        return Check("Postgres", WARN, "DB_URI not set: chat history, memory and documents are kept in memory and lost on restart",
                     fix="set DB_URI in .env and run: docker compose up -d db")
    import psycopg

    from agentic_chatbot.core.db import describe_target
    from agentic_chatbot.core.settings import pg_conninfo

    target = describe_target(s.db_uri)
    try:
        with psycopg.connect(pg_conninfo(s.db_uri), connect_timeout=3) as conn:
            version = conn.execute("SHOW server_version").fetchone()[0].split(" ")[0]
            vector = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
            tables = conn.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'chatbot_%' OR table_name = 'checkpoints'"
            ).fetchone()[0]
            chats = None
            if tables:
                try:
                    chats = conn.execute("SELECT count(*) FROM chatbot_conversations").fetchone()[0]
                except Exception:  # noqa: BLE001
                    conn.rollback()
    except Exception as exc:  # noqa: BLE001
        mode = "the server won't start (production)" if s.is_production else "the app falls back to memory and loses chats on restart"
        return Check("Postgres", FAIL, f"can't connect to {target} ({_first_line(exc)}); {mode}",
                     fix="start the database: docker compose up -d db (and Docker Desktop first)", required=True)
    parts = [target, f"PostgreSQL {version}"]
    status, fix = OK, None
    vector_on_same_db = (s.effective_vector_db_uri or "") == s.db_uri
    if vector:
        parts.append(f"pgvector {vector[0]}")
    elif vector_on_same_db:
        status, fix = WARN, "use the pgvector/pgvector image, or run: CREATE EXTENSION vector;"
        parts.append("pgvector missing (it's created on the first upload if the image has it)")
    parts.append(f"{chats} chats" if chats is not None else "tables are created on first start")
    return Check("Postgres", status, " · ".join(parts), fix=fix, required=True)


def check_vector_db(deep: bool) -> Check:
    s = get_settings()
    if not s.vector_db_uri or s.vector_db_uri == s.db_uri:
        raise Skip  # same database as above
    import psycopg

    from agentic_chatbot.core.db import describe_target
    from agentic_chatbot.core.settings import pg_conninfo

    try:
        with psycopg.connect(pg_conninfo(s.vector_db_uri), connect_timeout=3) as conn:
            vector = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    except Exception as exc:  # noqa: BLE001
        return Check("Vector DB", FAIL, f"can't connect to {describe_target(s.vector_db_uri)} ({_first_line(exc)})",
                     fix="check VECTOR_DB_URI in .env", required=True)
    return Check("Vector DB", OK if vector else WARN,
                 f"{describe_target(s.vector_db_uri)} · " + (f"pgvector {vector[0]}" if vector else "pgvector missing"))


def _llm_check(role: str, deep: bool) -> Check:
    from agentic_chatbot.components.llm_loader import KEY_ENV, describe_llm, get_llm, provider_config
    from agentic_chatbot.exception.exception import LLMConfigError

    info = describe_llm()[role]
    provider, model = info["provider"], info["model"]
    label = "LLM (answers)" if role == "main" else "LLM (routing)"
    if role == "router":
        main = describe_llm()["main"]
        if (provider, model) == (main["provider"], main["model"]):
            return Check(label, OK, "same model as answers")
    name = f"{provider} · {model}"
    try:
        llm = get_llm(role)  # type: ignore[arg-type]
    except LLMConfigError as exc:
        return Check(label, FAIL, f"{name}: {exc.public_message}", required=True,
                     fix=f"set {KEY_ENV.get(provider, 'the key')} in .env, or pick a model in the app")
    if provider == "demo":
        return Check(label, WARN, "demo model: scripted answers, no real model", fix="set LLM_PROVIDER in .env")
    base = str(provider_config(provider).get("base_url") or "")
    if provider == "ollama":
        try:
            installed, loaded = _ollama_models(base.rstrip("/") or "http://127.0.0.1:11434")
        except Exception as exc:  # noqa: BLE001
            return Check(label, FAIL, f"{name}: Ollama isn't answering at {base} ({_first_line(exc)})",
                         fix="start Ollama (ollama serve)", required=True)
        if not _has_model(installed, model):
            return Check(label, FAIL, f"{name}: model not installed", fix=f"ollama pull {model}", required=True)
    elif provider == "local":
        try:
            _http_json(f"{base.rstrip('/')}/models")
        except Exception as exc:  # noqa: BLE001
            return Check(label, FAIL, f"{name}: no OpenAI-compatible server at {base} ({_first_line(exc)})",
                         fix="start the local model server (LOCAL_BASE_URL)", required=True)
    if not deep:
        return Check(label, OK, f"{name} · key set" if provider in KEY_ENV else name, required=role == "main")
    from langchain_core.messages import HumanMessage

    from agentic_chatbot.utils.message_builder import message_text, strip_think

    started = time.monotonic()
    try:
        reply = llm.invoke([HumanMessage(content="Reply with the single word: OK")])
    except Exception as exc:  # noqa: BLE001
        text = _first_line(exc)
        hint = "rate limited: wait or pick another model" if "429" in text else "check the key, model name and credit"
        return Check(label, FAIL, f"{name}: the model call failed ({text})", fix=hint, required=True)
    answer = strip_think(message_text(reply.content)).strip()[:20] or "(empty)"
    return Check(label, OK, f"{name} · answered {answer!r} in {time.monotonic() - started:.1f} s", required=role == "main")


def check_llm_main(deep: bool) -> Check:
    return _llm_check("main", deep)


def check_llm_router(deep: bool) -> Check:
    return _llm_check("router", deep)


def check_embeddings(deep: bool) -> Check:
    from agentic_chatbot.components.embedding_loader import embedding_provider

    provider = embedding_provider()
    cfg = config_section("embeddings")
    if provider == "fake":
        return Check("Embeddings", WARN, "fake embeddings: document search returns random passages",
                     fix="set EMBEDDING_PROVIDER=ollama in .env")
    if provider == "openai":
        if not (cfg.get("openai") or {}).get("api_key"):
            return Check("Embeddings", FAIL, "OpenAI embeddings need OPENAI_API_KEY", fix="set OPENAI_API_KEY in .env", required=True)
        detail = f"openai · {(cfg.get('openai') or {}).get('model')}"
    elif provider == "gemini":
        from agentic_chatbot.components.embedding_loader import embedding_signature

        if not (cfg.get("gemini") or {}).get("api_key"):
            return Check("Embeddings", FAIL, "Gemini embeddings need GEMINI_API_KEY",
                         fix="set GEMINI_API_KEY in .env (free at aistudio.google.com)", required=True)
        try:
            detail = embedding_signature().replace(":", " · ")
        except Exception as exc:  # noqa: BLE001 - e.g. an unsupported GEMINI_EMBED_DIMENSIONS
            return Check("Embeddings", FAIL, getattr(exc, "public_message", None) or str(exc),
                         fix="set GEMINI_EMBED_DIMENSIONS to 768, 1536 or 3072", required=True)
    else:
        base = _ollama_url()
        model = str((cfg.get("ollama") or {}).get("model") or "qwen3-embedding:0.6b")
        keep = (cfg.get("ollama") or {}).get("keep_alive")
        try:
            installed, loaded = _ollama_models(base)
        except Exception as exc:  # noqa: BLE001
            autostart = as_flag((cfg.get("ollama") or {}).get("autostart"), True) and not get_settings().is_production
            return Check("Embeddings", WARN if autostart else FAIL,
                         f"Ollama isn't answering at {base} ({_first_line(exc)})"
                         + ("; the server starts it on the first upload" if autostart else ""),
                         fix="start Ollama (open the Ollama app, or: ollama serve)", required=not autostart)
        if not _has_model(installed, model):
            return Check("Embeddings", FAIL, f"Ollama is up, but {model} isn't installed", fix=f"ollama pull {model}", required=True)
        state = "loaded" if _has_model(loaded, model) else "not loaded yet (first use waits ~1 min)"
        detail = f"ollama · {model} · {state} · keep_alive {keep or '5m'}"
    if not deep:
        return Check("Embeddings", OK, detail, required=True)
    from agentic_chatbot.components.embedding_loader import get_embeddings

    started = time.monotonic()
    try:
        embeddings = get_embeddings()
        # Ask the model itself: the embedding cache would answer this fixed text after the first time.
        vector = getattr(embeddings, "inner", embeddings).embed_query("health check")
    except Exception as exc:  # noqa: BLE001
        return Check("Embeddings", FAIL, f"{detail}: embedding failed ({_first_line(exc)})",
                     fix="free some memory, or restart Ollama", required=True)
    return Check("Embeddings", OK, f"{detail} · {len(vector)}-dim vector in {time.monotonic() - started:.1f} s", required=True)


def check_reranker(deep: bool) -> Check:
    from agentic_chatbot.components.reranker import rerank_settings

    cfg = rerank_settings()
    if not cfg["enabled"]:
        return Check("Reranker", OFF, "off (rag.rerank)")
    if cfg["backend"] == "flashrank":
        try:
            import flashrank  # noqa: F401
        except ImportError:
            return Check("Reranker", WARN, "flashrank isn't installed, so passages aren't reranked",
                         fix="pip install flashrank==0.2.10")
        cached = (get_settings().workspace_dir / "models" / "flashrank" / cfg["model"]).is_dir()
        detail = f"flashrank · {cfg['model']} · " + ("model downloaded" if cached else "model downloads on first use")
    else:
        try:
            import sentence_transformers  # noqa: F401
        except ImportError:
            return Check("Reranker", WARN, "sentence-transformers isn't installed", fix="pip install sentence-transformers")
        detail = f"cross-encoder · {cfg['model']}"
    if not deep:
        return Check("Reranker", OK, detail)
    from langchain_core.documents import Document

    from agentic_chatbot.components.reranker import get_reranker

    started = time.monotonic()
    reranker = get_reranker()
    if reranker is None:
        return Check("Reranker", WARN, f"{detail}: the model couldn't be loaded (see the log)",
                     fix="check the internet connection for the first download")
    top = reranker.rerank("what stores vectors in postgres?",
                          [Document("Bananas are yellow."), Document("pgvector adds vector search to Postgres.")], 1)
    good = "pgvector" in top[0].page_content
    return Check("Reranker", OK if good else WARN, f"{detail} · scored in {time.monotonic() - started:.1f} s"
                 + ("" if good else " · picked the wrong passage"))


def check_web_search(deep: bool) -> Check:
    from agentic_chatbot.tools.web_tool import _preference, web_search_provider_label, web_search_providers

    mode = _preference()
    if mode == "off":
        return Check("Web search", OFF, "off (WEB_SEARCH_PROVIDER)")
    providers = web_search_providers()
    if not providers:
        return Check("Web search", WARN, "no provider available", fix="set TAVILY_API_KEY in .env")
    label = web_search_provider_label()
    if label and "tavily" not in label.lower() and mode in {"auto", "tavily"}:
        return Check("Web search", WARN, f"{label} (no TAVILY_API_KEY; DuckDuckGo rate-limits often)",
                     fix="set TAVILY_API_KEY in .env for reliable results")
    return Check("Web search", OK, " → ".join(str(p) for p in providers))


def check_workspace(deep: bool) -> Check:
    s = get_settings()
    try:
        s.uploads_dir.mkdir(parents=True, exist_ok=True)
        probe = s.uploads_dir / f".healthcheck-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check("Workspace", FAIL, f"can't write to {s.workspace_dir} ({_first_line(exc)})",
                     fix="check the folder's permissions or WORKSPACE_DIR", required=True)
    free = shutil.disk_usage(s.workspace_dir).free / 1024**3
    status = WARN if free < 2 else OK
    return Check("Workspace", status, f"{s.workspace_dir} · writable · {free:.1f} GB free",
                 fix="free some disk space" if status == WARN else None)


def check_mcp(deep: bool) -> Check:
    s = get_settings()
    if not s.enable_mcp:
        return Check("MCP servers", OFF, "off (ENABLE_MCP)")
    from agentic_chatbot.mcp.mcp_manager import mcp_manager

    servers = mcp_manager.configured()
    on = [n for n, st in servers.items() if st.enabled]
    if not on:
        return Check("MCP servers", OFF, "none switched on")
    connected = [n for n in on if n in mcp_manager.servers and getattr(mcp_manager.servers[n], "status", "") == "connected"]
    if mcp_manager.servers:  # inside the running server: report live state
        missing = sorted(set(on) - set(connected))
        return Check("MCP servers", WARN if missing else OK,
                     f"{len(connected)}/{len(on)} connected" + (f" · not connected: {', '.join(missing)}" if missing else ""),
                     fix="open Connections in the app to see why" if missing else None)
    return Check("MCP servers", OK, f"{len(on)} switched on ({', '.join(sorted(on))}); connected when the server starts")


def check_integrations(deep: bool) -> Check:
    from agentic_chatbot.integrations.config import get_integrations

    cfg = get_integrations()
    if cfg.error:
        return Check("Integrations", WARN, cfg.error, fix="fix config/integrations.yaml")
    agents = cfg.enabled_agents
    extras = [n for n, on in (("OpenAI API", cfg.openai_api.enabled), ("MCP server", cfg.mcp_server.enabled)) if on]
    if not agents and not extras:
        return Check("Integrations", OFF, "none switched on")
    down = []
    for agent in agents:
        try:
            urllib.request.urlopen(agent.base_url.rstrip("/") + "/models", timeout=2)  # noqa: S310
        except urllib.error.HTTPError:
            pass  # it answered (401/404 still means it's up)
        except Exception:  # noqa: BLE001
            down.append(agent.display)
    names = [a.display for a in agents] + extras
    return Check("Integrations", WARN if down else OK, ", ".join(names) + (f" · not reachable: {', '.join(down)}" if down else ""),
                 fix="start the agent's gateway, or switch it off in .env" if down else None)


def check_api_server(deep: bool) -> Check:
    port = os.getenv("PORT") or os.getenv("SERVER_PORT") or "8001"
    try:
        _http_json(f"http://127.0.0.1:{port}/health", timeout=2)
    except Exception:  # noqa: BLE001
        return Check("API server", OFF, f"not running on port {port}", fix="python run.py")
    try:
        meta = _http_json(f"http://127.0.0.1:{port}/api/meta", timeout=3)
    except Exception:  # noqa: BLE001 - e.g. API_KEYS set; the server is up, that's what this check is for
        return Check("API server", OK, f"running at http://127.0.0.1:{port}")
    # Postgres can be reachable while the running server still fell back to memory (pool or event-loop
    # problems at startup): chats are then lost on restart, so say so.
    if get_settings().db_uri and meta.get("persistence") != "postgres":
        return Check("API server", FAIL, f"running at http://127.0.0.1:{port}, but keeping chats in memory, not Postgres",
                     fix="restart it; if it persists, look for 'Postgres' errors at the top of its log", required=True)
    return Check("API server", OK, f"running at http://127.0.0.1:{port} · chats in {meta.get('persistence')}")


def check_file_storage(deep: bool) -> Check:
    """Where kept files (spreadsheet copies) live; a deep check lists the bucket once."""
    s = get_settings()
    kind = (s.file_storage or "local").strip().lower()
    if kind == "local":
        if s.is_production:
            return Check("File storage", WARN, "local disk: kept spreadsheets are lost when the host wipes it",
                         fix="on Render's free plan set FILE_STORAGE=supabase")
        return Check("File storage", OK, f"local · {s.workspace_dir / 'data'}")
    from agentic_chatbot.services.file_storage import get_file_storage

    try:
        storage = get_file_storage()
    except Exception as exc:  # noqa: BLE001 - missing settings
        return Check("File storage", FAIL, getattr(exc, "public_message", None) or str(exc),
                     fix="set SUPABASE_URL and SUPABASE_SERVICE_KEY in .env", required=True)
    detail = f"supabase · bucket {s.supabase_bucket}"
    if not deep:
        return Check("File storage", OK, detail, required=True)
    started = time.monotonic()
    try:
        files = storage.list("data")
    except Exception as exc:  # noqa: BLE001
        return Check("File storage", FAIL, f"{detail}: {_first_line(exc)}",
                     fix="check the key, and that the bucket exists and is private", required=True)
    return Check("File storage", OK, f"{detail} · {len(files)} kept file(s) · {time.monotonic() - started:.1f} s",
                 required=True)


def check_tracing(deep: bool) -> Check:
    """LangSmith tracing (core/tracing.py); a deep check signs in once with the key."""
    from agentic_chatbot.core import tracing

    s = get_settings()
    if (s.tracing or "off").strip().lower() != "langsmith":
        fix = "set TRACING=langsmith and LANGSMITH_API_KEY to trace each turn" if s.is_production else None
        return Check("Tracing", OFF, "off (TRACING)", fix=fix)
    info = tracing.describe()
    if not info["enabled"]:
        return Check("Tracing", WARN, "TRACING=langsmith but no LANGSMITH_API_KEY", fix="set LANGSMITH_API_KEY")
    rate = info["sample_rate"]
    detail = (f"langsmith · project {info['project']} · {rate:.0%} of turns"
              + (" · text hidden" if info["hide_content"] else ""))
    if not deep:
        return Check("Tracing", OK, detail)
    started = time.monotonic()
    try:
        next(iter(tracing.get_client().list_projects(limit=1)), None)
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "403" in text or "forbidden" in text.lower():
            # A "Tracing Only" key can write traces but not read them back: the recommended kind for a server.
            return Check("Tracing", OK, f"{detail} · write-only (Tracing Only) key · {time.monotonic() - started:.1f} s")
        return Check("Tracing", WARN, f"{detail}: {_first_line(exc)}",
                     fix="check LANGSMITH_API_KEY (and LANGSMITH_ENDPOINT for the EU region)")
    return Check("Tracing", OK, f"{detail} · key accepted · {time.monotonic() - started:.1f} s")


QUICK: list[Callable[[bool], Check]] = [
    check_config, check_docker, check_postgres, check_vector_db, check_llm_main, check_llm_router,
    check_embeddings, check_reranker, check_web_search, check_workspace, check_file_storage, check_mcp,
    check_integrations, check_tracing,
]


def run_checks(deep: bool = False, include_server: bool = False) -> list[Check]:
    """Run every check in parallel, each with a time limit. Never raises."""
    checks = [*QUICK, check_api_server] if include_server else list(QUICK)
    limit = DEEP_TIMEOUT if deep else QUICK_TIMEOUT
    names = {c: c.__name__.removeprefix("check_").replace("_", " ").title() for c in checks}
    pool = ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="healthcheck")
    began = time.monotonic()

    def timed(fn: Callable[[bool], Check]) -> Check:
        t0 = time.monotonic()
        check = fn(deep)
        check.ms = round((time.monotonic() - t0) * 1000)
        return check

    futures = {c: pool.submit(timed, c) for c in checks}
    results: list[Check] = []
    for fn, future in futures.items():
        try:
            check = future.result(timeout=max(0.1, limit - (time.monotonic() - began)))
        except Skip:
            continue
        except FutureTimeout:
            check = Check(names[fn], FAIL, f"no answer within {limit:.0f} s", required=fn in (check_postgres, check_llm_main),
                          ms=round(limit * 1000))
        except Exception as exc:  # noqa: BLE001 - a broken check must not hide the others
            check = Check(names[fn], WARN, f"the check itself failed: {_first_line(exc)}")
        results.append(check)
    pool.shutdown(wait=False, cancel_futures=True)
    return results


def summary(results: list[Check]) -> dict[str, Any]:
    failed = [c for c in results if c.status == FAIL]
    blocking = [c for c in failed if c.required]
    return {
        "status": "fail" if blocking else "degraded" if failed or any(c.status == WARN for c in results) else "ok",
        "ok": sum(c.status == OK for c in results),
        "warnings": sum(c.status == WARN for c in results),
        "failed": len(failed),
        "blocking": [c.name for c in blocking],
        "checks": [asdict(c) for c in results],
    }


# ── terminal output ───────────────────────────────────────────────────────────

def _supports_color(stream: Any) -> bool:
    if os.getenv("NO_COLOR") or not getattr(stream, "isatty", lambda: False)():
        return False
    if sys.platform == "win32":
        os.system("")  # noqa: S605,S607 - turns on ANSI colours in the Windows console
    return True


def _can_encode(stream: Any, text: str) -> bool:
    try:
        text.encode(getattr(stream, "encoding", None) or "utf-8")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def render(results: list[Check], title: str, stream: Any = None, deep: bool = False) -> str:
    stream = stream or sys.stdout
    color = _supports_color(stream)
    fancy = _can_encode(stream, "✓✗!–·")
    marks = {OK: "✓" if fancy else "OK", WARN: "!" if fancy else "!!", FAIL: "✗" if fancy else "XX", OFF: "–" if fancy else "--"}
    colors = {OK: "32", WARN: "33", FAIL: "31", OFF: "90"}

    def paint(text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if color else text

    width = max(len(c.name) for c in results) if results else 10
    lines = ["", paint(title, "1") + paint("  (quick: no model calls; add --deep to call them)" if not deep else "  (deep)", "90"), ""]
    for c in results:
        timing = paint(f"  {c.ms} ms", "90") if c.ms is not None and c.ms >= 1000 else ""
        detail = c.detail if fancy else c.detail.replace("·", "|").replace("→", "->").replace("–", "-")
        lines.append(f"  {paint(marks[c.status], colors[c.status])} {c.name.ljust(width)}  {detail}{timing}")
        if c.fix and c.status in (FAIL, WARN):
            lines.append(f"{' ' * (width + 6)}{paint('fix: ' + c.fix, colors[c.status])}")
    s = summary(results)
    verdict = {
        "ok": paint("Everything the backend needs is working.", "32"),
        "degraded": paint("The backend works, with the limits above.", "33"),
        "fail": paint(f"Not ready: {', '.join(s['blocking'])} must be fixed.", "31"),
    }[s["status"]]
    lines += ["", f"  {s['ok']} ok, {s['warnings']} warnings, {s['failed']} failed. {verdict}", ""]
    return "\n".join(lines)


def print_report(deep: bool = False, include_server: bool = True, stream: Any = None) -> int:
    """Run the checks and print them. Returns the exit code: 1 if a required service is down."""
    from agentic_chatbot.core.settings import load_env_file, reset_caches

    load_env_file()
    reset_caches()
    stream = stream or sys.stdout
    results = run_checks(deep=deep, include_server=include_server)
    s = get_settings()
    print(render(results, f"{s.app_name} health check", stream, deep=deep), file=stream, flush=True)
    return 1 if summary(results)["status"] == "fail" else 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Check every service the backend needs")
    parser.add_argument("--deep", action="store_true", help="Also call the models (LLM, embeddings, reranker)")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of the table")
    args = parser.parse_args(argv)
    if args.json:
        results = run_checks(deep=args.deep, include_server=True)
        print(json.dumps(summary(results), indent=2))
        return 1 if summary(results)["status"] == "fail" else 0
    return print_report(deep=args.deep)


if __name__ == "__main__":  # python -m agentic_chatbot.core.healthcheck
    raise SystemExit(main())
