"""
Background indexing jobs for uploads, so the browser can show progress.

``POST /api/documents`` indexes the files before it answers, so a large PDF on a
slow embedding model kept the request (and the spinner) open for minutes with
no sign of progress. ``POST /api/documents/jobs`` saves the files, answers at
once with one job per file, and indexes them here; the browser polls
``GET /api/documents/jobs`` and shows each file's stage and percentage.

Jobs run one at a time: the embedding model handles one request at a time
anyway, and on a small laptop running two big files side by side only makes
both slower. Jobs live in memory and are forgotten an hour after they finish;
a restart loses running jobs (the browser then reports that the server
restarted).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agentic_chatbot.core.tenancy import current_user_id, owner_filter
from agentic_chatbot.exception.exception import CustomException

logger = logging.getLogger(__name__)

KEEP_FINISHED_SECONDS = 3600
TERMINAL = {"done", "error"}


@dataclass
class IngestJob:
    id: str
    name: str
    size_bytes: int
    project_id: str | None = None
    status: str = "queued"        # queued | parsing | embedding | saving | done | error
    done: int = 0                 # passages embedded so far
    total: int = 0                # passages in the file (known once it's parsed)
    error: str | None = None
    document: dict[str, Any] | None = None
    owner_id: str = field(default_factory=current_user_id)  # only its owner can see the job
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    @property
    def percent(self) -> int:
        if self.status == "done":
            return 100
        if self.status in {"embedding", "saving"} and self.total:
            # Parsing counts as the first 5 %, saving as the last 2 %.
            return min(98, 5 + round(93 * self.done / self.total))
        return 0 if self.status == "queued" else 2

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("owner_id", None)
        data["percent"] = self.percent
        return data


class IngestJobs:
    def __init__(self) -> None:
        self._jobs: dict[str, IngestJob] = {}
        self._tasks: set[asyncio.Task] = set()
        self._lock: asyncio.Lock | None = None

    def _gate(self) -> asyncio.Lock:
        # Created lazily so it belongs to the running event loop (tests start a new loop per app).
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _prune(self) -> None:
        cutoff = time.time() - KEEP_FINISHED_SECONDS
        for job_id in [j.id for j in self._jobs.values() if j.status in TERMINAL and j.updated_at < cutoff]:
            self._jobs.pop(job_id, None)

    def failed(self, name: str, size_bytes: int, error: str, project_id: str | None = None) -> IngestJob:
        """A job that failed before indexing started (wrong type, too big), so every file gets a job back."""
        job = IngestJob(id=uuid.uuid4().hex[:12], name=name, size_bytes=size_bytes, project_id=project_id,
                        status="error", error=error)
        self._jobs[job.id] = job
        return job

    def start(self, path: Path, name: str, size_bytes: int, project_id: str | None = None) -> IngestJob:
        """Queue ``path`` for indexing. The file is deleted when the job ends."""
        self._prune()
        job = IngestJob(id=uuid.uuid4().hex[:12], name=name, size_bytes=size_bytes, project_id=project_id)
        self._jobs[job.id] = job
        task = asyncio.create_task(self._run(job, path))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def get(self, job_id: str) -> IngestJob | None:
        job = self._jobs.get(job_id)
        owner = owner_filter()
        return job if job and (owner is None or job.owner_id == owner) else None

    async def wait(self, job_id: str, timeout: float = 30.0) -> IngestJob | None:
        """Wait for a job to finish (tests and scripts)."""
        deadline = time.monotonic() + timeout
        while (job := self._jobs.get(job_id)) and job.status not in TERMINAL and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return self._jobs.get(job_id)

    async def _run(self, job: IngestJob, path: Path) -> None:
        from agentic_chatbot.services.knowledge_base import get_knowledge_base
        from agentic_chatbot.services.store import get_store

        def progress(stage: str, done: int, total: int) -> None:
            job.status, job.done, job.total, job.updated_at = stage, done, total or job.total, time.time()

        try:
            async with self._gate():
                job.status, job.updated_at = "parsing", time.time()
                record = await get_knowledge_base().ingest_file(path, job.name, job.size_bytes,
                                                                project_id=job.project_id, progress=progress)
                job.document = await get_store().get_document(record["id"])
                job.done = job.total = record["chunks"]
                job.status = "done"
        except CustomException as exc:
            logger.warning("Ingest failed for %s: %s", job.name, exc)
            job.status, job.error = "error", exc.public_message
        except asyncio.CancelledError:
            job.status, job.error = "error", "The server stopped before this file was indexed."
            raise
        except Exception:
            logger.exception("Unexpected ingest failure for %s", job.name)
            job.status, job.error = "error", f"Couldn't index {job.name}."
        finally:
            job.updated_at = time.time()
            path.unlink(missing_ok=True)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._lock = None


_jobs = IngestJobs()


def get_ingest_jobs() -> IngestJobs:
    return _jobs


def reset_ingest_jobs() -> None:
    global _jobs
    _jobs = IngestJobs()
