"""The model chosen in the UI's model picker.

With a database (``DB_URI``) it is kept in the ``chatbot_settings`` table
(services/app_settings.py), so it survives deploys and is the same on every copy
of the app. Without one it is saved as JSON (``config/model_selection.json`` by
default, ``MODEL_SELECTION_PATH`` to move it); an existing file is copied into the
database the first time one is configured. While a choice exists it overrides
``LLM_PROVIDER`` / ``ROUTER_PROVIDER`` and the model names from .env and
config.yaml; "Reset to .env" in the UI removes it.

    {"main": {"provider": "openrouter", "model": "openai/gpt-oss-20b:free"},
     "router": null}                      # null = route with the main model
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentic_chatbot.core.settings import PROJECT_ROOT
from agentic_chatbot.services import app_settings

logger = logging.getLogger(__name__)

PROVIDERS = ("openrouter", "groq", "gemini", "ollama", "claude", "openai", "local", "demo")
SETTING_KEY = "model_selection"

_lock = threading.Lock()
_cache: tuple[str, int, dict[str, Any] | None] | None = None  # (path, mtime_ns, data)


def selection_path() -> Path:
    return Path(os.environ.get("MODEL_SELECTION_PATH") or PROJECT_ROOT / "config" / "model_selection.json")


def _valid_choice(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    provider = str(value.get("provider") or "").strip().lower()
    model = str(value.get("model") or "").strip()
    if provider not in PROVIDERS:
        return None
    return {"provider": provider, "model": model}


def _parse(raw: Any, where: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    main = _valid_choice(raw.get("main")) if isinstance(raw, dict) else None
    if not main:
        logger.warning("Ignoring the model selection in %s: it has no valid main model", where)
        return None
    return {"main": main, "router": _valid_choice(raw.get("router"))}


def _read_file() -> dict[str, Any] | None:
    """The JSON file's contents as stored, or None (no file, or unreadable)."""
    path = selection_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable model selection %s: %s", path, exc)
        return None
    return raw if isinstance(raw, dict) else None


def load_selection() -> dict[str, Any] | None:
    """The saved choice, or None. Cached: the database is asked again every few seconds in the
    background, the file only when it changes."""
    global _cache
    if app_settings.uses_database():
        return _parse(app_settings.get(SETTING_KEY, legacy=_read_file), "the database")
    path = selection_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    if _cache and _cache[0] == str(path) and _cache[1] == mtime:
        return _cache[2]
    data = _parse(_read_file(), str(path))
    with _lock:
        _cache = (str(path), mtime, data)
    return data


def save_selection(main: dict[str, str], router: dict[str, str] | None) -> dict[str, Any]:
    data = {"main": main, "router": router, "updated_at": datetime.now(UTC).isoformat()}
    if app_settings.uses_database():
        app_settings.put(SETTING_KEY, data)
    else:
        path = selection_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with _lock:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, path)  # atomic, so a reader never sees half a file
    logger.info("Model selection saved: main=%s/%s router=%s", main["provider"], main["model"],
                f"{router['provider']}/{router['model']}" if router else "same as main")
    return data


def clear_selection() -> bool:
    if app_settings.uses_database():
        existed = app_settings.delete(SETTING_KEY)
        # The old file would otherwise be copied back in on the next start.
        selection_path().unlink(missing_ok=True)
    else:
        with _lock:
            try:
                selection_path().unlink()
                existed = True
            except FileNotFoundError:
                existed = False
    if existed:
        logger.info("Model selection cleared; using .env / config.yaml")
    return existed
