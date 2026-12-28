"""Tests for LAN API token authentication (web + MCP ASGI middleware)."""

from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from wparchive.auth import (
    COOKIE_NAME,
    TokenAuthMiddleware,
    is_loopback_host,
    validate_api_binding,
)
from wparchive.web import create_app


def test_loopback_host_detection():
    for host in ("127.0.0.1", "127.1.2.3", "localhost", "LOCALHOST", "::1", "[::1]"):
        assert is_loopback_host(host)
    for host in ("0.0.0.0", "192.168.1.115", "::", "example.com", ""):
        assert not is_loopback_host(host)


def test_validate_api_binding_fails_closed():
    validate_api_binding("127.0.0.1", "", "web")
    validate_api_binding("localhost", "", "web")
    validate_api_binding("::1", "", "mcp")
    validate_api_binding("0.0.0.0", "secret", "web")
    with pytest.raises(ValueError, match=r"API token"):
        validate_api_binding("0.0.0.0", "", "web")
    with pytest.raises(ValueError, match=r"API token"):
        validate_api_binding("192.168.1.115", "   ", "MCP HTTP")


@pytest.fixture()
def token_client(store, cfg):
    cfg.api.token = "s3cret-token"
    return TestClient(create_app(store, cfg))


def test_web_requires_auth_when_token_set(token_client):
    for path in ("/", "/search?q=x", "/chats", "/health"):
        r = token_client.get(path)
        assert r.status_code == 401
        assert r.json() == {"detail": "unauthorized"}
        assert r.headers["cache-control"] == "no-store"
        assert "Bearer" in r.headers["www-authenticate"]
    # wrong tokens also fail
    assert token_client.get(
        "/health", headers={"Authorization": "Bearer wrong"}
    ).status_code == 401
    assert token_client.get(
        "/health", headers={"X-API-Token": "wrong"}
    ).status_code == 401


def test_web_bearer_basic_and_api_header(token_client):
    r = token_client.get("/health", headers={"Authorization": "Bearer s3cret-token"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    basic = base64.b64encode(b":s3cret-token").decode()
    r = token_client.get("/health", headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 200

    basic_user = base64.b64encode(b"asaf:s3cret-token").decode()
    r = token_client.get("/health", headers={"Authorization": f"Basic {basic_user}"})
    assert r.status_code == 200

    r = token_client.get("/health", headers={"X-API-Token": "s3cret-token"})
    assert r.status_code == 200


def test_web_query_token_sets_cookie_and_redirects(token_client):
    r = token_client.get(
        "/?q=merhaba&token=s3cret-token&deleted=1", follow_redirects=False
    )
    assert r.status_code == 307
    assert r.headers["location"] == "/?q=merhaba&deleted=1"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE_NAME}=s3cret-token;")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    # Cookie now authorizes subsequent requests, including JSON/media routes.
    assert token_client.get("/search?q=x").status_code == 200
    assert token_client.get("/health").status_code == 200
    # Another client does not have the cookie.
    assert token_client.get(
        "/health", headers={"Cookie": f"{COOKIE_NAME}=wrong"}
    ).status_code == 401


def test_web_bad_query_token_is_401(token_client):
    r = token_client.get("/?token=wrong", follow_redirects=False)
    assert r.status_code == 401
    assert "set-cookie" not in r.headers


def test_web_without_token_unchanged(store, cfg):
    cfg.api.token = ""
    client = TestClient(create_app(store, cfg))
    assert client.get("/health").status_code == 200
    assert client.get("/search?q=x").status_code == 200


def _mcp_like_app() -> Starlette:
    async def ok(_request):
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/mcp", ok, methods=["GET", "POST"])])


def test_mcp_middleware_bearer_only():
    wrapped = TokenAuthMiddleware(
        _mcp_like_app(), "mcp-secret",
        allow_cookie=False, allow_query_cookie=False,
    )
    client = TestClient(wrapped)
    assert client.get("/mcp").status_code == 401
    assert client.get("/mcp?token=mcp-secret").status_code == 401
    assert client.get(
        "/mcp", headers={"Authorization": "Bearer mcp-secret"}
    ).status_code == 200
    assert client.get(
        "/mcp", headers={"Authorization": "Bearer mcp-secret"}
    ).text == "ok"
    assert client.get(
        "/mcp", headers={"X-API-Token": "mcp-secret"}
    ).status_code == 200
    # Cookie is not honored for MCP; clients must send an auth header.
    assert client.get(
        "/mcp", headers={"Cookie": f"{COOKIE_NAME}=mcp-secret"}
    ).status_code == 401


def test_middleware_empty_token_passthrough():
    client = TestClient(TokenAuthMiddleware(_mcp_like_app(), "", allow_query_cookie=False))
    assert client.get("/mcp").status_code == 200