"""
HTTP client for a running Reittiä server, used by the eval runner.

The eval talks to the real server over its API (the same one the web UI
uses), so it measures what users get: the real router, retrieval, model and
prompts. It works with ``httpx.Client`` and with FastAPI's ``TestClient``
(the tests use the latter).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx


class ServerError(RuntimeError):
    pass


class EvalClient:
    """``on_wait`` is told when the server's rate limit makes the client wait (RATE_LIMIT_PER_MINUTE;
    set it to 0 in .env while evaluating to skip the waits)."""

    def __init__(self, http: Any, on_wait: Any = None, max_wait: float = 120.0):
        self.http = http
        self.on_wait = on_wait
        self.max_wait = max_wait

    def _send(self, method: str, url: str, **kwargs: Any) -> Any:
        """One request, waiting and trying again when the server says 429 (rate limited)."""
        for _ in range(10):
            res = self.http.request(method, url, **kwargs)
            if res.status_code != 429:
                return res
            wait = min(self.max_wait, float(res.headers.get("retry-after") or 5))
            if self.on_wait:
                self.on_wait(wait)
            time.sleep(wait)
        return res

    @classmethod
    def connect(cls, base_url: str, api_key: str | None = None, timeout: float = 600.0) -> EvalClient:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        return cls(httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout))

    def _json(self, res: Any) -> Any:
        if res.status_code >= 400:
            try:
                message = res.json().get("error", {}).get("message") or res.text
            except Exception:  # noqa: BLE001
                message = res.text
            raise ServerError(f"{res.request.method} {res.request.url.path} → {res.status_code}: {message}")
        return None if res.status_code == 204 else res.json()

    # ── server and library ────────────────────────────────────────────────────
    def meta(self) -> dict[str, Any]:
        return self._json(self._send("GET", "/api/meta"))

    def project(self, name: str, fresh: bool = False) -> str:
        """The id of the project called ``name``, created if needed (``fresh`` deletes it first)."""
        for p in self._json(self._send("GET", "/api/projects")):
            if p["name"] == name:
                if not fresh:
                    return p["id"]
                self.delete_project(p["id"])
        return self._json(self._send("POST", "/api/projects", json={
            "name": name, "instructions": "Created by the eval harness (evals/run_eval.py). Safe to delete."}))["id"]

    def delete_project(self, project_id: str) -> None:
        self._json(self._send("DELETE", f"/api/projects/{project_id}", params={"confirm": "true"}))

    def documents(self, project_id: str) -> list[dict[str, Any]]:
        return self._json(self._send("GET", "/api/documents", params={"project": project_id}))

    def upload(self, path: Path, project_id: str) -> dict[str, Any]:
        with open(path, "rb") as fh:
            res = self._json(self._send("POST", "/api/documents", data={"project_id": project_id},
                                       files=[("files", (path.name, fh.read()))]))
        result = res["results"][0]
        if result["status"] != "ok":
            raise ServerError(f"Couldn't index {path.name}: {result.get('error')}")
        return result["document"]

    # ── retrieval ─────────────────────────────────────────────────────────────
    def search(self, query: str, history: list[str], project_id: str, *, rewrite: bool | None,
               rerank: bool | None, k: int | None) -> dict[str, Any]:
        body = {"query": query, "history": [{"role": "user", "content": h} for h in history],
                "project_id": project_id, "rewrite": rewrite, "rerank": rerank, "k": k}
        return self._json(self._send("POST", "/api/documents/search", json=body))

    def passage(self, doc_id: str, chunk: int) -> dict[str, Any] | None:
        res = self._send("GET", f"/api/documents/{doc_id}/passages/{chunk}")
        return None if res.status_code == 404 else self._json(res)

    # ── chat ──────────────────────────────────────────────────────────────────
    def chat(self, message: str, conversation_id: str | None = None, project_id: str | None = None,
             mode: str | None = None) -> dict[str, Any]:
        """Send one message and collect the streamed answer: route, final text, sources, metadata, timing.

        ``mode="deep_research"`` asks for a Deep research report, as the composer's toggle does.
        """
        body = {"message": message, "conversation_id": conversation_id, "project_id": project_id,
                **({"mode": mode} if mode else {})}
        out: dict[str, Any] = {"route": None, "answer": "", "sources": [], "conversation_id": conversation_id,
                               "metadata": {}, "error": None}
        started = time.perf_counter()
        for _ in range(10):
            with self.http.stream("POST", "/api/chat/stream", json=body) as res:
                if res.status_code == 429:
                    res.read()
                    wait = min(self.max_wait, float(res.headers.get("retry-after") or 5))
                    if self.on_wait:
                        self.on_wait(wait)
                    time.sleep(wait)
                    started = time.perf_counter()
                    continue
                self._read_stream(res, out, started)
                break
        out["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
        return out

    def _read_stream(self, res: Any, out: dict[str, Any], started: float) -> None:
        def handle(event: dict[str, Any]) -> None:
            """Also note when the user saw things: the passages found, the first word, the last word."""
            now = round((time.perf_counter() - started) * 1000)
            if event.get("type") == "token" and event.get("text"):
                out.setdefault("first_token_ms", now)
                out["last_token_ms"] = now
            elif event.get("type") == "sources":
                out.setdefault("sources_ms", now)
            self._apply(event, out)

        if res.status_code >= 400:
            res.read()
            self._json(res)
        buffer: list[str] = []
        for line in res.iter_lines():
            if line.startswith("data:"):
                buffer.append(line[5:].lstrip())
                continue
            if line.strip() or not buffer:
                continue
            event, buffer = json.loads("\n".join(buffer)), []
            handle(event)
        if buffer:
            handle(json.loads("\n".join(buffer)))

    @staticmethod
    def _apply(event: dict[str, Any], out: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "meta":
            out["conversation_id"] = event.get("conversation_id")
        elif kind == "route":
            out["route"] = event.get("route")
        elif kind == "sources":
            out["sources"] = event.get("items") or []
        elif kind == "done":
            message = event.get("message") or {}
            out["answer"] = message.get("content") or ""
            meta = message.get("metadata") or {}
            out["metadata"] = meta
            out["route"] = meta.get("route") or out["route"]
            out["sources"] = meta.get("sources") or out["sources"]
        elif kind == "error":
            out["error"] = event.get("message")

    def delete_conversation(self, conversation_id: str) -> None:
        self._send("DELETE", f"/api/conversations/{conversation_id}")
