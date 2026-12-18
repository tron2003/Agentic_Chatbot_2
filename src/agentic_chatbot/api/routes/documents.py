"""Knowledge base: upload, list, search and delete documents.

Two ways to upload:

* ``POST /api/documents`` indexes the files and answers when they're done
  (simple, for scripts and API clients).
* ``POST /api/documents/jobs`` answers at once with one job per file and
  indexes in the background; ``GET /api/documents/jobs?ids=…`` reports each
  file's stage and percentage. The web UI uses this, so a big file shows
  progress instead of a spinner.
"""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from agentic_chatbot.api.auth import authenticate
from agentic_chatbot.api.schemas import (
    DocumentOut,
    IngestJobOut,
    IngestJobsResponse,
    PassageOut,
    SearchRequest,
    SearchResponse,
    UploadResponse,
    UploadResult,
)
from agentic_chatbot.api.security import rate_limit
from agentic_chatbot.core.scope import build_scope, use_scope
from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.exception.exception import CustomException
from agentic_chatbot.services import quotas
from agentic_chatbot.services.ingest_jobs import get_ingest_jobs
from agentic_chatbot.services.knowledge_base import get_knowledge_base
from agentic_chatbot.services.retrieval import retrieve
from agentic_chatbot.services.store import NO_PROJECT, get_store
from agentic_chatbot.utils.document_loader import SUPPORTED_EXTENSIONS, safe_filename

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["documents"], dependencies=[Depends(authenticate)])

MAX_FILES_PER_UPLOAD = 50


async def _save_upload(upload: UploadFile, dest: Path, max_bytes: int) -> int:
    size = 0
    with open(dest, "wb") as fh:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > max_bytes:
                total = upload.size or size
                raise ValueError(
                    f"larger than {max_bytes // (1024 * 1024)} MB ({total / (1024 * 1024):.1f} MB). "
                    "Raise MAX_UPLOAD_MB in .env to allow bigger files"
                )
            fh.write(chunk)
    return size


async def _check_upload(files: list[UploadFile], project_id: str | None) -> quotas.UploadAllowance:
    """Refuse the whole request when it can't add anything; otherwise what the user may still add today."""
    if project_id and not await get_store().get_project(project_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    if not files:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No files were sent.")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Send at most {MAX_FILES_PER_UPLOAD} files at a time.")
    try:
        return await quotas.upload_allowance()
    except quotas.QuotaExceeded as exc:
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, exc.message, headers=headers) from None


@router.post("/documents", response_model=UploadResponse, dependencies=[Depends(rate_limit)])
async def upload_documents(files: list[UploadFile] = File(...),
                           project_id: str | None = Form(None, max_length=64)) -> UploadResponse:
    """Upload files (PDF, Office, OpenDocument, e-books, email, HTML, images, text, CSV, JSON, code) and
    index them for document Q&A. Images are read by Gemini first (services/image_reader.py).
    With ``project_id`` they belong to that project and only its chats can read them."""
    project_id = project_id or None
    allowance = await _check_upload(files, project_id)

    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = settings.max_upload_mb * 1024 * 1024
    kb = get_knowledge_base()
    results: list[UploadResult] = []
    chunks = 0

    for upload in files:
        name = safe_filename(upload.filename or "upload")
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            results.append(UploadResult(name=name, status="error", error=f"{ext or 'This file type'} isn't supported."))
            continue
        tmp = settings.uploads_dir / f"{uuid.uuid4().hex}{ext}"
        try:
            size = await _save_upload(upload, tmp, max_bytes)
            if refused := allowance.admit(name, size):
                results.append(UploadResult(name=name, status="error", error=refused))
                continue
            await quotas.record_upload(allowance.user_id, size)
            record = await kb.ingest_file(tmp, name, size, project_id=project_id)
            chunks += record["chunks"]
            doc = await get_store().get_document(record["id"])
            results.append(UploadResult(name=name, status="ok", document=doc, warning=record.get("safety_warning")))
        except ValueError as exc:
            results.append(UploadResult(name=name, status="error", error=f"{name} is {exc}."))
        except CustomException as exc:
            logger.warning("Ingest failed for %s: %s", name, exc)
            results.append(UploadResult(name=name, status="error", error=exc.public_message))
        except Exception:
            logger.exception("Unexpected ingest failure for %s", name)
            results.append(UploadResult(name=name, status="error", error=f"Couldn't index {name}."))
        finally:
            await upload.close()
            tmp.unlink(missing_ok=True)

    added = sum(1 for r in results if r.status == "ok")
    return UploadResponse(results=results, documents_added=added, chunks_added=chunks)


