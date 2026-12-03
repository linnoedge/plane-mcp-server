"""Tests for tool registration."""

import asyncio

import pytest
from fastmcp import Client

from plane_mcp.server import get_stdio_mcp
from tests.test_integration import EXPECTED_TOOLS


async def _list_tool_names() -> set[str]:
    async with Client(get_stdio_mcp()) as client:
        tools = await client.list_tools()
    return {tool.name for tool in tools}


def test_expected_tools_registered(monkeypatch):
    monkeypatch.setenv("PLANE_API_KEY", "test-api-key")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "test-workspace")

    tool_names = asyncio.run(_list_tool_names())
    assert tool_names == set(EXPECTED_TOOLS)


async def _tools():
    async with Client(get_stdio_mcp()) as client:
        return await client.list_tools()


@pytest.mark.parametrize("groups", ["core", "core,report", "all,core"])
def test_toolsets(monkeypatch, groups):
    monkeypatch.setenv("PLANE_MCP_TOOLSETS", groups)
    tools = asyncio.run(_tools())
    names = {t.name for t in tools}
    assert "filter_work_items" in names and "get_me" in names
    if "all" in groups:
        assert names == set(EXPECTED_TOOLS)
    else:
        assert "list_work_item_activities" not in names
        assert ("collect_weekly_report_bundle" in names) == ("report" in groups)
        assert len(names) == (31 if "report" in groups else 30)


def test_unknown_toolset(monkeypatch):
    monkeypatch.setenv("PLANE_MCP_TOOLSETS", "all,typo")
    with pytest.raises(ValueError, match="Valid names: all, core, activities, collab, planning, report"):
        get_stdio_mcp()


def test_read_only_and_annotations(monkeypatch):
    monkeypatch.setenv("PLANE_MCP_READ_ONLY", "false")
    tools = asyncio.run(_tools())
    writes = ("create_", "update_", "delete_", "manage_", "upload_")
    for tool in tools:
        assert tool.annotations.readOnlyHint == (not tool.name.startswith(writes))
        assert tool.annotations.destructiveHint == (
            tool.name.startswith("delete_") or tool.name == "manage_project_archive"
        )
        if tool.annotations.readOnlyHint:
            assert tool.annotations.idempotentHint
    monkeypatch.setenv("PLANE_MCP_READ_ONLY", "true")
    readonly = asyncio.run(_tools())
    assert {t.name for t in readonly} == {t.name for t in tools if not t.name.startswith(writes)}

    async def rejected():
        async with Client(get_stdio_mcp()) as client:
            with pytest.raises(Exception, match="Unknown tool|not found"):
                await client.call_tool("delete_work_item", {"project_id": "p", "work_item_id": "i"})

    asyncio.run(rejected())
