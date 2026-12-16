"""render.yaml checks: the Blueprint is only read by Render, so a typo there would show up as a broken deploy.

These tests catch it on every push instead: every variable must be one the app actually reads, and the
free-plan decisions (one worker, no reranker, Gemini embeddings, Supabase files, no Render database) must hold.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from agentic_chatbot.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINT = ROOT / "render.yaml"

# Read with os.getenv / os.environ in Python files, or as ${VAR} in config/*.yaml.
_GETENV = re.compile(r"""os\.(?:getenv|environ\.get)\(\s*["']([A-Z][A-Z0-9_]*)["']|os\.environ\[\s*["']([A-Z][A-Z0-9_]*)["']\s*\]""")
_CONFIG_VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)")
_DOCKER_VAR = re.compile(r"^\s*(?:ARG|ENV)\s+([A-Z][A-Z0-9_]*)", re.MULTILINE)


def _known_variables() -> set[str]:
    known = {name.upper() for name in Settings.model_fields}
    for path in [*sorted((ROOT / "src").rglob("*.py")), ROOT / "run.py", ROOT / "backend_api.py"]:
        for a, b in _GETENV.findall(path.read_text(encoding="utf-8")):
            known.add(a or b)
    for path in sorted((ROOT / "config").glob("*.yaml")):
        known.update(_CONFIG_VAR.findall(path.read_text(encoding="utf-8")))
    known.update(_DOCKER_VAR.findall((ROOT / "Dockerfile").read_text(encoding="utf-8")))
    return known


@pytest.fixture(scope="module")
def service() -> dict:
    blueprint = yaml.safe_load(BLUEPRINT.read_text(encoding="utf-8"))
    services = blueprint["services"]
    assert len(services) == 1
    return services[0]


@pytest.fixture(scope="module")
def env(service: dict) -> dict[str, dict]:
    entries = service["envVars"]
    keys = [e["key"] for e in entries]
    assert len(keys) == len(set(keys)), "a variable is listed twice"
    return {e["key"]: e for e in entries}


def test_free_docker_web_service_with_no_render_database(service: dict):
    blueprint = yaml.safe_load(BLUEPRINT.read_text(encoding="utf-8"))
    assert "databases" not in blueprint  # Neon instead: Render's free Postgres expires after 30 days
    assert service["type"] == "web"
    assert service["runtime"] == "docker"
    assert service["plan"] == "free"
    assert service["healthCheckPath"] == "/health"
    assert service["autoDeployTrigger"] == "checksPass"  # CI must pass before a deploy
    assert (ROOT / service["dockerfilePath"]).is_file()
    # Render refuses the whole Blueprint on the free plan if these are set (seen on the first deploy, 11 Dec).
    for paid_only in ("maxShutdownDelaySeconds", "preDeployCommand", "numInstances", "scaling", "disk"):
        assert paid_only not in service, f"{paid_only} isn't supported on the free plan"


def test_every_variable_is_read_by_the_app(env: dict[str, dict]):
    unknown = sorted(set(env) - _known_variables())
    assert not unknown, f"render.yaml sets variables nothing reads (typo?): {unknown}"


def test_each_variable_has_a_value_or_is_asked_for(env: dict[str, dict]):
    for key, entry in env.items():
        has_value = "value" in entry and str(entry["value"]).strip() != ""
        assert has_value or entry.get("sync") is False, f"{key} has no value and isn't prompted for"


@pytest.mark.parametrize("secret", [
    "DB_URI", "OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "USER_KEYS_SECRET",
    "SUPABASE_SERVICE_KEY", "BREVO_API_KEY", "TAVILY_API_KEY", "LANGSMITH_API_KEY",
])
def test_secrets_are_never_in_the_file(env: dict[str, dict], secret: str):
    entry = env[secret]
    assert entry.get("sync") is False and "value" not in entry
    assert "generateValue" not in entry  # USER_KEYS_SECRET must be one you keep a copy of


def test_free_plan_settings(env: dict[str, dict]):
    value = {k: str(e.get("value", "")) for k, e in env.items()}
    assert value["ENVIRONMENT"] == "production"
    assert value["WEB_CONCURRENCY"] == "1"
    assert value["WITH_MCP"] == "0"          # the Node-free image CI builds and smoke-tests
    assert value["RAG_RERANK"] == "false"
    assert value["EMBEDDING_PROVIDER"] == "gemini"
    assert value["RAG_COLLECTION"].endswith(value["GEMINI_EMBED_DIMENSIONS"])  # one collection per model
    assert value["FILE_STORAGE"] == "supabase"
    assert value["LLM_PROVIDER"] == "groq"                  # fastest measured (16 Dec)
    assert value["LLM_FALLBACK"] == "openrouter,gemini"
    assert value["LLM_PROVIDER"] not in value["LLM_FALLBACK"].split(",")
    assert value["AUTH_ENABLED"] == "true"
    assert value["OUTBOUND_ALLOW_PRIVATE"] == "false"
    assert int(value["DB_POOL_SIZE"]) * 3 <= 15  # three pools; stay well under Neon's pooler limits


def test_values_are_valid_settings(env: dict[str, dict], monkeypatch: pytest.MonkeyPatch):
    """The fixed values parse as the app's settings (catches "yes" for a bool or "1k" for an int)."""
    fields = {name.upper() for name in Settings.model_fields}
    for key, entry in env.items():
        if "value" in entry and key in fields:
            monkeypatch.setenv(key, str(entry["value"]))
    settings = Settings()
    assert settings.is_production
    assert settings.auth_enabled is True
    assert settings.file_storage == "supabase"
