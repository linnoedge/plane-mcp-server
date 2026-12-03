"""Offline tests for compact discovery and selective HTTP startup."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client
from starlette.testclient import TestClient

from plane_mcp import server
from plane_mcp.discovery import CompactToolSchemas
from plane_mcp.tools import work_items


async def _catalogue(mcp):
    async with Client(mcp) as client:
        return {t.name: t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in await client.list_tools()}


def test_compact_catalogue_preserves_discovery_contract_and_can_opt_out(monkeypatch):
    monkeypatch.setenv("PLANE_MCP_COMPACT_SCHEMAS", "false")
    full = asyncio.run(_catalogue(server.get_stdio_mcp()))
    monkeypatch.delenv("PLANE_MCP_COMPACT_SCHEMAS", raising=False)
    compact = asyncio.run(_catalogue(server.get_stdio_mcp()))
    assert len(compact) == len(full) == 56
    assert any("outputSchema" in tool for tool in full.values())
    assert compact.keys() == full.keys()
    assert compact["list_work_items"]["inputSchema"] != full["list_work_items"]["inputSchema"]
    assert any("outputSchema" in tool for tool in compact.values()) is False

    def assert_no_nullable_null_defaults(node):
        if isinstance(node, dict):
            for prop in node.get("properties", {}).values():
                assert not (
                    prop.get("default", object()) is None
                    and any(isinstance(v, dict) and v.get("type") == "null" for v in prop.get("anyOf", []))
                )
            for value in node.values():
                assert_no_nullable_null_defaults(value)
        elif isinstance(node, list):
            for value in node:
                assert_no_nullable_null_defaults(value)

    for tool in compact.values():
        assert_no_nullable_null_defaults(tool["inputSchema"])

    def size(data):
        return len(json.dumps({"tools": list(data.values())}, separators=(",", ":")).encode())

    assert size(compact) < size(full) * 0.5
    assert size(compact) < 80_000


def test_compact_schema_keeps_explicit_none_call_working(monkeypatch):
    def get_page(path, params):
        return {"results": [], "total_count": 0, "count": 0}

    fake = SimpleNamespace(work_items=SimpleNamespace(_get=get_page))
    monkeypatch.setattr(work_items, "get_plane_client_context", lambda: (fake, "ws"))

    async def call():
        async with Client(server.get_stdio_mcp()) as client:
            return await client.call_tool("list_work_items", {"project_id": None})

    result = asyncio.run(call())
    assert result.structured_content["results"] == []


def test_compaction_preserves_structured_tool_call_result(monkeypatch):
    def get_page(path, params):
        assert params["per_page"] == 1
        return {"results": [{"id": "item-1", "name": "Example"}], "total_count": 1, "count": 1}

    fake = SimpleNamespace(work_items=SimpleNamespace(_get=get_page))
    monkeypatch.setattr(work_items, "get_plane_client_context", lambda: (fake, "ws"))

    async def call(compact):
        monkeypatch.setenv("PLANE_MCP_COMPACT_SCHEMAS", "false")
        mcp = server.get_stdio_mcp()
        if compact:
            mcp.add_transform(CompactToolSchemas())
        async with Client(mcp) as client:
            result = await client.call_tool("list_work_items", {"project_id": "p1", "per_page": 1})
            return result.structured_content

    assert asyncio.run(call(False)) == asyncio.run(call(True))


def test_payload_logging_opt_in(monkeypatch):
    instances = []

    def capture(**kwargs):
        instances.append(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(server, "PlaneLoggingMiddleware", capture)
    monkeypatch.setattr(server, "register_tools", lambda mcp: None)
    mcp = SimpleNamespace(add_middleware=lambda obj: None, add_transform=lambda obj: None)
    monkeypatch.delenv("LOG_PAYLOADS", raising=False)
    server._configure_mcp(mcp)
    monkeypatch.setenv("LOG_PAYLOADS", "true")
    server._configure_mcp(mcp)
    assert instances == [{"include_payloads": False}, {"include_payloads": True}]


def test_stdio_factory_does_not_import_oauth_or_redis():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PLANE_", "AWS_", "REDIS_"))}
    env["FASTMCP_CHECK_FOR_UPDATES"] = "off"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, socket; "
                "exec('def blocked(*a, **k): raise RuntimeError(\"Network disabled\")'); "
                "socket.socket.connect = blocked; socket.socket.connect_ex = blocked; "
                "from plane_mcp.server import get_stdio_mcp; get_stdio_mcp(); "
                "assert 'plane_mcp.auth.plane_oauth_provider' not in sys.modules; "
                "assert 'plane_mcp.storage' not in sys.modules"
            ),
        ],
        cwd=Path(__file__).parents[1],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_api_key_http_initializes_only_one_server_and_closes_provider(monkeypatch):
    from plane_mcp import __main__ as entry

    monkeypatch.setenv("PLANE_MCP_HTTP_AUTH", "api-key")
    monkeypatch.delenv("PLANE_MCP_ENABLE_SSE", raising=False)
    monkeypatch.delenv("PLANE_MCP_AUTH_CACHE_TTL_SECONDS", raising=False)
    monkeypatch.setenv("MCP_PATH_PREFIX", "/plane/")
    monkeypatch.setattr(entry, "get_oauth_mcp", lambda *a: pytest.fail("OAuth must not be loaded"))
    header = server.get_header_mcp()
    closed = AsyncMock()
    header.auth.aclose = closed
    monkeypatch.setattr(entry, "get_header_mcp", lambda: header)
    cleanup = []
    monkeypatch.setattr(entry, "close_plane_clients", lambda: cleanup.append(True))
    app = entry.build_http_app()
    assert [route.path for route in app.routes] == ["/plane/http/api-key"]
    with TestClient(app) as client:
        response = client.post("/plane/http/api-key/mcp", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert response.status_code == 401
    closed.assert_awaited_once()
    assert cleanup == [True]


@pytest.mark.parametrize(
    "mode, expected_oauth_paths, expected_header",
    [
        ("all", ["/plane/http", "/plane"], 1),
        ("oauth", ["/plane/http"], 0),
        ("api-key", [], 1),
    ],
)
def test_transport_selection_preserves_legacy_defaults(monkeypatch, mode, expected_oauth_paths, expected_header):
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette

    from plane_mcp import __main__ as entry

    monkeypatch.setenv("PLANE_MCP_HTTP_AUTH", mode)
    monkeypatch.setenv("MCP_PATH_PREFIX", "/plane")
    monkeypatch.delenv("PLANE_MCP_ENABLE_SSE", raising=False)
    oauth_paths, headers, started, stopped, http_options = [], [], [], [], []

    class FakeMCP:
        def __init__(self, name):
            self.name = name
            self.auth = SimpleNamespace(get_well_known_routes=lambda **kwargs: [], aclose=AsyncMock())

        def http_app(self, **kwargs):
            http_options.append(kwargs)

            @asynccontextmanager
            async def lifespan(app):
                started.append(self.name)
                yield
                stopped.append(self.name)

            return SimpleNamespace(lifespan=lifespan)

    def oauth(path):
        oauth_paths.append(path)
        return FakeMCP(path)

    def header():
        mcp = FakeMCP("header")
        headers.append(mcp)
        return mcp

    monkeypatch.setattr(entry, "get_oauth_mcp", oauth)
    monkeypatch.setattr(entry, "get_header_mcp", header)
    monkeypatch.setattr(entry, "close_plane_clients", lambda: None)
    app = entry.build_http_app()
    assert isinstance(app, Starlette)
    assert oauth_paths == expected_oauth_paths
    assert len(headers) == expected_header

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            assert len(started) == len(expected_oauth_paths) + expected_header
            assert not stopped
        assert stopped == list(reversed(started))

    asyncio.run(run_lifespan())
    for mcp in headers:
        mcp.auth.aclose.assert_awaited_once()
    assert all(options == {"transport": "sse"} or options == {"stateless_http": True} for options in http_options)


def test_api_key_http_authenticated_mcp_call(monkeypatch):
    import httpx

    from plane_mcp import __main__ as entry

    monkeypatch.setenv("PLANE_MCP_HTTP_AUTH", "api-key")
    monkeypatch.delenv("PLANE_MCP_ENABLE_SSE", raising=False)
    monkeypatch.delenv("MCP_PATH_PREFIX", raising=False)
    monkeypatch.delenv("PLANE_MCP_AUTH_CACHE_TTL_SECONDS", raising=False)
    mcp = server.get_header_mcp()
    validated = []

    def validate(request):
        validated.append(request)
        assert request.headers["x-api-key"] == "offline-key"
        assert not request.headers.get("Cookie")
        return httpx.Response(200)

    mcp.auth._client = httpx.AsyncClient(transport=httpx.MockTransport(validate))
    monkeypatch.setattr(entry, "get_header_mcp", lambda: mcp)
    monkeypatch.setattr(
        work_items,
        "get_plane_client_context",
        lambda: (SimpleNamespace(work_items=SimpleNamespace(_get=lambda path, params: {"total_count": 7})), "ws"),
    )
    with TestClient(entry.build_http_app()) as client:
        response = client.post(
            "/http/api-key/mcp",
            headers={
                "Authorization": "Bearer offline-key",
                "X-Workspace-Slug": "ws",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "count_work_items", "arguments": {"project_id": "p"}},
            },
        )
        assert response.status_code == 200
        body = response.text
        payload = json.loads(
            next(line[6:] for line in body.splitlines() if line.startswith("data: "))
            if body.startswith("event:")
            else body
        )
        assert payload["result"]["structuredContent"]["total_count"] == 7
    assert len(validated) == 1
    assert mcp.auth._client is None


def test_malformed_http_bearer_returns_401_not_500(monkeypatch):
    from plane_mcp import __main__ as entry

    monkeypatch.setenv("PLANE_MCP_HTTP_AUTH", "api-key")
    monkeypatch.delenv("PLANE_MCP_ENABLE_SSE", raising=False)
    monkeypatch.delenv("MCP_PATH_PREFIX", raising=False)
    with TestClient(entry.build_http_app()) as client:
        response = client.post(
            "/http/api-key/mcp", headers={b"authorization": b"Bearer \xff", b"x-workspace-slug": b"ws"}
        )
        assert response.status_code == 401


@pytest.mark.parametrize("mode, sse", [("unknown", "false"), ("api-key", "true")])
def test_invalid_http_configuration_fails_before_constructing_auth(monkeypatch, mode, sse):
    from plane_mcp import __main__ as entry

    monkeypatch.setenv("PLANE_MCP_HTTP_AUTH", mode)
    monkeypatch.setenv("PLANE_MCP_ENABLE_SSE", sse)
    monkeypatch.setattr(entry, "get_oauth_mcp", lambda *a: pytest.fail("No auth construction expected"))
    monkeypatch.setattr(entry, "get_header_mcp", lambda: pytest.fail("No auth construction expected"))
    with pytest.raises(ValueError):
        entry.build_http_app()
