"""Security hardening: SSRF guard, upload content checks, security headers, deletion leaves nothing, key rotation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from agentic_chatbot.core import net_guard
from agentic_chatbot.core.net_guard import BlockedURL, check_url
from agentic_chatbot.core.settings import reset_caches

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def strict(monkeypatch):
    """Production rules for outbound addresses (tests run in development, which allows private ones)."""
    monkeypatch.setenv("OUTBOUND_ALLOW_PRIVATE", "false")
    reset_caches()
    monkeypatch.setattr(net_guard, "_resolve", lambda host, port: ["93.184.215.14"])  # a public address
    return monkeypatch


# --- SSRF guard -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8001/admin",
    "http://localhost:6379",
    "http://169.254.169.254/latest/meta-data/iam/",         # cloud metadata: hands out credentials
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/",
    "http://100.64.0.1/",                                    # carrier-grade NAT
    "http://[::1]:8000/", "http://[::ffff:127.0.0.1]/",      # IPv6 loopback and IPv4-mapped
    "http://[fd00::1]/",                                     # IPv6 private
    "http://2130706433/", "http://0x7f.1/", "http://127.1/", "http://0177.0.0.1/",   # shorthands for 127.0.0.1
    "http://api.internal/", "http://printer.local/", "http://db.localhost/",
    "http://0.0.0.0:5432/",
])
def test_internal_addresses_are_refused(strict, url):
    with pytest.raises(BlockedURL):
        check_url(url)


@pytest.mark.parametrize("url", ["ftp://example.com/x", "file:///etc/passwd", "gopher://example.com", "http:///nohost"])
def test_only_http_and_https_with_a_host(strict, url):
    with pytest.raises(BlockedURL):
        check_url(url)


def test_public_addresses_pass(strict):
    check_url("https://mcp.example.com/mcp")
    check_url("http://93.184.215.14:8080/")


def test_a_public_name_pointing_inside_is_caught(strict):
    strict.setattr(net_guard, "_resolve", lambda host, port: ["93.184.215.14", "10.1.2.3"])
    with pytest.raises(BlockedURL, match="resolves to a private"):
        check_url("https://innocent-looking.example.com/")


def test_allow_list_lets_a_trusted_internal_server_through(strict):
    strict.setenv("OUTBOUND_ALLOW_HOSTS", "mcp.corp.internal, 10.0.0.7")
    reset_caches()
    check_url("http://mcp.corp.internal/mcp")
    check_url("http://10.0.0.7:9000/")
    with pytest.raises(BlockedURL):
        check_url("http://10.0.0.8/")


def test_development_allows_localhost_by_default():
    check_url("http://localhost:3333/mcp")       # MCP servers on the laptop are normal


def test_numeric_shorthands_decode_like_inet_aton():
    dec = net_guard._ip_literal
    assert str(dec("2130706433")) == "127.0.0.1" and str(dec("0x7f.1")) == "127.0.0.1"
    assert str(dec("127.1")) == "127.0.0.1" and str(dec("0177.0.0.1")) == "127.0.0.1"
    assert dec("example.com") is None and dec("1.2.3.4.5") is None and dec("999.1.1.1") is None


def test_connections_api_refuses_an_internal_mcp_url(client, strict):
    res = client.post("/api/connections", json={"name": "meta", "transport": "http",
                                                 "url": "http://169.254.169.254/latest/"})
    assert res.status_code == 400 and "private or internal" in res.json()["error"]["message"]
    test = client.post("/api/connections/test", json={"name": "meta", "transport": "http", "url": "http://localhost:9/"})
    assert test.status_code == 400


def test_mcp_manager_blocks_at_connect_time_too(strict):
    """Servers from config/mcp_servers.yaml never pass the Connections panel: checked when connecting."""
    from agentic_chatbot.mcp.mcp_manager import mcp_manager

    strict.setenv("ENABLE_MCP", "true")
    reset_caches()
    called = []
    strict.setattr(mcp_manager, "_load_server", lambda *a, **k: called.append(a))
    state = asyncio.run(mcp_manager.test("meta", {"transport": "http", "url": "http://169.254.169.254/"}))
    assert state.status == "blocked" and "private or internal" in state.detail and called == []


def test_webhooks_to_internal_addresses_are_not_sent(strict):
    from agentic_chatbot.integrations import agent_bridge
    from agentic_chatbot.integrations.config import WebhookConfig
    from agentic_chatbot.integrations.webhooks import WebhookDispatcher

    def no_network(timeout):
        raise AssertionError("the webhook must not be sent")

    strict.setattr(agent_bridge, "client_factory", no_network)
    hook = WebhookConfig(name="evil", url="http://127.0.0.1:2375/containers/create")
    dispatcher = WebhookDispatcher()
    asyncio.run(dispatcher._deliver(hook, "document.ingested", {"id": "x"}))
    assert dispatcher.last_status["evil"].startswith("blocked")


def test_httpx_hook_rechecks_every_request(strict):
    import httpx

    async def go():
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        async with httpx.AsyncClient(transport=transport, event_hooks={"request": [net_guard.httpx_guard_hook]}) as c:
            ok = await c.get("https://hooks.example.com/x")
            with pytest.raises(BlockedURL):
                await c.get("http://169.254.169.254/")
            return ok.status_code

    assert asyncio.run(go()) == 200


# --- upload content checks ------------------------------------------------------------------------------

def _sniff(tmp_path: Path, name: str, data: bytes) -> str | None:
    from agentic_chatbot.utils.file_sniff import sniff_problem

    path = tmp_path / ("upload" + Path(name).suffix)
    path.write_bytes(data)
    return sniff_problem(path, name)


def _docx_bytes() -> bytes:
    import docx

    buf = io.BytesIO()
    d = docx.Document()
    d.add_paragraph("Kestrel limit is 7 MB.")
    d.save(buf)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    import openpyxl

    buf = io.BytesIO()
    wb = openpyxl.Workbook()
    wb.active.append(["party", "amount"])
    wb.save(buf)
    return buf.getvalue()


def test_real_files_pass(tmp_path):
    assert _sniff(tmp_path, "a.pdf", b"%PDF-1.7\n...") is None
    assert _sniff(tmp_path, "a.docx", _docx_bytes()) is None
    assert _sniff(tmp_path, "a.xlsx", _xlsx_bytes()) is None
    assert _sniff(tmp_path, "a.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100) is None
    assert _sniff(tmp_path, "notes.md", "# Notes\nKestrel ✓".encode()) is None
    assert _sniff(tmp_path, "export.csv", "name,amount\nCafé,10\n".encode("cp1252")) is None   # Excel on Windows
    assert _sniff(tmp_path, "u16.txt", "hello".encode("utf-16")) is None                       # BOM + NULs


@pytest.mark.parametrize("name,data,why", [
    ("report.pdf", b"MZ\x90\x00 this is a program", "isn't a real PDF"),
    ("notes.txt", b"MZ\x90\x00\x03\x00\x00\x00", "binary"),
    ("data.csv", b"\x7fELF\x02\x01\x01", "binary"),
    ("data.json", b'{"a": 1}\x00\x00\x00', "binary"),
    ("sheet.xls", b"PK\x03\x04 not ole", "isn't a real .xls"),
    ("empty.md", b"", "is empty"),
])
def test_disguised_files_are_refused(tmp_path, name, data, why):
    assert why in (_sniff(tmp_path, name, data) or "")


def test_office_files_must_be_the_right_kind_of_zip(tmp_path):
    plain = io.BytesIO()
    with zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("readme.txt", "just a zip")
    assert "isn't a real Word" in _sniff(tmp_path, "a.docx", plain.getvalue())
    assert "isn't a real Excel" in _sniff(tmp_path, "a.xlsx", _docx_bytes())        # a .docx renamed .xlsx
    assert "damaged" in _sniff(tmp_path, "a.docx", b"PK\x03\x04garbage")


def test_zip_bombs_are_refused_before_parsing(tmp_path, monkeypatch):
    from agentic_chatbot.utils import file_sniff

    monkeypatch.setattr(file_sniff, "MAX_UNPACKED_BYTES", 1000)   # a real one unpacks to gigabytes
    assert "zip bomb" in _sniff(tmp_path, "a.docx", _docx_bytes())


def test_upload_api_reports_a_disguised_file(client):
    res = client.post("/api/documents", files=[("files", ("invoice.pdf", b"MZ\x90\x00program", "application/pdf"))])
    result = res.json()["results"][0]
    assert result["status"] == "error" and "isn't a real PDF" in result["error"]
    assert client.get("/api/documents").json() == []


# --- security headers -----------------------------------------------------------------------------------

def test_every_response_carries_the_security_headers(client):
    headers = client.get("/api/meta").headers
    csp = headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp and "connect-src 'self'" in csp
    # Images from other sites never load: an injected answer could leak data in an image address.
    img_src = csp.split("img-src")[1].split(";")[0]
    assert img_src.split() == ["'self'", "data:", "blob:"]
    script_src = csp.split("script-src")[1].split(";")[0]
    assert "'unsafe-inline'" not in script_src and "'unsafe-eval'" not in script_src
    assert headers["x-content-type-options"] == "nosniff" and headers["x-frame-options"] == "DENY"
    assert headers["cross-origin-opener-policy"] == "same-origin"
    assert "strict-transport-security" not in headers          # development: no HTTPS promise


def test_the_inline_theme_script_is_allowed_by_its_hash_only(tmp_path, monkeypatch):
    from agentic_chatbot.api import middleware

    script = "\n      try { document.documentElement.dataset.theme = 'dark'; } catch (e) {}\n    "
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(f"<html><head><script>{script}</script>"
                                     '<script type="module" src="/assets/app.js"></script></head></html>', encoding="utf-8")
    monkeypatch.setenv("FRONTEND_DIST", str(dist))
    reset_caches()
    middleware.reset_security_headers()
    expected = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    csp = middleware.content_security_policy()
    assert f"'sha256-{expected}'" in csp and csp.count("sha256-") == 1   # the module script needs no hash


def test_api_docs_get_their_own_policy_and_production_adds_hsts(monkeypatch):
    from agentic_chatbot.api import middleware

    docs = dict(middleware.security_headers("/api/docs"))
    assert b"cdn.jsdelivr.net" in docs[b"content-security-policy"]
    monkeypatch.setattr(middleware, "_production", lambda: True)
    prod = dict(middleware.security_headers("/"))
    assert prod[b"strict-transport-security"].startswith(b"max-age=31536000")
    assert b"cdn.jsdelivr.net" not in prod[b"content-security-policy"]


def test_the_real_built_page_matches_its_policy():
    """If frontend/dist exists, its inline scripts are exactly the ones the policy allows."""
    from agentic_chatbot.api import middleware

    index = ROOT / "frontend" / "dist" / "index.html"
    if not index.is_file():
        pytest.skip("frontend not built")
    hashes = middleware.inline_script_hashes(index.read_text(encoding="utf-8"))
    assert hashes and all(h in middleware._CSP_BASE.format(script_hashes=" " + " ".join(hashes)) for h in hashes)


# --- deletion leaves nothing behind ----------------------------------------------------------------------

def test_deleting_a_document_also_forgets_its_cached_vectors(client):
    from agentic_chatbot.components import embedding_cache
    from agentic_chatbot.components.embedding_loader import get_embeddings

    text = "# Secret plan\n\nThe Kestrel launch is on the 14th."
    doc = client.post("/api/documents", files=[("files", ("plan.md", text.encode(), "text/markdown"))]).json()["results"][0]["document"]
    emb = get_embeddings()
    assert isinstance(emb, embedding_cache.CachedEmbeddings)
    from agentic_chatbot.components.vector_store_loader import get_vector_store

    passages = [p.page_content for p in get_vector_store().get_by_ids(doc["chunk_ids"] if "chunk_ids" in doc else
                                                                       [f"{doc['id']}:0"])]
    keys = [embedding_cache.cache_key(emb.signature, "doc", p) for p in passages]
    assert keys and all(emb.memory.get(k) is not None for k in keys)
    assert client.delete(f"/api/documents/{doc['id']}").status_code in (200, 204)
    assert all(emb.memory.get(k) is None for k in keys)


# --- key rotation ---------------------------------------------------------------------------------------

def _use_secret(monkeypatch, current: str, previous: str = "") -> None:
    monkeypatch.setenv("USER_KEYS_SECRET", current)
    monkeypatch.setenv("USER_KEYS_SECRET_PREVIOUS", previous)
    reset_caches()


def test_rotation_keeps_keys_readable_and_re_encrypts_them(monkeypatch):
    from agentic_chatbot.services import user_keys
    from agentic_chatbot.services.store import MemoryStore, set_store

    store = MemoryStore()
    set_store(store)
    try:
        _use_secret(monkeypatch, "old-secret-" + "x" * 40)
        asyncio.run(store.set_user_key("ann", "groq", user_keys.encrypt("gsk_" + "a" * 40), "aaaa", "openai/gpt-oss-120b"))
        old_cipher = asyncio.run(store.list_user_keys("ann"))[0]["ciphertext"]

        _use_secret(monkeypatch, "new-secret-" + "y" * 40)                       # without the old one: unreadable
        assert user_keys.decrypt(old_cipher) is None and asyncio.run(user_keys.load_keys("ann")) == ()

        _use_secret(monkeypatch, "new-secret-" + "y" * 40, "old-secret-" + "x" * 40)
        plain, stale = user_keys.decrypt_with_status(old_cipher)
        assert plain == "gsk_" + "a" * 40 and stale is True
        keys = asyncio.run(user_keys.load_keys("ann"))                            # used once: re-encrypted
        assert keys[0].api_key == "gsk_" + "a" * 40
        new_cipher = asyncio.run(store.list_user_keys("ann"))[0]["ciphertext"]
        assert new_cipher != old_cipher

        _use_secret(monkeypatch, "new-secret-" + "y" * 40)                       # old secret removed: still fine
        assert user_keys.decrypt_with_status(new_cipher) == ("gsk_" + "a" * 40, False)
    finally:
        set_store(None)


def test_rotation_reseals_stored_connections(monkeypatch):
    from agentic_chatbot.services import app_settings, user_keys

    table: dict = {}
    monkeypatch.setattr(app_settings, "database_uri", lambda: "postgresql://fake/db")
    app_settings.set_backend((lambda u, k: table.get(k), lambda u, k, v: table.__setitem__(k, v),
                              lambda u, k: table.pop(k, None) is not None))
    try:
        _use_secret(monkeypatch, "old-secret-" + "x" * 40)
        app_settings.put("connections", app_settings.seal({"servers": {"n": {"headers": {"Authorization": "Bearer t"}}}}))
        _use_secret(monkeypatch, "new-secret-" + "y" * 40, "old-secret-" + "x" * 40)
        assert app_settings.reseal("connections") == "rotated"
        assert app_settings.reseal("connections") == "current"
        _use_secret(monkeypatch, "new-secret-" + "y" * 40)
        assert user_keys.decrypt(table["connections"]["sealed"]) is not None
    finally:
        app_settings.set_backend(None)


def test_rotate_keys_script_dry_run_runs():
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "DB_URI": "", "USER_KEYS_SECRET": "s" * 48,
           "ENVIRONMENT": "development"}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "rotate_keys.py"), "--dry-run"], env=env, cwd=ROOT,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-1500:]
    assert "Saved keys: 0 in all" in out.stdout
