"""
Background indexing jobs for uploads, so the browser can show progress.

``POST /api/documents`` indexes the files before it answers, so a large PDF on a
slow embedding model kept the request (and the spinner) open for minutes with
no sign of progress. ``POST /api/documents/jobs`` saves the files, answers at
once with one job per file, and indexes them here; the browser polls
``GET /api/documents/jobs`` and shows each file's stage and percentage.

Jobs run one at a time on the copy of the app that received the upload: the
embedding model handles one request at a time anyway, and on a small laptop
running two big files side by side only makes both slower.

Each job is also written to the store (``chatbot_jobs`` with Postgres): when it
starts, when its stage changes, at most every ``PERSIST_SECONDS`` while it
embeds, and when it ends. So a progress poll that lands on another copy of the
app still finds it, and a job whose server died stops looking "in progress":
once it hasn't moved for ``STALE_SECONDS`` it is reported as failed, with a
message to upload the file again. Finished jobs are forgotten after an hour.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from agentic_chatbot.core.tenancy import current_user_id, owner_filter
from agentic_chatbot.exception.exception import CustomException

logger = logging.getLogger(__name__)

KEEP_FINISHED_SECONDS = 3600
PERSIST_SECONDS = 2.0     # progress writes while embedding, at most this often
STALE_SECONDS = 600.0     # no progress for this long = the server that ran it is gone
QUEUED_STALE_SECONDS = 1800.0
TERMINAL = {"done", "error"}
RESTARTED = "The server restarted before this file was indexed. Upload it again."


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
    warning: str | None = None    # added, but the file looks like it carries injected instructions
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

    def record(self) -> dict[str, Any]:
        """Everything, owner included, for the store."""
        return asdict(self)

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> IngestJob:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


class IngestJobs:
    def __init__(self) -> None:
        self._jobs: dict[str, IngestJob] = {}
        self._tasks: set[asyncio.Task] = set()
        self._writes: set[asyncio.Task] = set()
        self._last_persist: dict[str, float] = {}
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
            self._last_persist.pop(job_id, None)
        self._spawn(self._prune_store(cutoff))

    # ── the store ─────────────────────────────────────────────────────────────
    @staticmethod
    async def _save(job: IngestJob) -> None:
        from agentic_chatbot.services.store import get_store

        try:
            await get_store().save_job(job.record())
        except Exception as exc:  # noqa: BLE001 - progress is a convenience; indexing goes on
            logger.warning("Couldn't record progress of %s: %s", job.name, exc)

    @staticmethod
    async def _prune_store(cutoff: float) -> None:
        from agentic_chatbot.services.store import get_store

        try:
            await get_store().delete_jobs_before(cutoff)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Couldn't prune old jobs: %s", exc)

    def _spawn(self, coro: Any) -> asyncio.Task | None:
        """Run a store write in the background (and keep a reference so it isn't garbage-collected)."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no event loop (a sync caller in a test): skip the write
            coro.close()
            return None
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)
        return task

    def _persist(self, job: IngestJob, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_persist.get(job.id, 0.0) < PERSIST_SECONDS:
            return
        self._last_persist[job.id] = now
        self._spawn(self._save(job))

    # ── jobs ──────────────────────────────────────────────────────────────────
    def failed(self, name: str, size_bytes: int, error: str, project_id: str | None = None) -> IngestJob:
        """A job that failed before indexing started (wrong type, too big), so every file gets a job back."""
        job = IngestJob(id=uuid.uuid4().hex[:12], name=name, size_bytes=size_bytes, project_id=project_id,
                        status="error", error=error)
        self._jobs[job.id] = job
        self._persist(job, force=True)
        return job

    def start(self, path: Path, name: str, size_bytes: int, project_id: str | None = None) -> IngestJob:
        """Queue ``path`` for indexing. The file is deleted when the job ends."""
        self._prune()
        job = IngestJob(id=uuid.uuid4().hex[:12], name=name, size_bytes=size_bytes, project_id=project_id)
        self._jobs[job.id] = job
        self._persist(job, force=True)
        task = asyncio.create_task(self._run(job, path))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def _visible(self, job: IngestJob | None) -> IngestJob | None:
        owner = owner_filter()
        return job if job and (owner is None or job.owner_id == owner) else None

    def get(self, job_id: str) -> IngestJob | None:
        """A job this copy of the app is running or ran (no store lookup)."""
        return self._visible(self._jobs.get(job_id))

    async def lookup(self, job_id: str) -> IngestJob | None:
        """A job from here or, failing that, from the store (another copy of the app, or before a restart)."""
        local = self.get(job_id)
        if local is not None:
            return local
        from agentic_chatbot.services.store import get_store

        try:
            data = await get_store().get_job(job_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Couldn't look up job %s: %s", job_id, exc)
            return None
        if not data:
            return None
        job = self._visible(IngestJob.from_record(data))
        if job and job.status not in TERMINAL:
            # A queued job doesn't move while it waits its turn, so it gets longer before it counts as lost.
            limit = QUEUED_STALE_SECONDS if job.status == "queued" else STALE_SECONDS
            if time.time() - job.updated_at > limit:
                job.status, job.error = "error", RESTARTED
        return job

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
            changed = stage != job.status
            job.status, job.done, job.total, job.updated_at = stage, done, total or job.total, time.time()
            self._persist(job, force=changed)

        try:
            async with self._gate():
                job.status, job.updated_at = "parsing", time.time()
                self._persist(job, force=True)
                record = await get_knowledge_base().ingest_file(path, job.name, job.size_bytes,
                                                                project_id=job.project_id, progress=progress)
                job.document = await get_store().get_document(record["id"])
                job.warning = record.get("safety_warning")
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
            # The final state is written last (after any progress write still in flight, which
            # could otherwise land later and turn "done" back into "embedding"). It runs as its own
            # tracked task, shielded, so stopping the server can't cut it off: shutdown() waits for it.
            pending = [t for t in self._writes if not t.done()]
            final = self._spawn(self._save_after(pending, job))
            if final is not None:
                await asyncio.shield(final)

    async def _save_after(self, pending: list[asyncio.Task], job: IngestJob) -> None:
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await self._save(job)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        while self._writes:  # a final write can start another (prune), so drain until empty
            await asyncio.gather(*list(self._writes), return_exceptions=True)
        self._lock = None


_jobs = IngestJobs()


def get_ingest_jobs() -> IngestJobs:
    return _jobs


def reset_ingest_jobs() -> None:
    global _jobs
    _jobs = IngestJobs()
