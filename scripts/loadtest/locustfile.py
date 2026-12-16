"""
Load test for a live Reittiä (the Render deploy), with Locust.

Run all stages (5, 10 and 20 users) with ``scripts/loadtest/run_stages.py``, or one by hand:

    pip install -r requirements-load.txt
    $env:REITTIA_EMAIL = "loadtest@example.com"; $env:REITTIA_PASSWORD = "..."
    locust -f scripts/loadtest/locustfile.py --host https://reittia.onrender.com --headless -u 5 -r 5 --run-time 3m

What a simulated user does: every 45-75 s one chat turn, picked 6:3:1 between a general question, a question
about the uploaded document and a web search question (``live_session.QUESTIONS``), streamed to the end.

Besides Locust's own rows (``POST chat:<kind>``, timed to the response headers), each turn adds:

* ``TTFT <kind>``: time to the first answer token, the number users feel;
* ``FULL <kind>``: time to the end of the answer;
* ``FALLBACK <provider>``: answered by a fallback provider (response time 0, count only);
* ``ROUTE <kind>-><route>``: where the router sent it, to spot wrong routes under load;
* ``LIMIT <reason>``: refused with 429 (per-user rate limit or daily quota).

All users share one sign-in made in ``test_start`` (signing in 20 times would hit the 10 per minute login
limit). The server limits 30 requests a minute per signed-in user, so the pacing keeps 20 users near 20 a
minute. Everything runs in a throwaway "Load test …" project that is deleted at the end. Run Locust as a
single process (no ``--processes`` / workers): the shared sign-in lives in this process.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # scripts/, for live_session

from live_session import (  # noqa: E402
    QUESTIONS,
    Credentials,
    create_project,
    delete_project,
    read_turn,
    sign_in,
    upload_sample,
)
from locust import HttpUser, between, events, task  # noqa: E402

logger = logging.getLogger("loadtest")

SHARED: dict[str, Any] = {"headers": {}, "cookies": {}, "project_id": None, "client": None}


@events.test_start.add_listener
def _set_up(environment: Any, **_: Any) -> None:
    import httpx

    creds = Credentials.from_env(ask=False)
    if not creds.present:
        logger.error("Set REITTIA_EMAIL and REITTIA_PASSWORD (a test account) or REITTIA_API_KEY.")
        environment.runner.quit()
        return
    client = httpx.Client(base_url=environment.host.rstrip("/"), headers=creds.headers(), timeout=180)
    client.get("/health")  # wake a sleeping free service before the clock matters
    sign_in(client, creds)
    project_id = create_project(client, f"Load test {time.strftime('%Y-%m-%d %H:%M')}")
    upload_sample(client, project_id)
    SHARED.update(headers=creds.headers(), cookies=dict(client.cookies), project_id=project_id, client=client)
    logger.info("Signed in as %s; project %s ready with the sample document.", creds.describe(), project_id)


@events.test_stop.add_listener
def _tear_down(**_: Any) -> None:
    client, project_id = SHARED.get("client"), SHARED.get("project_id")
    if client is not None and project_id:
        try:
            delete_project(client, project_id)
        finally:
            client.close()
            SHARED.update(client=None, project_id=None)


class ChatUser(HttpUser):
    wait_time = between(45, 75)

    def on_start(self) -> None:
        self.client.headers.update(SHARED["headers"])
        self.client.cookies.update(SHARED["cookies"])

    def _record(self, request_type: str, name: str, seconds: float = 0.0, error: str | None = None) -> None:
        self.environment.events.request.fire(
            request_type=request_type, name=name, response_time=seconds * 1000, response_length=0,
            exception=RuntimeError(error) if error else None, context={})

    def _turn(self, kind: str) -> None:
        started = time.perf_counter()
        body = {"message": QUESTIONS[kind], "project_id": SHARED["project_id"]}
        with self.client.post("/api/chat/stream", json=body, stream=True, catch_response=True,
                              name=f"chat:{kind}") as res:
            if res.status_code == 429:
                reason = "quota" if "limit resets" in (res.text or "") else "rate"
                res.failure(f"429 {reason}, Retry-After {res.headers.get('Retry-After')}")
                self._record("LIMIT", reason)
                return
            if res.status_code != 200:
                res.failure(f"HTTP {res.status_code}: {(res.text or '')[:120]}")
                return
            turn = read_turn(res.iter_lines(), started)
            if turn.error:
                res.failure(turn.error)
            else:
                res.success()
        if turn.error:
            self._record("FULL", kind, turn.total_s or 0.0, turn.error)
            return
        self._record("TTFT", kind, turn.ttft_s or 0.0)
        self._record("FULL", kind, turn.total_s or 0.0)
        self._record("ROUTE", f"{kind}->{turn.route}")
        if turn.fallback_from:
            self._record("FALLBACK", turn.served_provider or "?")

    @task(6)
    def chat(self) -> None:
        self._turn("chat")

    @task(3)
    def documents(self) -> None:
        self._turn("rag")

    @task(1)
    def web_search(self) -> None:
        self._turn("agent")
