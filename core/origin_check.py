"""Refuse cross-origin state changes and WebSocket handshakes (#502).

The session cookie is SameSite=Lax, which still attaches it to requests from
same-site origins: another port on the host or a sibling subdomain. Browsers
send Origin on every unsafe request and WebSocket handshake, so comparing it
with the app's own origin stops those requests without CSRF tokens.

The app's origin comes from the Host header. The scheme cannot be checked
against the request, because a TLS-terminating proxy hides it, so a missing
Host port falls back to the default port of the Origin's scheme. A request
with no Origin comes from a script or curl, which holds no victim's cookie,
and passes.

This is raw ASGI middleware because FastAPI's HTTP middleware never sees
WebSocket handshakes.
"""

import logging
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from core.config_loader import global_config
from core.log_safety import log_safe

logger = logging.getLogger("quadlet-manager.origin")

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
# RFC 6455 "policy violation". Closing before accept makes the server answer
# the handshake with HTTP 403.
_POLICY_VIOLATION = 1008


def _origin_key(origin: str) -> tuple[str, str, int] | None:
    """Return (scheme, host, port) with the default port filled in, or None."""
    try:
        parts = urlsplit(origin)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in _DEFAULT_PORTS or not host:
        return None
    return parts.scheme, host, port or _DEFAULT_PORTS[parts.scheme]


def _host_key(host_header: str, scheme: str) -> tuple[str, int] | None:
    """Return (host, port) from a Host header, defaulting the port by scheme."""
    try:
        parts = urlsplit(f"//{host_header}")
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    return host, port or _DEFAULT_PORTS[scheme]


def is_allowed_origin(origin: str, host_header: str) -> bool:
    """True if ``origin`` is the app's own, per Host, or is listed in config."""
    key = _origin_key(origin)
    if key is None:
        return False
    if key in {_origin_key(allowed) for allowed in global_config.allowed_origins}:
        return True
    scheme, host, port = key
    return _host_key(host_header, scheme) == (host, port)


def _is_refused(scope) -> bool:
    if scope["type"] == "http":
        if scope["method"] in _SAFE_METHODS:
            return False
    elif scope["type"] != "websocket":
        return False
    headers = Headers(scope=scope)
    origin = headers.get("origin")
    if origin is None:
        return False
    return not is_allowed_origin(origin, headers.get("host", ""))


class OriginCheckMiddleware:
    """Refuse unsafe requests and WebSocket handshakes from a foreign Origin."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not _is_refused(scope):
            await self.app(scope, receive, send)
            return
        origin = Headers(scope=scope).get("origin")
        logger.warning("Refused cross-origin %s to %s from %s",
                       scope["type"], log_safe(scope["path"]), log_safe(origin))
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": _POLICY_VIOLATION})
            return
        await PlainTextResponse("Cross-origin request refused.", status_code=403)(scope, receive, send)
