"""
Outbound URL guard against SSRF (server-side request forgery).

The server makes requests to URLs that people type in: remote MCP servers added
from the Connections panel, webhook targets, and any future "fetch this page"
tool. Without a check, such a URL can point the server at things only it can
reach: the cloud's metadata service (``169.254.169.254``, which hands out
credentials), ``localhost`` admin ports, or other services on Render's private
network. The guard refuses those before any request is made.

Rules, in production (``OUTBOUND_ALLOW_PRIVATE`` unset):

* only ``http`` and ``https``;
* no ``localhost``, ``*.localhost``, ``*.internal``, ``*.local`` or metadata names;
* the host is resolved and **every** address it resolves to must be public
  (not private, loopback, link-local, carrier-grade NAT, multicast or reserved,
  IPv4-mapped IPv6 included). Numeric shorthands (``2130706433``, ``0x7f.1``,
  ``127.1``) are decoded first, and resolving catches a public-looking name that
  points at ``127.0.0.1``;
* ``OUTBOUND_ALLOW_HOSTS`` lists exceptions (an internal MCP server you trust).

In development private addresses are allowed (MCP servers on ``localhost`` are
normal on a laptop) unless ``OUTBOUND_ALLOW_PRIVATE=false``.

Limit: a name checked here could resolve differently a moment later (DNS
rebinding). Requests we make with httpx are checked again on every request,
redirects included, by ``httpx_guard_hook``; connections opened by libraries we
don't control (the MCP client) are checked when they're opened.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urlsplit

from agentic_chatbot.core.settings import get_settings

BLOCKED_HOSTNAMES = {"localhost", "metadata", "metadata.google.internal", "instance-data", "instance-data.ec2.internal"}
BLOCKED_SUFFIXES = (".localhost", ".internal", ".local", ".localdomain")


class BlockedURL(ValueError):
    """The URL points somewhere the server must not send requests. The message is user-safe."""


def allow_private() -> bool:
    s = get_settings()
    return s.outbound_allow_private if s.outbound_allow_private is not None else not s.is_production


def allowed_hosts() -> set[str]:
    return {h.strip().lower().rstrip(".") for h in get_settings().outbound_allow_hosts.split(",") if h.strip()}


def is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


_NUMERIC_HOST = re.compile(r"^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}$", re.I)


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address a numeric host means, including the shorthand forms browsers and C libraries accept
    (``2130706433``, ``0x7f.1``, ``127.1``, ``0177.0.0.1``), which ``ipaddress`` alone rejects."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if _NUMERIC_HOST.match(host):
        parts = []
        for part in host.split("."):
            base = 16 if part.lower().startswith("0x") else 8 if len(part) > 1 and part.startswith("0") else 10
            try:
                parts.append(int(part, base))
            except ValueError:
                return None
        # inet_aton rules: the last part fills the remaining bytes.
        widths = {1: [32], 2: [8, 24], 3: [8, 8, 16], 4: [8, 8, 8, 8]}[len(parts)]
        if any(p >= 2 ** w for p, w in zip(parts, widths, strict=True)):
            return None
        value = 0
        for p, w in zip(parts, widths, strict=True):
            value = (value << w) | p
        return ipaddress.IPv4Address(value)
    return None


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []  # a name that doesn't resolve can't reach anything; the request fails on its own
    return sorted({info[4][0] for info in infos})


def check_url(url: str, *, what: str = "This address") -> None:
    """Raise BlockedURL when ``url`` mustn't be requested from this server. Blocking (DNS): see check_url_async."""
    parts = urlsplit(str(url).strip())
    if parts.scheme not in ("http", "https"):
        raise BlockedURL(f"{what} must start with http:// or https://.")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise BlockedURL(f"{what} has no host name.")
    if host in allowed_hosts() or allow_private():
        return
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES):
        raise BlockedURL(f"{what} points at an internal name ({host}), which this server won't contact.")
    literal = _ip_literal(host)
    if literal is not None:
        if not is_public_ip(literal):
            raise BlockedURL(f"{what} points at a private or internal address ({host}), which this server won't contact.")
        return
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise BlockedURL(f"{what} has an invalid port.") from exc
    for address in _resolve(host, port):
        if not is_public_ip(ipaddress.ip_address(address.split("%")[0])):
            raise BlockedURL(f"{what} ({host}) resolves to a private or internal address ({address}), "
                             "which this server won't contact.")


async def check_url_async(url: str, *, what: str = "This address") -> None:
    await asyncio.to_thread(check_url, url, what=what)


async def httpx_guard_hook(request) -> None:  # httpx.Request
    """``event_hooks={"request": [httpx_guard_hook]}``: re-check every request an httpx client sends, redirects included."""
    await check_url_async(str(request.url), what="The address")
