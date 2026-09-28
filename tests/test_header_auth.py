"""API-key validation must stay isolated, bounded and revocation-safe by default."""

import asyncio
from unittest.mock import patch

import httpx
import pytest

from plane_mcp.auth import plane_header_auth_provider as auth


def run(coro):
    return asyncio.run(coro)


def make_provider(handler, ttl=0):
    provider = auth.PlaneHeaderAuthProvider(cache_ttl_seconds=ttl)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


def test_no_cache_by_default_and_pool_reused(monkeypatch):
    monkeypatch.setenv("PLANE_BASE_URL", "https://plane.example")
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200 if len(seen) == 1 else 401)

    async def scenario():
        provider = make_provider(handler)
        transport = provider._client
        assert await provider._validate_api_key("key", "ws")
        assert not await provider._validate_api_key("key", "ws")
        assert provider._client is transport
        assert not provider._validated
        await provider.aclose()
        assert transport.is_closed
        assert provider._client is None

    run(scenario())
    assert len(seen) == 2
    assert all(r.url == "https://plane.example/api/v1/users/me/" for r in seen)
    assert all(r.headers["x-api-key"] == "key" for r in seen)


def test_upstream_session_cookie_never_crosses_api_keys(monkeypatch):
    monkeypatch.setenv("PLANE_BASE_URL", "https://plane.example")
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    cookies = []

    def handler(request):
        cookies.append(request.headers.get("Cookie"))
        if request.headers["x-api-key"] == "valid":
            return httpx.Response(200, headers={"Set-Cookie": "sessionid=privileged; Path=/"})
        return httpx.Response(200 if request.headers.get("Cookie") else 401)

    async def scenario():
        provider = make_provider(handler)
        assert await provider._validate_api_key("valid", "one")
        assert not await provider._validate_api_key("invalid", "two")
        await provider.aclose()

    run(scenario())
    assert cookies == ["", ""]


@pytest.mark.parametrize("token", ["non-ascii-ÿ", "has space", "has\nnewline", "has\x00null", "\x7f", ""])
def test_malformed_key_fails_closed_before_transport(token):
    def handler(request):
        pytest.fail("Malformed credentials must not reach upstream")

    async def scenario():
        provider = make_provider(handler)
        assert not await provider._validate_api_key(token)
        await provider.aclose()

    run(scenario())


def test_cancellation_waits_for_httpx_transport_close():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        class Transport(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                return httpx.Response(200)

            async def aclose(self):
                started.set()
                await release.wait()
                finished.set()

        provider = auth.PlaneHeaderAuthProvider()
        provider._client = httpx.AsyncClient(transport=Transport())
        task = asyncio.create_task(provider.aclose())
        await started.wait()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert provider._client is None
        assert provider._closing_task is None
        await provider.aclose()

    run(scenario())


def test_positive_ttl_isolated_by_workspace_key_and_origin(monkeypatch):
    monkeypatch.setenv("PLANE_BASE_URL", "https://one.example")
    monkeypatch.delenv("PLANE_INTERNAL_BASE_URL", raising=False)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200)

    async def scenario():
        provider = make_provider(handler, ttl=10)
        with patch.object(auth.time, "monotonic", return_value=100):
            assert await provider._validate_api_key("credential-secret", "ws")
            assert await provider._validate_api_key("credential-secret", "ws")
            assert len(seen) == 1
            assert await provider._validate_api_key("credential-secret", "other-ws")
            assert await provider._validate_api_key("another-key", "ws")
            monkeypatch.setenv("PLANE_BASE_URL", "https://two.example")
            assert await provider._validate_api_key("credential-secret", "ws")
            assert len(seen) == 4
            assert "credential-secret" not in repr(provider._validated)
        with patch.object(auth.time, "monotonic", return_value=110):
            assert await provider._validate_api_key("credential-secret", "ws")
            assert len(seen) == 5
            assert len(provider._validated) == 1
        await provider.aclose()
        assert not provider._validated

    run(scenario())


@pytest.mark.parametrize("status", [301, 302, 401, 403, 429, 500])
def test_failures_and_redirects_not_cached(status):
    count = []

    def handler(request):
        count.append(request)
        return httpx.Response(status, headers={"Location": "https://other.example"})

    async def scenario():
        provider = make_provider(handler, ttl=10)
        assert not await provider._validate_api_key("secret")
        assert not await provider._validate_api_key("secret")
        assert not provider._validated
        await provider.aclose()

    run(scenario())
    assert len(count) == 2


def test_network_error_fails_closed_without_logging_secret(caplog):
    def handler(request):
        raise httpx.ConnectError("secret-value-in-error", request=request)

    async def scenario():
        provider = make_provider(handler, ttl=10)
        assert not await provider._validate_api_key("secret-value-in-error")
        await provider.aclose()

    run(scenario())
    assert "secret-value-in-error" not in caplog.text


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(auth, "MAX_VALIDATION_CACHE_ENTRIES", 2)

    async def scenario():
        provider = make_provider(lambda request: httpx.Response(200), ttl=10)
        for key in ("one", "two", "three"):
            assert await provider._validate_api_key(key)
        assert len(provider._validated) == 2
        await provider.aclose()

    run(scenario())


@pytest.mark.parametrize("ttl", [-1, 61, float("nan"), float("inf")])
def test_invalid_cache_ttl_rejected(ttl):
    with pytest.raises(ValueError, match="between 0 and 60"):
        auth.PlaneHeaderAuthProvider(cache_ttl_seconds=ttl)


def test_verify_requires_workspace_and_preserves_auth_claims(monkeypatch):
    from fastmcp.server import dependencies

    count = []

    def handler(request):
        count.append(request)
        return httpx.Response(200)

    async def scenario():
        provider = make_provider(handler)
        monkeypatch.setattr(dependencies, "get_http_headers", lambda: {})
        assert await provider.verify_token("key") is None
        assert not count
        monkeypatch.setattr(dependencies, "get_http_headers", lambda: {"x-workspace-slug": "ws"})
        assert await provider.verify_token("") is None
        token = await provider.verify_token("key")
        assert token.claims == {"auth_method": "api_key_header", "workspace_slug": "ws"}
        assert token.token == "key"
        await provider.aclose()

    run(scenario())
