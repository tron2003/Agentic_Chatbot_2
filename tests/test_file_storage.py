"""File storage: the local and Supabase backends, and spreadsheets surviving a wiped disk."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from agentic_chatbot.core.settings import reset_caches
from agentic_chatbot.exception.exception import ConfigurationException
from agentic_chatbot.services import file_storage, spreadsheets
from agentic_chatbot.services.file_storage import LocalStorage, StorageError, SupabaseStorage

KEY = "sb_secret_test"
BUCKET = "uploads"


class FakeSupabase:
    """Just enough of Supabase Storage's REST API, in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path).removeprefix("/storage/v1/object/")
        self.calls.append(f"{request.method} {path}")
        if request.headers.get("apikey") != KEY or request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(403, json={"statusCode": "403", "error": "Unauthorized", "message": "Invalid key"})
        if path.startswith("list/"):
            bucket = path.removeprefix("list/")
            if bucket != BUCKET:
                return httpx.Response(400, json={"error": "not_found", "message": "Bucket not found"})
            body = json.loads(request.content)
            prefix, limit, offset = body["prefix"], body["limit"], body["offset"]
            names = sorted(k[len(prefix):] for k in self.objects if k.startswith(prefix) and "/" not in k[len(prefix):])
            return httpx.Response(200, json=[{"name": n, "id": f"id-{n}"} for n in names[offset:offset + limit]])
        if path.startswith("authenticated/"):
            key = path.removeprefix(f"authenticated/{BUCKET}/")
            if key in self.objects:
                return httpx.Response(200, content=self.objects[key])
            return httpx.Response(400, json={"statusCode": "404", "error": "not_found", "message": "Object not found"})
        if request.method == "DELETE":
            for key in json.loads(request.content)["prefixes"]:
                self.objects.pop(key, None)
            return httpx.Response(200, json=[])
        if request.method == "POST":
            bucket, _, key = path.partition("/")
            if bucket != BUCKET:
                return httpx.Response(400, json={"error": "not_found", "message": "Bucket not found"})
            if key in self.objects and request.headers.get("x-upsert") != "true":
                return httpx.Response(400, json={"message": "The resource already exists"})
            self.objects[key] = request.content
            return httpx.Response(200, json={"Key": f"{bucket}/{key}"})
        return httpx.Response(405)


@pytest.fixture
def fake() -> FakeSupabase:
    return FakeSupabase()


def _storage(fake: FakeSupabase, *, key: str = KEY, bucket: str = BUCKET) -> SupabaseStorage:
    return SupabaseStorage("https://proj.supabase.co/", key, bucket, client=httpx.Client(transport=httpx.MockTransport(fake.handler)))


# --- Supabase backend -------------------------------------------------------------------------------

def test_supabase_put_get_list_delete(fake):
    s = _storage(fake)
    s.put("data/a.xlsx", b"one")
    s.put("data/a.xlsx", b"two")            # upsert: replacing is fine
    s.put("data/a.json", b"{}", "application/json")
    s.put("other/x.txt", b"x")
    assert s.get("data/a.xlsx") == b"two"
    assert s.list("data") == ["data/a.json", "data/a.xlsx"]
    s.delete(["data/a.xlsx", "data/a.json"])
    assert s.list("data") == [] and s.list("other") == ["other/x.txt"]


def test_supabase_missing_object_is_none_not_an_error(fake):
    assert _storage(fake).get("data/nope.csv") is None


def test_supabase_bad_key_says_which_key(fake):
    with pytest.raises(StorageError) as err:
        _storage(fake, key="sb_publishable_wrong").put("data/a.csv", b"x")
    assert err.value.status == 403 and "SUPABASE_SERVICE_KEY" in str(err.value)


def test_supabase_missing_bucket_says_how_to_create_it(fake):
    with pytest.raises(StorageError, match="create a private bucket named 'missing'"):
        _storage(fake, bucket="missing").list("data")


def test_supabase_list_pages_through_everything(fake, monkeypatch):
    monkeypatch.setattr(file_storage, "LIST_PAGE", 2)
    s = _storage(fake)
    for i in range(5):
        fake.objects[f"data/{i}.csv"] = b"x"
    assert len(s.list("data")) == 5
    assert sum(c.startswith("POST list/") for c in fake.calls) == 3


def test_keys_cannot_escape_the_folder(tmp_path):
    local = LocalStorage(tmp_path)
    for bad in ("../secret", "data/../../x", "", "/"):
        with pytest.raises(ValueError):
            local.put(bad, b"x")


