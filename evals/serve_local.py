"""
Start a throwaway server for eval runs: nothing is kept, and the database and file bucket in .env are not used.

    python evals/serve_local.py            # http://127.0.0.1:8001, stop with Ctrl+C

Chats, documents and vectors live in memory. Model keys come from .env. Answers use EVAL_PROVIDER, or Groq when
there is a key, not the model picker's saved choice. One process without reload on purpose: on Windows a child process drops empty variables, and would
read DB_URI from .env again.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

# Set before the app loads .env: a variable that already exists wins over the file.
os.environ.update({
    "ENVIRONMENT": "development",
    "DB_URI": "",
    "VECTOR_DB_URI": "",
    "FILE_STORAGE": "local",
    "SUPABASE_URL": "",
    "SUPABASE_SERVICE_KEY": "",
    "AUTH_ENABLED": "false",
    "API_KEYS": "",
    "RATE_LIMIT_PER_MINUTE": "1000",
})


def choose_model() -> str | None:
    """Answer evals with one fixed provider, leaving the app's saved model choice alone. EVAL_PROVIDER (shell or
    .env) names it; otherwise Groq when .env has a key. ``openrouter/free`` picks a different model each time and
    its free daily limit runs out partway through a dataset."""
    env = {**dotenv_values(ROOT / ".env"), **os.environ}
    provider = env.get("EVAL_PROVIDER") or ("groq" if env.get("GROQ_API_KEY") else None)
    if provider:
        os.environ.update({"LLM_PROVIDER": provider, "ROUTER_PROVIDER": "",
                           "MODEL_SELECTION_PATH": str(ROOT / "workspace" / "eval_model_selection.json")})
    return provider


def main() -> None:
    import uvicorn
    provider = choose_model()
    print(f"Eval server: in memory, model provider {provider or 'as saved'}, http://127.0.0.1:{os.getenv('EVAL_PORT', '8001')}")

    from agentic_chatbot.core.settings import get_settings

    settings = get_settings()
    if settings.db_uri or settings.effective_vector_db_uri:
        raise SystemExit("A database is still configured (check config/config.yaml); not starting.")
    uvicorn.run("backend_api:app", host="127.0.0.1", port=int(os.getenv("EVAL_PORT", "8001")),
                loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto", log_level="warning")


if __name__ == "__main__":
    main()
