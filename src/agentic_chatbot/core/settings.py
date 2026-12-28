"""
Application settings.

Two sources, each with a clear job:

* Environment variables (and ``.env``) hold secrets and deployment details:
  API keys, database URLs, CORS origins, auth keys, rate limits.
* ``config/config.yaml`` holds model and pipeline tuning (providers, model
  names, RAG parameters, agent limits). Values in the YAML may reference
  environment variables with ``${VAR}`` or ``${VAR:-default}``.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"

# Names of the variables that were put into os.environ from .env (rather than
# set by the real environment). Kept in the environment itself so the dev
# server's reloader child process, which inherits os.environ, still knows which
# values came from the file and may be refreshed when the file changes.
_OWNED_ENV = "JUNCTION_DOTENV_KEYS"


def _owned_keys() -> set[str]:
    return {k for k in os.environ.get(_OWNED_ENV, "").split(",") if k}


def load_env_file() -> None:
    """Apply ``.env`` to ``os.environ``.

    Variables set by the real environment (shell, Docker, Render) always win,
    as before. Variables that came from ``.env`` are updated when the file
    changes, and removed when they are deleted from it.
    """
    values = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    owned = _owned_keys()
    for key in list(owned):
        if key not in values:
            os.environ.pop(key, None)
            owned.discard(key)
    for key, value in values.items():
        if value is None:
            continue
        if key in os.environ and key not in owned:
            continue  # set by the real environment
        os.environ[key] = value
        owned.add(key)
    os.environ[_OWNED_ENV] = ",".join(sorted(owned))


def _watched_files() -> list[Path]:
    config = Path(os.environ.get("CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    return [ENV_FILE, config]


def _fingerprint() -> tuple[int, ...]:
    stamps = []
    for path in _watched_files():
        try:
            stamps.append(path.stat().st_mtime_ns)
        except OSError:
            stamps.append(0)
    return tuple(stamps)


# Load .env early so that YAML ${VAR} expansion sees the same values.
load_env_file()
_watch_state: tuple[int, ...] | None = _fingerprint()
_watch_lock = threading.Lock()

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` / ``${VAR:-default}`` inside YAML values."""
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, str):

        def _sub(match: re.Match) -> str:
            name, default = match.group(1), match.group(2)
            env = os.getenv(name)
            if env is None or env == "":
                return default if default is not None else ""
            return env

        expanded = _ENV_PATTERN.sub(_sub, value)
        # Keep YAML-style typing for whole-value substitutions ("0.3" -> 0.3).
        if expanded != value and _ENV_PATTERN.fullmatch(value.strip()):
            try:
                return yaml.safe_load(expanded) if expanded != "" else None
            except yaml.YAMLError:
                return expanded
        return expanded
    return value