def test_local_storage_roundtrip(tmp_path):
    local = LocalStorage(tmp_path)
    local.put("data/a.csv", b"1,2")
    assert local.get("data/a.csv") == b"1,2" and local.list("data") == ["data/a.csv"]
    assert not list((tmp_path / "data").glob("*.part"))
    local.delete(["data/a.csv"])
    assert local.get("data/a.csv") is None


# --- configuration ------------------------------------------------------------------------------------

def test_default_is_local(monkeypatch):
    assert file_storage.get_file_storage().backend == "local" and not file_storage.is_remote()


def test_supabase_needs_url_and_key(monkeypatch):
    monkeypatch.setenv("FILE_STORAGE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "")
    reset_caches()
    file_storage.reset_file_storage()
    with pytest.raises(ConfigurationException) as err:
        file_storage.get_file_storage()
    assert "SUPABASE_URL and SUPABASE_SERVICE_KEY" in err.value.public_message


def test_unknown_backend_is_refused(monkeypatch):
    monkeypatch.setenv("FILE_STORAGE", "s3")
    reset_caches()
    file_storage.reset_file_storage()
    with pytest.raises(ConfigurationException) as err:
        file_storage.get_file_storage()
    assert "local or supabase" in err.value.public_message


# --- spreadsheets on remote storage -------------------------------------------------------------------

@pytest.fixture
def remote(fake, monkeypatch) -> FakeSupabase:
    storage = _storage(fake)
    monkeypatch.setattr(file_storage, "get_file_storage", lambda: storage)
    spreadsheets.reset_sync_state()
    return fake


def _csv(tmp_path: Path) -> Path:
    src = tmp_path / "sales.csv"
    src.write_text("party,amount\nAcme,100\nBolt,250\n", encoding="utf-8")
    return src


def test_spreadsheet_survives_a_wiped_disk(remote, tmp_path):
    spreadsheets.save_copy(_csv(tmp_path), "doc1", "sales.csv")
    assert set(remote.objects) == {"data/doc1.csv", "data/doc1.json"}

    # Render restarts: the workspace folder is empty again.
    for p in spreadsheets.data_dir().iterdir():
        p.unlink()
    spreadsheets._cache.clear()
    spreadsheets.reset_sync_state()

    assert spreadsheets.warm_cache() == 1
    result, used = spreadsheets.run_query("SELECT SUM(amount) AS total FROM sales")
    assert "350" in result and used == ["sales.csv"]


def test_removing_a_document_removes_the_stored_copy(remote, tmp_path):
    spreadsheets.save_copy(_csv(tmp_path), "doc1", "sales.csv")
    spreadsheets.remove_copies("doc1")
    assert remote.objects == {}
    assert not list(spreadsheets.data_dir().glob("doc1.*"))


def test_sync_drops_old_copies_deleted_elsewhere_but_keeps_new_ones(remote, tmp_path):
    folder = spreadsheets.data_dir()
    folder.mkdir(parents=True, exist_ok=True)
    old, new = folder / "gone.csv", folder / "fresh.csv"
    old.write_text("a\n1\n", encoding="utf-8")
    new.write_text("a\n1\n", encoding="utf-8")
    hour_ago = time.time() - 3600
    os.utime(old, (hour_ago, hour_ago))

    spreadsheets.sync_from_storage(force=True)
    assert not old.exists()   # another server deleted it from the bucket
    assert new.exists()       # may still be on its way to the bucket


def test_sync_is_rate_limited(remote):
    spreadsheets.sync_from_storage(force=True)
    before = len(remote.calls)
    spreadsheets.sync_from_storage()
    assert len(remote.calls) == before


def test_storage_outage_keeps_using_the_cache(monkeypatch, tmp_path):
    class Down:
        backend = "supabase"

        def list(self, prefix):
            raise StorageError("Supabase Storage couldn't list data/ (503)")

    spreadsheets.save_copy(_csv(tmp_path), "doc1", "sales.csv")   # local backend: cache only
    monkeypatch.setattr(file_storage, "get_file_storage", lambda: Down())
    spreadsheets.reset_sync_state()
    result, _ = spreadsheets.run_query("SELECT COUNT(*) AS n FROM sales")
    assert "2" in result


def test_local_backend_never_calls_the_network(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no network with FILE_STORAGE=local")

    monkeypatch.setattr(httpx.Client, "send", boom)
    spreadsheets.save_copy(_csv(tmp_path), "doc1", "sales.csv")
    assert spreadsheets.warm_cache() == 1
    spreadsheets.remove_copies("doc1")
