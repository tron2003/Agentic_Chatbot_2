"""Pure-ASGI middleware (safe with streaming responses).

* Assigns each request an ID (or reuses a valid incoming ``X-Request-ID``),
  exposes it in the response header and in every log line.
* Logs one access line per request with status and duration.
* Adds security headers, including a Content-Security-Policy (below).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import time
from functools import lru_cache

from agentic_chatbot.core.context import new_request_id, request_id_var

logger = logging.getLogger("agentic_chatbot.access")

_VALID_ID = re.compile(r"^[A-Za-z0-9\-_.]{6,64}$")

SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
]
HSTS = (b"strict-transport-security", b"max-age=31536000; includeSubDomains")  # production only (HTTPS)

# Content-Security-Policy: what the browser may load and run on our pages. If an attacker ever gets
# HTML into a page (a model answer, a document name), the browser still refuses to run their script.
# * scripts: only our own files, plus the one inline script in index.html (the theme set before first
#   paint), allowed by its hash, never 'unsafe-inline';
# * styles: our files and inline styles (KaTeX writes style="" attributes into maths);
# * images: ours and data:/blob: (charts, previews) only. Never other sites: an image address is fetched the
#   moment it renders, so an injected instruction could make an answer leak data in one (prompt-injection
#   exfiltration). The answer renderer shows such pictures as links instead (frontend/src/lib/safe-media.ts);
# * requests (fetch, the chat stream): this origin only. No plugins, no framing, forms post here only.
_CSP_BASE = (
    "default-src 'self'; script-src 'self'{script_hashes}; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
# FastAPI's API docs page loads Swagger UI from jsDelivr and starts it with an inline script.
_CSP_DOCS = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data: https://fastapi.tiangolo.com; "
    "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
)
_INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def inline_script_hashes(html: str) -> list[str]:
    """CSP source expressions ('sha256-…') for every inline <script> in a page."""
    return [f"'sha256-{base64.b64encode(hashlib.sha256(body.encode('utf-8')).digest()).decode()}'"
            for body in _INLINE_SCRIPT.findall(html)]


@lru_cache(maxsize=1)
def content_security_policy() -> str:
    from agentic_chatbot.core.settings import get_settings

    hashes: list[str] = []
    index = get_settings().frontend_dist / "index.html"
    try:
        hashes = inline_script_hashes(index.read_text(encoding="utf-8"))
    except OSError:
        pass  # no built frontend (development with Vite, or API only): nothing inline to allow
    return _CSP_BASE.format(script_hashes="".join(f" {h}" for h in hashes))


@lru_cache(maxsize=1)
def _production() -> bool:
    from agentic_chatbot.core.settings import get_settings

    return get_settings().is_production


def security_headers(path: str) -> list[tuple[bytes, bytes]]:
    csp = _CSP_DOCS if path.rstrip("/").endswith("/docs") or path.endswith("/docs/oauth2-redirect") else content_security_policy()
    headers = [*SECURITY_HEADERS, (b"content-security-policy", csp.encode())]
    if _production():
        headers.append(HSTS)
    return headers


def reset_security_headers() -> None:
    content_security_policy.cache_clear()
    _production.cache_clear()


class RequestContextMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if _VALID_ID.match(incoming) else new_request_id()
        token = request_id_var.set(rid)
        start = time.perf_counter()
        status_holder = {"code": 500}
        path = scope.get("path", "")

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", rid.encode()))
                existing = {k.lower() for k, _ in headers}
                headers.extend(h for h in security_headers(path) if h[0] not in existing)
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if not path.startswith("/assets") and path not in ("/health",):
                logger.info(
                    "%s %s %s",
                    scope.get("method"),
                    path,
                    status_holder["code"],
                    extra={"status": status_holder["code"], "elapsed_ms": round((time.perf_counter() - start) * 1000, 1)},
                )
            request_id_var.reset(token)