@router.post("/documents/jobs", response_model=IngestJobsResponse, dependencies=[Depends(rate_limit)])
async def start_upload_jobs(files: list[UploadFile] = File(...),
                            project_id: str | None = Form(None, max_length=64)) -> IngestJobsResponse:
    """Save the files and index them in the background, one job per file (poll ``GET /api/documents/jobs``)."""
    project_id = project_id or None
    allowance = await _check_upload(files, project_id)
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = settings.max_upload_mb * 1024 * 1024
    jobs = get_ingest_jobs()
    started = []
    for upload in files:
        name = safe_filename(upload.filename or "upload")
        ext = Path(name).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            started.append(jobs.failed(name, upload.size or 0, f"{ext or 'This file type'} isn't supported.", project_id))
            await upload.close()
            continue
        tmp = settings.uploads_dir / f"{uuid.uuid4().hex}{ext}"
        try:
            size = await _save_upload(upload, tmp, max_bytes)
        except ValueError as exc:
            tmp.unlink(missing_ok=True)
            started.append(jobs.failed(name, upload.size or 0, f"{name} is {exc}.", project_id))
            continue
        finally:
            await upload.close()
        if refused := allowance.admit(name, size):
            tmp.unlink(missing_ok=True)
            started.append(jobs.failed(name, size, refused, project_id))
            continue
        await quotas.record_upload(allowance.user_id, size)
        started.append(jobs.start(tmp, name, size, project_id))  # the job deletes the file when it ends
    return IngestJobsResponse(jobs=[IngestJobOut(**j.public()) for j in started])


@router.get("/documents/jobs", response_model=IngestJobsResponse)
async def upload_job_status(ids: str = Query(..., max_length=2000, description="Comma-separated job ids")):
    jobs = get_ingest_jobs()
    found, missing = [], []
    for job_id in [i.strip() for i in ids.split(",") if i.strip()][:MAX_FILES_PER_UPLOAD]:
        job = await jobs.lookup(job_id)  # here, or in the store (another copy of the app, or before a restart)
        if job:
            found.append(IngestJobOut(**job.public()))
        else:
            missing.append(job_id)
    return IngestJobsResponse(jobs=found, missing=missing)


@router.post("/documents/search", response_model=SearchResponse, dependencies=[Depends(rate_limit)])
async def search_documents(body: SearchRequest) -> SearchResponse:
    """Search the library the way document Q&A does (rewrite a follow-up, search, rerank) and return the
    passages, ranked. ``rewrite``/``rerank`` switch those steps on or off for this call (the eval harness
    compares them)."""
    if body.project_id and not await get_store().get_project(body.project_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found.")
    messages: list[BaseMessage] = [HumanMessage(t.content) if t.role == "user" else AIMessage(t.content)
                                   for t in body.history]
    messages.append(HumanMessage(body.query))
    scope = None if body.all_documents else await build_scope(body.project_id)
    started = time.perf_counter()
    with use_scope(scope):
        result = await retrieve(body.query, messages, rewrite=body.rewrite, rerank=body.rerank, k=body.k)
    passages = [
        PassageOut(
            doc_id=str(d.metadata.get("doc_id") or ""),
            chunk=int(d.metadata.get("chunk") or 0),
            source_name=str(d.metadata.get("source_name") or "document"),
            page=d.metadata.get("page"),
            text=d.page_content,
            rank=i,
            retrieval_rank=d.metadata.get("retrieval_rank"),
            rerank_score=d.metadata.get("rerank_score"),
        )
        for i, d in enumerate(result.docs, start=1)
    ]
    return SearchResponse(query=body.query, search_query=result.search_query, rewritten=result.rewritten,
                          rewrite_failed=result.rewrite_failed, reranked=result.reranked,
                          elapsed_ms=round((time.perf_counter() - started) * 1000), passages=passages)


@router.get("/documents/{doc_id}/passages/{chunk}", response_model=PassageOut)
async def get_passage(doc_id: str, chunk: int):
    """The full text of one passage (answers cite passages by document and position)."""
    doc = await get_knowledge_base().get_passage(doc_id, chunk)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Passage not found.")
    return PassageOut(doc_id=doc_id, chunk=chunk, source_name=str(doc.metadata.get("source_name") or "document"),
                      page=doc.metadata.get("page"), text=doc.page_content)


@router.get("/documents", response_model=list[DocumentOut])
async def list_documents(project: str | None = Query(None, max_length=64,
                                                     description="A project id, or 'none' for the general library")):
    docs = await get_store().list_documents()
    if project is None:
        return docs
    want = None if project == NO_PROJECT else project
    return [d for d in docs if (d.get("project_id") or None) == want]


@router.delete("/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(doc_id: str):
    if not await get_knowledge_base().delete_document(doc_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found.")


@router.delete("/documents")
async def clear_documents(confirm: bool = Query(False)):
    if not confirm:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Pass ?confirm=true to remove every document.")
    return {"deleted": await get_knowledge_base().clear()}
