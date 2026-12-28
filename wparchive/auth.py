"""Bearer-token authentication for LAN-facing HTTP endpoints (web + MCP).

Loopback bindings (the defaults) may run without a token. Binding to any
non-loopback address requires a token so the archive is never exposed
unauthenticated on a local network.
"""

from __future__ import annotations

import base64
import json
import secrets
from http.cookies import SimpleCookie
from urllib.parse import parse_qsl, urlencode

from starlette.datastructures import Headers
from starlette.responses import Response

COOKIE_NAME = "wparchive_token"
QUERY_TOKEN = "token"


def is_loopback_host(host: str) -> bool:
    """Return True for localhost-style bind hosts."""
    h = (host or "").strip().lower().strip("[]")
    if h in {"localhost", "::1"}:
        return True
    if h.startswith("127."):
        return True
    return False


def validate_api_binding(host: str, token: str, service_name: str = "HTTP server") -> None:
    """Fail closed when a non-loopback binding has no API token configured."""
    if not is_loopback_host(host) and not (token or "").strip():
        raise ValueError(
            f"refusing to bind {service_name} to non-loopback host {host!r} "
            "without an API token; set [api] token (or WPARCHIVE_API_TOKEN) "
            "or bind to 127.0.0.1"
        )


def _token_matches(provided: str | None, expected: str) -> bool:
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided, expected)


def _header_token(headers: Headers, expected: str) -> bool:
    auth = headers.get("authorization", "")
    if auth:
        scheme, _, value = auth.partition(" ")
        value = value.strip()
        if scheme.lower() == "bearer" and _token_matches(value, expected):
            return True
        if scheme.lower() == "basic":
            try:
                decoded = base64.b64decode(value, validate=True).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                decoded = ""
            # Accept either "user:token" or ":token"; password/token part must match.
            _, sep, password = decoded.partition(":")
            if sep and _token_matches(password, expected):
                return True
    api_header = headers.get("x-api-token", "")
    return _token_matches(api_header, expected)


def _cookie_token(headers: Headers, cookie_name: str, expected: str) -> bool:
    raw = headers.get("cookie", "")
    if not raw:
        return False
    cookie = SimpleCookie()
    try:
        cookie.load(raw)
    except Exception:  # noqa: BLE001 - malformed Cookie header just fails auth
        return False
    morsel = cookie.get(cookie_name)
    return bool(morsel and _token_matches(morsel.value, expected))


async def _unauthorized(scope, receive, send) -> None:
    body = json.dumps({"detail": "unauthorized"}).encode()
    response = Response(
        body,
        status_code=401,
        media_type="application/json",
        headers={
            "WWW-Authenticate": 'Bearer realm="wparchive"',
            "Cache-Control": "no-store",
        },
    )
    await response(scope, receive, send)


class TokenAuthMiddleware:
    """Pure ASGI middleware enforcing a shared token.

    Accepted credentials:
      * ``Authorization: Bearer <token>``
      * ``Authorization: Basic <base64(:token)>`` (browser-friendly)
      * ``X-API-Token: <token>``
      * web only: ``wparchive_token`` cookie; a valid ``?token=`` on GET
        sets that cookie and redirects to the same URL without the token.
    """

    def __init__(
        self,
        app,
        token: str,
        *,
        cookie_name: str = COOKIE_NAME,
        allow_cookie: bool = True,
        allow_query_cookie: bool = False,
    ) -> None:
        self.app = app
        self.token = token
        self.cookie_name = cookie_name
        self.allow_cookie = allow_cookie
        self.allow_query_cookie = allow_query_cookie

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.token:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if _header_token(headers, self.token) or (
            self.allow_cookie
            and _cookie_token(headers, self.cookie_name, self.token)
        ):
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if self.allow_query_cookie and method in {"GET", "HEAD"}:
            pairs = parse_qsl(
                scope.get("query_string", b"").decode("latin-1"),
                keep_blank_values=True,
            )
            query_token = None
            remaining = []
            for key, value in pairs:
                if key == QUERY_TOKEN and query_token is None:
                    query_token = value
                else:
                    remaining.append((key, value))
            if _token_matches(query_token, self.token):
                qs = urlencode(remaining, doseq=True)
                location = scope.get("path", "/")
                if qs:
                    location += "?" + qs
                response = Response(
                    status_code=307,
                    headers={
                        "Location": location,
                        "Set-Cookie": (
                            f"{self.cookie_name}={self.token}; Path=/; "
                            "HttpOnly; SameSite=Strict"
                        ),
                        "Cache-Control": "no-store",
                    },
                )
                await response(scope, receive, send)
                return

        await _unauthorized(scope, receive, send)