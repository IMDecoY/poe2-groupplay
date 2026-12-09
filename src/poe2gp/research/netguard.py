"""SSRF guard: decide whether a URL/host may be fetched, and enforce it at connect time.

`is_public_url` never raises: anything unparseable or ambiguous is "not public". Names are
resolved (injectable via the module-level ``resolve_host``) and every address must be globally
routable (no loopback, RFC1918, CGNAT 100.64/10, link-local, NAT64/6to4-embedded private ...).
`GuardedTransport` repeats the check for the connection itself and pins the connection to the
validated address, so a DNS answer that changes between check and connect (rebinding) cannot
reach an internal host.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

_PRIVATE_SUFFIXES = (
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".localdomain",
    ".ts.net",
    ".corp",
    ".localhost",
    ".home.arpa",
    ".intranet",
    ".private",
)
_LEGACY_LAST_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_HOST_CHARS = re.compile(r"^[a-z0-9._-]+$")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], list[str]]


def resolve_host(host: str) -> list[str]:
    """All addresses of `host` (empty when it does not resolve)."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return sorted({str(info[4][0]) for info in infos})


def ip_allowed(ip: IPAddress) -> bool:
    """True only for globally routable unicast addresses (also looking inside v6 wrappers)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip_allowed(ip.ipv4_mapped)
        if ip in _NAT64:
            return ip_allowed(ipaddress.IPv4Address(ip.packed[-4:]))
        if ip in _NAT64_LOCAL or ip.teredo is not None:
            return False
        if ip.sixtofour is not None:
            return ip_allowed(ip.sixtofour)
    return ip.is_global and not ip.is_multicast


def _parse_literal(host: str) -> IPAddress | None:
    """The IP a host spells (also 127.1 / 0x7f.0.0.1 / 0177.0.0.1 / 2130706433), None for names.

    Raises ValueError for hosts that look numeric but are not valid addresses.
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if ":" in host:
        raise ValueError(f"invalid IPv6 literal {host!r}")
    if _LEGACY_LAST_LABEL.fullmatch(host.rsplit(".", 1)[-1]):
        try:  # inet_aton accepts the short, octal and hex forms the OS resolver would
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError as exc:
            raise ValueError(f"invalid numeric host {host!r}") from exc
    return None


def public_addresses(host: str, resolve: Resolver | None = None) -> list[str]:
    """Validated addresses for `host`, or [] when it must not be contacted."""
    host = host.strip().lower().rstrip(".")
    if not host:
        return []
    try:
        literal = _parse_literal(host)
    except ValueError:
        return []
    if literal is not None:
        return [str(literal)] if ip_allowed(literal) else []
    if not _HOST_CHARS.match(host):
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return []
        if not _HOST_CHARS.match(host):
            return []
    if "." not in host or host == "localhost" or host.endswith(_PRIVATE_SUFFIXES):
        return []
    addresses = (resolve or resolve_host)(host)
    parsed: list[IPAddress] = []
    for raw in addresses:
        try:
            parsed.append(ipaddress.ip_address(raw.split("%", 1)[0]))
        except ValueError:
            return []
    if not parsed or not all(ip_allowed(ip) for ip in parsed):
        return []
    return [str(ip) for ip in parsed]


def is_public_url(url: str, resolve: Resolver | None = None) -> bool:
    """Cheap-but-strict SSRF guard for model/search/redirect supplied URLs. Never raises."""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https"):
            return False
        parts.port  # noqa: B018 - raises ValueError on a malformed port
        host = parts.hostname or ""
    except ValueError:
        return False
    return bool(public_addresses(host, resolve))


class GuardedTransport(httpx.BaseTransport):
    """Transport that refuses non-public targets and connects to the address it validated."""

    def __init__(
        self, inner: httpx.BaseTransport | None = None, resolve: Resolver | None = None
    ) -> None:
        # No keep-alive: the inner pool is keyed by the pinned IP, so a pooled TLS session
        # verified for one hostname must never be reused for another host on the same IP.
        self._inner = inner or httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))
        self._resolve = resolve

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        addresses = public_addresses(host, self._resolve)
        if not addresses:
            logger.warning("blocked connection to non-public host %r", host)
            raise httpx.ConnectError(f"refusing non-public host {host!r}", request=request)
        if addresses == [host.lower().rstrip(".")]:  # already an IP literal
            return self._inner.handle_request(request)
        original = request.url
        last: httpx.ConnectError | None = None
        for address in addresses:
            request.url = original.copy_with(host=address)
            request.extensions = {**request.extensions, "sni_hostname": host}
            try:
                return self._inner.handle_request(request)
            except httpx.ConnectError as exc:
                last = exc
            finally:
                request.url = original  # callers must see the hostname, never the pinned IP
        assert last is not None
        raise last

    def close(self) -> None:
        self._inner.close()
