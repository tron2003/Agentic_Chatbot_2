"""
Talking to a live Reittiä (the Render deploy) from scripts: signing in, a throwaway project, reading a chat stream.

Shared by ``scripts/measure.py --url`` and the load test (``scripts/loadtest/``). Nothing here imports the app,
so a measurement isn't distorted by loading it.

Signing in, in this order:

* ``REITTIA_API_KEY`` (or ``--api-key``): only if ``API_KEYS`` is set on the server. It acts as the admin and
  skips the daily quotas, so prefer an account.
* ``REITTIA_EMAIL`` and ``REITTIA_PASSWORD``: a normal account, signed in like the web page does. A separate
  test account keeps your own history and quotas untouched. Without ``REITTIA_PASSWORD`` you're asked for it.

Each is taken from the environment, else from the project's ``.env`` (only these three names are read from it).

Everything a run creates goes into a project named "Measure …" or "Load test …", deleted at the end with its
chats, documents and vectors, so nothing is left in the account.
"""

from __future__ import annotations

import getpass
import json
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DOC = ROOT / "evals" / "datasets" / "sample" / "docs" / "kestrel-handbook.md"

EMAIL_ENV, PASSWORD_ENV, KEY_ENV = "REITTIA_EMAIL", "REITTIA_PASSWORD", "REITTIA_API_KEY"

# Questions for the three routes. The document one is answered by SAMPLE_DOC.
QUESTIONS = {
    "chat": "In one short paragraph, what is the difference between a list and a tuple in Python?",
    "rag": "According to the Kestrel handbook, what is the maximum message size?",
    "agent": "Look up today's top technology news headline and summarise it in two sentences.",
}


def _dotenv(path: Path = ROOT / ".env") -> dict[str, str]:
    """REITTIA_* values from .env, without loading the rest of it (the scripts never use the app's settings).
    Tolerates spaces around = and quotes, as python-dotenv does."""
    wanted = {EMAIL_ENV, PASSWORD_ENV, KEY_ENV}
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return out
    for line in lines:
        name, sep, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if sep and name in wanted:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            elif value.startswith("#"):  # NAME=  # a comment: no value
                value = ""
            elif " #" in value:
                value = value.split(" #", 1)[0].strip()
            out[name] = value
    return out


@dataclass
class Credentials:
    email: str = ""
    password: str = ""
    api_key: str = ""

    @classmethod
    def from_env(cls, api_key: str = "", ask: bool = True) -> Credentials:
        """From the environment first, else from the project's .env (only these three names are read from it)."""
        dotenv = _dotenv()
        get = lambda name: os.getenv(name) or dotenv.get(name, "")  # noqa: E731
        key = api_key or get(KEY_ENV)
        if key:
            return cls(api_key=key)
        email = get(EMAIL_ENV).strip()
        password = get(PASSWORD_ENV)
        if email and not password and ask:
            password = getpass.getpass(f"Password for {email}: ")
        return cls(email=email, password=password)

    @property
    def present(self) -> bool:
        return bool(self.api_key or (self.email and self.password))

    def headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    def describe(self) -> str:
        return "API key" if self.api_key else (f"account {self.email}" if self.email else "nobody (not signed in)")


def sign_in(client: Any, creds: Credentials) -> None:
    """Sign ``client`` in (an httpx.Client or a Locust HttpSession; both keep the session cookie)."""
    if creds.api_key or not creds.email:
        return
    res = client.post("/api/auth/login", json={"email": creds.email, "password": creds.password})
    if res.status_code != 200:
        raise RuntimeError(f"Sign-in as {creds.email} failed (HTTP {res.status_code}). "
                           f"Check {EMAIL_ENV} and {PASSWORD_ENV}, and that the account's email is confirmed.")


def create_project(client: Any, name: str) -> str:
    res = client.post("/api/projects", json={"name": name, "instructions": ""})
    if res.status_code not in (200, 201):
        raise RuntimeError(f"Couldn't create the project {name!r} (HTTP {res.status_code}): {res.text[:200]}")
    return res.json()["id"]


def upload_sample(client: Any, project_id: str) -> dict[str, Any]:
    """Upload SAMPLE_DOC into the project and wait for it to be indexed (the endpoint answers when done)."""
    with SAMPLE_DOC.open("rb") as fh:
        res = client.post("/api/documents", data={"project_id": project_id},
                          files=[("files", (SAMPLE_DOC.name, fh.read(), "text/markdown"))])
    if res.status_code != 200:
        raise RuntimeError(f"Upload failed (HTTP {res.status_code}): {res.text[:200]}")
    results = res.json().get("results") or []
    failed = [r for r in results if r.get("status") != "ok"]
    if failed:
        raise RuntimeError(f"Upload was refused: {failed[0].get('error') or failed[0]}")
    return results[0] if results else {}


def delete_project(client: Any, project_id: str) -> None:
    """Deletes the project with its chats, documents and vectors."""
    client.delete(f"/api/projects/{project_id}", params={"confirm": "true"})


@dataclass
class TurnResult:
    """One chat turn, read from the SSE stream of POST /api/chat/stream."""

    status: int = 200
    ttft_s: float | None = None       # first answer token
    total_s: float | None = None
    route: str | None = None
    model: str | None = None          # the chosen model
    served_model: str | None = None   # after a fallback (or a router): the one that answered
    served_provider: str | None = None
    fallback_from: list[str] = field(default_factory=list)
    fallback_why: list[str] = field(default_factory=list)   # "groq: rate_limit"
    input_tokens: int = 0             # as the providers reported them, for every model call of the turn
    cached_tokens: int = 0            # the part of input_tokens served from the provider's prompt cache
    error: str | None = None
    conversation_id: str | None = None

    @property
    def answered_by(self) -> str:
        if self.fallback_from:
            return f"{self.served_provider} (after {', '.join(self.fallback_why or self.fallback_from)})"
        return self.served_provider or "chosen model"


def read_turn(lines: Iterable[str | bytes], started: float, clock: Callable[[], float] = time.perf_counter) -> TurnResult:
    """Parse a chat stream as it arrives; times are measured from ``started``."""
    r = TurnResult()
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        if not line.startswith("data:"):
            continue
        try:
            ev = json.loads(line[5:].strip())
        except ValueError:
            continue
        kind = ev.get("type")
        if kind == "token" and r.ttft_s is None and ev.get("text"):
            r.ttft_s = clock() - started
        elif kind == "meta":
            r.conversation_id = ev.get("conversation_id")
        elif kind == "route":
            r.route = ev.get("route")
        elif kind == "error":
            r.error = ev.get("code") or ev.get("message") or "error"
        elif kind == "done":
            meta = (ev.get("message") or {}).get("metadata") or {}
            r.route = meta.get("route") or r.route
            r.model = meta.get("model")
            r.served_model = meta.get("served_model")
            r.served_provider = meta.get("served_provider")
            r.fallback_from = list(meta.get("fallback_from") or [])
            r.fallback_why = list(meta.get("fallback_why") or [])
            usage = meta.get("usage") or {}
            r.input_tokens = int(usage.get("input_tokens") or 0)
            r.cached_tokens = int(usage.get("cached_tokens") or 0)
    r.total_s = clock() - started
    if r.ttft_s is None and not r.error:
        r.ttft_s = r.total_s  # answered without streaming (identity questions): the whole answer came at once
    return r


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    k = max(0, min(len(values) - 1, round(q * (len(values) - 1))))
    return round(values[k], 3)
