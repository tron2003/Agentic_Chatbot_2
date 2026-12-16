"""
Check that every model the deploy is set to use still answers. Run daily by .github/workflows/models.yml.

Free models get retired without notice (on 11 Dec OpenRouter's ``openai/gpt-oss-20b:free`` and Gemini's
``gemini-2.5-flash-lite`` started answering 404, and the router quietly fell back to keyword matching for every
message). This makes the same calls the app makes, so a retired model fails a workflow instead of a user's chat:

* for each provider in ``LLM_PROVIDER`` and ``LLM_FALLBACK``, the main model gets a plain call;
* the router model gets the structured call the router node makes (``with_structured_output(Router)``),
  which also catches a model that still answers but can no longer return the routing JSON.

Settings come from ``render.yaml`` (what Render runs) on top of the environment; ``--source env`` checks the
environment (``.env``) as it is instead. Keys come from the environment: ``OPENROUTER_API_KEY``, ``GROQ_API_KEY``,
``GEMINI_API_KEY`` (GitHub secrets in the workflow).

Results: OK; WARN for temporary trouble (rate limit, timeout, 5xx) after one retry, and for a provider whose key
isn't set; FAIL for a missing model (404), a rejected key, or a router model that can't do structured output.
On a FAIL it lists models that could replace it (free, tool-capable ones for OpenRouter). Exit code 1 on any FAIL.

    python scripts/check_models.py
    python scripts/check_models.py --source env --json workspace/models.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAIL_KINDS = {"missing_model", "auth", "bad_request"}
PROMPT = "Reply with the single word: ok"
ROUTER_PROMPT = "Route this message for a chatbot: 'What is the difference between a list and a tuple in Python?'"


@dataclass
class Check:
    provider: str
    role: str
    model: str
    status: str = "OK"          # OK, WARN, FAIL
    detail: str = ""
    seconds: float | None = None
    suggestions: list[str] = field(default_factory=list)


def render_env(path: Path = ROOT / "render.yaml") -> dict[str, str]:
    """Plain ``value`` envVars of the web service (secrets marked ``sync: false`` have none)."""
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: dict[str, str] = {}
    for service in data.get("services") or []:
        for var in service.get("envVars") or []:
            if "key" in var and "value" in var:
                out[str(var["key"])] = str(var["value"])
    return out


def _call(provider: str, model: str, role: str) -> None:
    from agentic_chatbot.components.llm_loader import build_llm

    llm = build_llm(provider, model, role, retries=0)  # type: ignore[arg-type]
    if role == "router":
        from agentic_chatbot.entity.router import Router

        decision = llm.with_structured_output(Router).invoke(ROUTER_PROMPT)
        if not isinstance(decision, Router):
            raise ValueError(f"structured output came back as {type(decision).__name__}, not a routing decision")
    else:
        reply = llm.invoke(PROMPT)
        if not str(getattr(reply, "content", "") or "").strip():
            raise ValueError("empty answer")


def check_one(provider: str, model: str, role: str, retry_wait: float = 20.0) -> Check:
    from agentic_chatbot.components.llm_loader import KEY_ENV, LLMConfigError
    from agentic_chatbot.components.resilient_llm import classify

    result = Check(provider, role, model)
    for attempt in (1, 2):
        started = time.perf_counter()
        try:
            _call(provider, model, role)
            result.status, result.detail = "OK", ""
            result.seconds = round(time.perf_counter() - started, 2)
            return result
        except LLMConfigError as exc:
            missing_key = provider in KEY_ENV and not os.getenv(KEY_ENV[provider])
            result.status = "WARN" if missing_key else "FAIL"
            result.detail = f"{KEY_ENV[provider]} not set, not checked" if missing_key else exc.public_message
            return result
        except Exception as exc:  # noqa: BLE001 - every failure is reported, none should stop the others
            kind, _ = classify(exc)
            if isinstance(exc, ValueError):
                kind = "bad_request"
            result.detail = f"{kind}: {str(exc)[:240]}"
            result.status = "FAIL" if kind in FAIL_KINDS else "WARN"
            if result.status == "FAIL" or attempt == 2:
                return result
            time.sleep(retry_wait)
    return result


# ── replacements ─────────────────────────────────────────────────────────────

def suggestions(provider: str, limit: int = 6) -> list[str]:
    """Models the provider lists now; best effort, empty on any error."""
    import httpx

    try:
        if provider == "openrouter":
            data = httpx.get("https://openrouter.ai/api/v1/models", timeout=30).json().get("data") or []
            free = [m for m in data if str(m.get("id", "")).endswith(":free")
                    and "tools" in (m.get("supported_parameters") or [])]
            free.sort(key=lambda m: -(m.get("context_length") or 0))
            return [m["id"] for m in free[:limit]]
        if provider == "groq" and os.getenv("GROQ_API_KEY"):
            res = httpx.get("https://api.groq.com/openai/v1/models", timeout=30,
                            headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"})
            ids = sorted(m["id"] for m in res.json().get("data") or [] if m.get("active", True))
            return [i for i in ids if "whisper" not in i and "guard" not in i][:limit]
        if provider == "gemini" and os.getenv("GEMINI_API_KEY"):
            res = httpx.get("https://generativelanguage.googleapis.com/v1beta/models", timeout=30,
                            params={"key": os.environ["GEMINI_API_KEY"], "pageSize": 200})
            names = [m["name"].removeprefix("models/") for m in res.json().get("models") or []
                     if "generateContent" in (m.get("supportedGenerationMethods") or [])]
            return sorted((n for n in names if "flash" in n), reverse=True)[:limit]
    except Exception:  # noqa: BLE001
        return []
    return []


# ── run ──────────────────────────────────────────────────────────────────────

def plan() -> list[tuple[str, str, str]]:
    """(provider, role, model) for the configured chain, both roles."""
    from agentic_chatbot.components.llm_loader import default_model, fallback_providers
    from agentic_chatbot.core.settings import config_section

    cfg = config_section("llm")
    primary = (os.getenv("LLM_PROVIDER") or cfg.get("active_provider") or "").strip().lower()
    router_primary = (os.getenv("ROUTER_PROVIDER") or cfg.get("router_provider") or primary).strip().lower()
    out: list[tuple[str, str, str]] = []
    for role, first in (("main", primary), ("router", router_primary)):
        for provider in [first, *fallback_providers(first)]:
            model = default_model(provider, role) or default_model(provider, "main")  # type: ignore[arg-type]
            if provider and provider != "demo" and (provider, role, model) not in out:
                out.append((provider, role, model))
    return out


def markdown(checks: list[Check], source: str, icons: bool = True) -> str:
    """``icons``: emoji for GitHub's summary; plain words for a console (Windows' can't print emoji)."""
    icon = {"OK": "✅", "WARN": "⚠️", "FAIL": "❌"} if icons else {"OK": "OK", "WARN": "WARN", "FAIL": "FAIL"}
    lines = [f"### Model check ({source}, {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())})", "",
             "| | provider | role | model | time | detail |", "|---|---|---|---|---|---|"]
    for c in checks:
        secs = f"{c.seconds:.1f} s" if c.seconds is not None else ""
        detail = c.detail.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {icon[c.status]} | {c.provider} | {c.role} | `{c.model}` | {secs} | {detail} |")
    for c in checks:
        if c.suggestions:
            lines += ["", f"Replacements for {c.provider} {c.role} (`{c.model}`): "
                      + ", ".join(f"`{s}`" for s in c.suggestions)]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the configured models still answer.")
    parser.add_argument("--source", choices=["render", "env"], default="render",
                        help="render: render.yaml's values over the environment (default); env: the environment")
    parser.add_argument("--retry-wait", type=float, default=20.0)
    parser.add_argument("--json", help="also write the results to this file")
    args = parser.parse_args(argv)

    if args.source == "render":
        os.environ.update(render_env())
    sys.path.insert(0, str(ROOT / "src"))
    os.environ.setdefault("LOG_LEVEL", "WARNING")

    checks = [check_one(p, m, r, args.retry_wait) for p, r, m in plan()]
    for c in checks:
        if c.status == "FAIL" and not c.detail.startswith("auth"):
            c.suggestions = suggestions(c.provider)

    print(markdown(checks, args.source, icons=False))
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(markdown(checks, args.source))
    if args.json:
        Path(args.json).write_text(json.dumps([asdict(c) for c in checks], indent=2), encoding="utf-8")
    if checks and all(c.status == "WARN" and "not set" in c.detail for c in checks):
        print("No provider keys are set: nothing was really checked.", file=sys.stderr)
    return 1 if any(c.status == "FAIL" for c in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
