"""MCP discovery and realistic mocked project-tool regression tests."""

import asyncio

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from plane.errors.errors import HttpError

from plane_mcp.tools import projects as project_tools


class FakeProjects:
    def __init__(self, lite, full=None, lite_error=None):
        self.lite = lite
        self.full = full if full is not None else lite
        self.lite_error = lite_error
        self.calls = []

    def list_lite(self, **kwargs):
        self.calls.append(("lite", kwargs))
        if self.lite_error:
            raise self.lite_error
        return self.lite

    def list(self, **kwargs):
        self.calls.append(("full", kwargs))
        return self.full

    def _get(self, endpoint, params=None):
        kind = "full" if endpoint.endswith("/projects") else "lite"
        self.calls.append((kind, {"endpoint": endpoint, "params": params}))
        if kind == "lite" and self.lite_error:
            raise self.lite_error
        return self.full if kind == "full" else self.lite


class FakeClient:
    def __init__(self, projects):
        self.projects = projects


def run_tool(fake, name, args):
    original = project_tools.get_plane_client_context
    project_tools.get_plane_client_context = lambda: (fake, "ws")
    try:

        async def invoke():
            mcp = FastMCP("projects")
            project_tools.register_project_tools(mcp)
            async with Client(mcp) as client:
                return await client.call_tool(name, args)

        return asyncio.run(invoke())
    finally:
        project_tools.get_plane_client_context = original


def test_tools_list_exposes_project_contract_and_realistic_mock_call():
    async def inspect_and_call():
        mcp = FastMCP("projects")
        project_tools.register_project_tools(mcp)
        async with Client(mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
            listing = tools["list_projects"]
            schema = listing.inputSchema
            assert "safe default of 50" in listing.description
            assert schema["properties"]["per_page"]["anyOf"]
            assert "per_page" in schema["properties"]
            assert {item.get("type") for item in schema["properties"]["per_page"]["anyOf"]} == {"integer", "null"}
            filtering = tools["filter_projects"]
            assert "opaque" in filtering.description
            assert "client-side" in filtering.description
            assert filtering.inputSchema["properties"]["max_pages"]["default"] == 10
            return await client.call_tool("list_projects", {"per_page": None})

    fake = FakeClient(
        FakeProjects(
            {
                "results": [],
                "next_cursor": "",
                "prev_cursor": "",
                "prev_page_results": False,
                "next_page_results": False,
                "total_count": 0,
                "count": 0,
                "total_pages": 0,
                "total_results": 0,
            }
        )
    )
    original = project_tools.get_plane_client_context
    project_tools.get_plane_client_context = lambda: (fake, "ws")
    try:
        result = asyncio.run(inspect_and_call())
    finally:
        project_tools.get_plane_client_context = original
    assert result.structured_content["results"] == []
    assert fake.projects.calls[0][1]["params"].per_page == 50


def test_list_fallback_only_404_and_full_filter_preserves_raw_fields():
    lite = {"results": [{"id": "p", "name": "P", "identifier": "P"}]}
    full = {
        "results": [
            {
                "id": "p",
                "name": "P",
                "identifier": "P",
                "is_member": True,
                "project_lead": "lead",
                "members": [{"id": "member"}],
            }
        ]
    }
    fake = FakeClient(FakeProjects(lite, full=full, lite_error=HttpError("missing", status_code=404)))
    result = run_tool(fake, "filter_projects", {"is_member": True, "lead_id": "lead", "member_id": "member"})
    assert result.structured_content["results"][0]["is_member"] is True
    assert [call[0] for call in fake.projects.calls] == ["full"]

    forbidden = FakeClient(FakeProjects(lite, lite_error=HttpError("forbidden", status_code=403)))
    with pytest.raises(ToolError):
        run_tool(forbidden, "list_projects", {})


def test_list_404_retries_full_endpoint_once():
    from types import SimpleNamespace

    from plane.models.projects import PaginatedProjectLiteResponse

    payload = {
        "results": [],
        "next_cursor": "",
        "prev_cursor": "",
        "next_page_results": False,
        "prev_page_results": False,
        "total_count": 0,
        "count": 0,
        "total_pages": 0,
        "total_results": 0,
    }
    fake = FakeClient(
        FakeProjects(
            PaginatedProjectLiteResponse.model_validate(payload),
            full=SimpleNamespace(model_dump=lambda: payload),
            lite_error=HttpError("missing", status_code=404),
        )
    )
    result = run_tool(fake, "list_projects", {})
    assert result.structured_content["results"] == []
    assert [call[0] for call in fake.projects.calls] == ["lite", "full"]


def test_missing_membership_metadata_is_explicit_error():
    fake = FakeClient(FakeProjects({"results": [{"id": "p", "name": "P", "identifier": "P"}]}))
    with pytest.raises(ToolError, match="membership metadata"):
        run_tool(fake, "filter_projects", {"is_member": False})
    with pytest.raises(ToolError):
        run_tool(fake, "filter_projects", {"member_id": "member"})


def test_invalid_per_page_is_rejected_by_exposed_schema():
    async def inspect():
        mcp = FastMCP("projects")
        project_tools.register_project_tools(mcp)
        async with Client(mcp) as client:
            schema = {t.name: t for t in await client.list_tools()}["list_projects"].inputSchema
            page_schema = next(
                item for item in schema["properties"]["per_page"]["anyOf"] if item.get("type") == "integer"
            )
            assert page_schema["minimum"] == 1
            assert page_schema["maximum"] == 100

    asyncio.run(inspect())
