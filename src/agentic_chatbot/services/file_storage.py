"""
Where files that must outlive a restart are kept.

Most uploads are only needed while they're indexed (the text then lives in
pgvector), but spreadsheets are kept as files so the agent can calculate with
them (services/spreadsheets.py). On the laptop that's ``workspace/data``. On
Render's free plan the disk is wiped on every deploy and restart, so those
files go to a Supabase Storage bucket instead, and ``workspace/data`` becomes
a local cache that is filled again from the bucket when needed.

Two backends behind one small interface (put / get / delete / list), keyed by
paths like ``data/<doc_id>.xlsx``:

* ``LocalStorage``: files under a folder (``FILE_STORAGE=local``, the default).
* ``SupabaseStorage``: Supabase's Storage REST API over httpx, with the secret
  key (``FILE_STORAGE=supabase``). The bucket should be private: files are only
  ever read by the server.

Blocking (sync httpx): call from worker threads.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from agentic_chatbot.core.settings import get_settings
from agentic_chatbot.exception.exception import ConfigurationException

logger = logging.getLogger(__name__)

LIST_PAGE = 1000


class StorageError(RuntimeError):
    """A storage call failed; the message says what to check."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class FileStorage(Protocol):
    backend: str

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...
    def get(self, key: str) -> bytes | None: ...
    def delete(self, keys: list[str]) -> None: ...
    def list(self, prefix: str) -> list[str]: ...


def _clean(key: str) -> str:
    """A storage key: forward slashes, no leading slash, no '..' segments."""
    parts = [p for p in key.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(f"Bad storage key: {key!r}")
    return "/".join(parts)


class LocalStorage:
    """Files under one folder on this machine."""

    backend = "local"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path(self, key: str) -> Path:
        return self.root / _clean(key)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(target)  # readers never see half a file

    def get(self, key: str) -> bytes | None:
        target = self.path(key)
        return target.read_bytes() if target.is_file() else None

    def delete(self, keys: list[str]) -> None:
        for key in keys:
            self.path(key).unlink(missing_ok=True)

    def list(self, prefix: str) -> list[str]:
        folder = self.path(prefix)
        if not folder.is_dir():
            return []
        base = _clean(prefix)
        return sorted(f"{base}/{p.name}" for p in folder.iterdir() if p.is_file() and not p.name.endswith(".part"))


class SupabaseStorage:
    """A private Supabase Storage bucket, reached with the project's secret key."""

    backend = "supabase"

    def __init__(self, url: str, key: str, bucket: str, *, client: httpx.Client | None = None,
                 timeout: float = 30.0) -> None:
        if not (url and key and bucket):
            raise ValueError("SupabaseStorage needs a URL, a key and a bucket")
        self.base = url.rstrip("/") + "/storage/v1"
        self.bucket = bucket
        # storage-js sends the key both ways; the gateway checks apikey, Storage reads Authorization.
        self._headers = {"apikey": key, "Authorization": f"Bearer {key}"}
        self._client = client or httpx.Client(timeout=timeout)

    def _object_url(self, key: str) -> str:
        return f"{self.base}/object/{quote(self.bucket)}/{quote(_clean(key))}"

    def _fail(self, resp: httpx.Response, action: str) -> StorageError:
        try:
            body = resp.json()
            detail = body.get("message") or body.get("error") or resp.text
        except ValueError:
            detail = resp.text
        detail = str(detail)[:200]
        if resp.status_code in (401, 403):
            hint = "check SUPABASE_SERVICE_KEY (use the secret key, not the publishable one)"
        elif "bucket" in detail.lower() and "not found" in detail.lower():
            hint = f"create a private bucket named '{self.bucket}' in Supabase → Storage (or set SUPABASE_BUCKET)"
        else:
            hint = "check SUPABASE_URL and that Supabase is reachable"
        return StorageError(f"Supabase Storage couldn't {action} ({resp.status_code}: {detail}); {hint}.",
                            status=resp.status_code)

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        resp = self._client.post(self._object_url(key), content=data,
                                 headers={**self._headers, "Content-Type": content_type, "x-upsert": "true"})
        if resp.status_code >= 300:
            raise self._fail(resp, f"save {key}")

    def get(self, key: str) -> bytes | None:
        url = f"{self.base}/object/authenticated/{quote(self.bucket)}/{quote(_clean(key))}"
        resp = self._client.get(url, headers=self._headers)
        if resp.status_code == 200:
            return resp.content
        # Storage answers 400 (not 404) with "Object not found" for a missing file.
        if resp.status_code in (400, 404) and "not found" in resp.text.lower() and "bucket" not in resp.text.lower():
            return None
        raise self._fail(resp, f"read {key}")

    def delete(self, keys: list[str]) -> None:
        if not keys:
            return
        resp = self._client.request("DELETE", f"{self.base}/object/{quote(self.bucket)}",
                                    json={"prefixes": [_clean(k) for k in keys]}, headers=self._headers)
        if resp.status_code >= 300:
            raise self._fail(resp, f"delete {len(keys)} file(s)")

    def list(self, prefix: str) -> list[str]:
        base = _clean(prefix)
        names: list[str] = []
        offset = 0
        while True:
            resp = self._client.post(f"{self.base}/object/list/{quote(self.bucket)}", headers=self._headers,
                                     json={"prefix": base + "/", "limit": LIST_PAGE, "offset": offset,
                                           "sortBy": {"column": "name", "order": "asc"}})
            if resp.status_code >= 300:
                raise self._fail(resp, f"list {base}/")
            page = resp.json() or []
            # Folders come back with id null; only files have an id.
            names += [f"{base}/{item['name']}" for item in page if item.get("id") and item.get("name")]
            if len(page) < LIST_PAGE:
                return sorted(names)
            offset += LIST_PAGE


@lru_cache(maxsize=1)
def get_file_storage() -> FileStorage:
    s = get_settings()
    kind = (s.file_storage or "local").strip().lower()
    if kind == "local":
        return LocalStorage(s.workspace_dir)
    if kind == "supabase":
        missing = [name for name, value in (("SUPABASE_URL", s.supabase_url),
                                            ("SUPABASE_SERVICE_KEY", s.supabase_service_key)) if not value]
        if missing:
            raise ConfigurationException(
                f"FILE_STORAGE=supabase needs {', '.join(missing)}",
                public_message=f"File storage is set to Supabase but {' and '.join(missing)} is missing in .env.",
            )
        return SupabaseStorage(s.supabase_url, s.supabase_service_key, s.supabase_bucket or "uploads")
    raise ConfigurationException(f"Unknown FILE_STORAGE {kind}",
                                 public_message=f"FILE_STORAGE must be local or supabase, not '{kind}'.")


def is_remote() -> bool:
    """True when files live somewhere other than this machine's workspace folder."""
    return get_file_storage().backend != "local"


def reset_file_storage() -> None:
    get_file_storage.cache_clear()
