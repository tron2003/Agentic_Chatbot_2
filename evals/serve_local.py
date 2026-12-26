"""
Start a server for eval runs that never touches the live database or file bucket.

    python evals/serve_local.py            # http://127.0.0.1:8001, stop with Ctrl+C

``DB_URI`` in .env is used only when it points at this computer (Docker Postgres). Any other database, such as
Neon, is left alone and everything is kept in memory instead. Answers use EVAL_PROVIDER, or Groq when .env has a
key; the first line it prints names the model. One process, without reload, on purpose: on Windows a child process
drops empty variables and would read the live DB_URI from .env again.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]


def is_local(uri: str | None) -> bool:
    """True for a database on this computer. Anything unusual (several hosts, a host= option) counts as not local."""
    try:
        parts = urlsplit((uri or "").strip())
        return (parts.scheme.startswith("postgres") and "," not in parts.netloc and "host" not in parts.query
                and parts.hostname in {"localhost", "127.0.0.1", "::1"})
    except ValueError:
        return False


def local_only(name: str) -> str:
    """The database set in the shell or .env, or "" (keep things in memory) when it isn't on this computer."""
    uri = os.environ.get(name) or dotenv_values(ROOT / ".env").get(name)
    return uri if uri and is_local(uri) else ""


def isolate() -> None:
    """Point the server away from live services. Call before the app is imported: it then loads .env, where a
    variable that already exists wins over the file."""
    os.environ.update({
        "ENVIRONMENT": "development",
        "DB_URI": local_only("DB_URI"),
        "VECTOR_DB_URI": local_only("VECTOR_DB_URI"),
        "FILE_STORAGE": "local",
        "SUPABASE_URL": "",
        "SUPABASE_SERVICE_KEY": "",
        "AUTH_ENABLED": "false",
        "API_KEYS": "",
        "RATE_LIMIT_PER_MINUTE": "1000",
    })


def choose_model() -> None:
    """Answer evals with one fixed provider: EVAL_PROVIDER (shell or .env), else Groq when .env has a key.
    ``openrouter/free`` picks a different model each time and its free daily limit runs out partway through a
    dataset. The app's saved model choice isn't changed; one made after LLM_PROVIDER was set to this provider
    still wins."""
    env = {**dotenv_values(ROOT / ".env"), **os.environ}
    provider = env.get("EVAL_PROVIDER") or ("groq" if env.get("GROQ_API_KEY") else None)
    if provider:
        os.environ.update({"LLM_PROVIDER": provider, "ROUTER_PROVIDER": "",
                           "MODEL_SELECTION_PATH": str(ROOT / "workspace" / "eval_model_selection.json")})


def main() -> None:
    import uvicorn

    isolate()
    choose_model()
    from agentic_chatbot.components.llm_loader import active_model
    from agentic_chatbot.core.settings import get_settings

    settings = get_settings()
    used = [uri for uri in (settings.db_uri, settings.effective_vector_db_uri) if uri]
    if not all(is_local(uri) for uri in used):
        raise SystemExit("A database that isn't on this computer is configured (check config/config.yaml); not starting.")
    where = "local Postgres" if used else "memory"
    print(f"Eval server: data in {where}, model {'/'.join(active_model())}, "
          f"http://127.0.0.1:{os.getenv('EVAL_PORT', '8001')}", flush=True)
    uvicorn.run("backend_api:app", host="127.0.0.1", port=int(os.getenv("EVAL_PORT", "8001")),
                loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto", log_level="warning")


if __name__ == "__main__":
    main()