class Settings(BaseSettings):
    """Environment-driven settings. See ``.env.example`` for documentation."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    environment: str = Field("development", description="development | production")
    app_name: str = "Reittiä"  # shown in the UI and to connected apps; APP_NAME in .env overrides it
    # Who built the assistant, for "who made you?" (identity guardrail). Empty: not mentioned.
    assistant_made_by: str = ""
    app_version: str = "2.6.0"

    # Paths
    config_path: Path = PROJECT_ROOT / "config" / "config.yaml"
    mcp_config_path: Path = PROJECT_ROOT / "config" / "mcp_servers.yaml"
    integrations_config_path: Path = PROJECT_ROOT / "config" / "integrations.yaml"
    workspace_dir: Path = PROJECT_ROOT / "workspace"
    frontend_dist: Path = PROJECT_ROOT / "frontend" / "dist"

    # LLM override (otherwise config.yaml llm.active_provider)
    llm_provider: str | None = None

    # Databases
    db_uri: str | None = None
    vector_db_uri: str | None = None
    # Connection pools (core/db.py). Three pools talk to Postgres: the chat store, LangGraph's memory
    # (checkpointer + long-term store share one) and the vector store. Each holds at most DB_POOL_SIZE
    # connections and keeps DB_POOL_MIN open while idle; extra idle ones close after DB_POOL_MAX_IDLE_SECONDS.
    # Small by default for Neon's free plan and 512 MB: 3 × 4 = 12 connections at most.
    db_pool_size: int = 4
    db_pool_min: int = 1
    db_pool_max_idle_seconds: float = 300.0

    # Files that must outlive a restart (spreadsheet copies the agent calculates with), see
    # services/file_storage.py. "local" = workspace/ on this machine; "supabase" = a Supabase Storage
    # bucket, for hosts whose disk is wiped on every deploy or restart (Render's free plan).
    file_storage: str = "local"
    supabase_url: str = ""                   # https://<project>.supabase.co
    supabase_service_key: str = ""           # the secret key (sb_secret_…), server-side only
    supabase_bucket: str = "uploads"         # a private bucket

    # Outbound requests to addresses people type in (remote MCP servers, webhooks), see core/net_guard.py.
    # Unset: private and internal addresses are refused in production and allowed in development.
    outbound_allow_private: bool | None = None
    outbound_allow_hosts: str = ""           # comma-separated host names allowed anyway (an internal MCP server)

    # HTTP
    allowed_origins: str = (
        "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173"
    )
    api_keys: str = ""  # comma separated; empty disables auth
    rate_limit_per_minute: int = 30
    max_upload_mb: int = 25
    max_message_chars: int = 16000
    serve_frontend: bool = True

    # Accounts (api/auth.py). Unset = on in production, off in development (one local user, as before).
    auth_enabled: bool | None = None
    auth_signup_open: bool = True            # anyone can create an account
    auth_require_email_verification: bool = True
    auth_session_days: int = 30              # a session ends after this many days without use
    auth_rate_limit_per_minute: int = 10     # sign-in, sign-up and reset attempts per IP
    public_url: str = ""                     # base URL in emailed links; empty: taken from the request
    contact_email: str = ""                  # shown on the Privacy, Terms and account-deletion pages
    # "Continue with Google" (services/google_auth.py): a Google Cloud OAuth client of type Web application, with
    # <site>/api/auth/google/callback as an authorised redirect URI. Off while either is empty.
    google_client_id: str = ""
    google_client_secret: str = ""
    # Email for verification and password-reset links. Without SMTP_HOST they're written to the log (development).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True
    email_from: str = ""
    email_from_name: str = ""                # sender name shown in inboxes; empty: APP_NAME
    # Brevo's HTTP API (port 443), for hosts that block SMTP ports, like Render's free tier. Takes
    # priority over SMTP when set. EMAIL_FROM must be a sender verified in Brevo (a single address is enough).
    brevo_api_key: str = ""

    # Model fallback (components/resilient_llm.py). Providers tried, in order, after the chosen model
    # fails or is rate limited, e.g. "groq,gemini". Empty: no fallback, the chosen model only.
    llm_fallback: str = ""
    # Shared daily budget of model calls per provider for the server's own keys ("provider=calls",
    # comma separated; 0 or missing = no budget). Matches the providers' free tiers so a provider is
    # skipped before it starts answering 429. Users' own keys never count against it.
    llm_daily_limits: str = "openrouter=1000,groq=1000,gemini=200"
    # streaming: hand over from a provider that shows the user nothing (answer text or a tool call) this long
    llm_first_token_timeout_seconds: float = 15.0
    # Hold model text for answer checks. Defaults on in production, off in development.
    hold_answer_drafts: bool | None = None
    llm_fallback_rounds: int = 2                    # passes over the chain, with backoff, before "busy"

    # Users' own API keys (services/user_keys.py), encrypted at rest with this secret. Any long random
    # string. Unset: generated into workspace/ in development; in production the feature is off.
    user_keys_secret: str = ""
    # Rotating it: put the old value here (comma-separated if several), set USER_KEYS_SECRET to the new one,
    # run scripts/rotate_keys.py (or let keys re-encrypt as they're used), then remove the old value.
    user_keys_secret_previous: str = ""

    # Per-user limits (services/quotas.py), only while accounts are on. 0 = no limit.
    # Days are UTC. The admin and API-key callers are exempt unless QUOTA_EXEMPT_ADMIN=false.
    quota_messages_per_day: int = 100
    quota_tokens_per_day: int = 300_000
    quota_upload_mb_per_day: int = 100
    quota_max_documents: int = 100
    quota_storage_mb: int = 500
    quota_exempt_admin: bool = True

    # Features
    enable_mcp: bool = True
    # Adding local (stdio) MCP servers from the Connections panel runs a command on this machine.
    # Unset = allowed in development, refused in production.
    allow_ui_stdio: bool | None = None

    # Logging
    log_level: str = "INFO"
    log_format: str = ""  # "json" | "text"; default depends on environment
    log_file: str = ""

    # Tracing (core/tracing.py): one LangSmith trace per chat turn, with every node, model call, retrieval and
    # tool inside it. Our own switch, not LANGSMITH_TRACING: that one would also trace evals, scripts and
    # health checks once .env is loaded into the environment.
    tracing: str = "off"                     # off | langsmith
    langsmith_api_key: str = ""
    langsmith_project: str = "reittia"
    langsmith_endpoint: str = ""             # empty: US; https://eu.api.smith.langchain.com for the EU region
    trace_sample_rate: float = 1.0           # share of turns traced, 0–1 (the free plan has 5,000 traces a month)
    trace_hide_content: bool = False         # true: keep timings, tokens and models, drop all text

    @field_validator("db_uri", "vector_db_uri", "llm_provider", "allow_ui_stdio", "auth_enabled",
                     "outbound_allow_private", mode="before")
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def accounts_enabled(self) -> bool:
        return self.auth_enabled if self.auth_enabled is not None else self.is_production

    @property
    def ui_stdio_allowed(self) -> bool:
        return self.allow_ui_stdio if self.allow_ui_stdio is not None else not self.is_production

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}

    @property
    def effective_vector_db_uri(self) -> str | None:
        return self.vector_db_uri or self.db_uri

    @property
    def uploads_dir(self) -> Path:
        return self.workspace_dir / "uploads"


# Settings and config.yaml are cached until reset_caches() (a config reload, or a test changing env).
# The cache is keyed by a generation number that every reset bumps. A plain lru_cache had a race: a
# background thread that started reading the settings just before a reset would store its stale copy
# right after the reset, and every later caller got the old values (seen in tests as LLM_PROVIDER
# "changing back"; in production it could undo a .env reload). A stale result now lands under the
# old generation's key, where nobody looks.
_generation = 0


@lru_cache(maxsize=4)
def _settings_for(generation: int) -> Settings:
    return Settings()


@lru_cache(maxsize=4)
def _config_for(generation: int) -> dict[str, Any]:
    path = _settings_for(generation).config_path
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return expand_env(raw)


def get_settings() -> Settings:
    return _settings_for(_generation)


def get_app_config() -> dict[str, Any]:
    """Load ``config/config.yaml`` with environment expansion."""
    return _config_for(_generation)


def _bump() -> None:
    global _generation
    _generation += 1
    _settings_for.cache_clear()
    _config_for.cache_clear()


# Callers (and tests) clear these the lru_cache way.
get_settings.cache_clear = _bump  # type: ignore[attr-defined]
get_app_config.cache_clear = _bump  # type: ignore[attr-defined]


def config_section(name: str) -> dict[str, Any]:
    return dict(get_app_config().get(name) or {})


def reset_caches() -> None:
    """After a config reload, or in tests after changing environment variables."""
    _bump()


def reload_if_changed(force: bool = False) -> bool:
    """Re-read ``.env`` and ``config.yaml`` if either was saved since the last check.

    Settings used to be read once at startup, so editing ``.env`` (for example
    switching ``LLM_PROVIDER``) did nothing until the server was restarted, and
    the UI kept reporting the old model as "not configured". This costs two
    ``stat`` calls, so it is cheap enough to call on every request.
    Returns True when the configuration was reloaded.
    """
    global _watch_state
    current = _fingerprint()
    if not force and current == _watch_state:
        return False
    with _watch_lock:
        if not force and current == _watch_state:
            return False
        load_env_file()
        reset_caches()
        _watch_state = current
    logger.info("Configuration reloaded from .env / config.yaml")
    return True


def pg_conninfo(uri: str) -> str:
    """psycopg wants a plain postgresql:// URI."""
    return re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql://", uri)


def sqlalchemy_uri(uri: str) -> str:
    """langchain-postgres (SQLAlchemy) needs the psycopg3 driver spelled out."""
    return re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg://", uri)
