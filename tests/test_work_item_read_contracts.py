"""Agent-facing read-tool contracts and bounded count behavior."""

import asyncio
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

import plane_mcp.tools.work_items as module
from plane_mcp.tools.work_items import register_work_item_tools


def make_mcp():
    mcp = FastMCP("contracts")
    register_work_item_tools(mcp)
    return mcp


def test_tools_list_exposes_defaults_schema_and_docs():
    async def inspect():
        async with Client(make_mcp()) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    tools = asyncio.run(inspect())
    listing = tools["list_work_items"]
    schema = listing.inputSchema
    assert "defaults to 50" in schema["properties"]["per_page"]["description"]
    assert schema["properties"]["per_page"]["default"] == 50
    per_page_schema = schema["properties"]["per_page"]
    numeric_schema = next(item for item in per_page_schema["anyOf"] if item.get("type") == "integer")
    assert numeric_schema["minimum"] == 1
    assert numeric_schema["maximum"] == 100
    assert schema["properties"]["fields"]["anyOf"]
    assert "sparse fieldset by default" in schema["properties"]["fields"]["description"]
    assert "project" in schema["properties"]["fields"]["default"].split(",")
    assert "CE v1.3.1/v1.4.2" in listing.description
    assert "No cross-project scan" in listing.description
    assert {s["type"] for s in schema["properties"]["fields"]["anyOf"]} == {"string", "null"}

    count = tools["count_work_items"]
    assert "max_pages" in count.inputSchema["properties"]
    assert count.inputSchema["properties"]["max_pages"]["default"] == 20
    assert count.inputSchema["properties"]["max_pages"]["minimum"] == 1
    assert count.inputSchema["properties"]["max_pages"]["maximum"] == 100
    contract = count.description + str(count.inputSchema)
    assert "grouped_count_incomplete" in contract
    for text in ("duplicate/missing", "reason", "snapshot-isolated", "no automatic retries"):
        assert text in contract


def test_realistic_mcp_call_uses_safe_default_fields(monkeypatch):
    calls = []

    class WorkItems:
        def _get(self, path, params):
            calls.append((path, params))
            return {"results": [{"id": "i1"}], "total_count": 1}

    monkeypatch.setattr(module, "get_plane_client_context", lambda: (SimpleNamespace(work_items=WorkItems()), "ws"))

    async def call():
        async with Client(make_mcp()) as client:
            return await client.call_tool("list_work_items", {"project_id": "p1", "per_page": None})

    result = asyncio.run(call())
    assert result.data["results"] == [{"id": "i1"}]
    assert calls[0][1]["per_page"] == 50
    assert calls[0][1]["fields"] == module._DEFAULT_WORK_ITEM_FIELDS


@pytest.mark.parametrize(
    "pages,reason",
    [
        (
            [
                {
                    "results": [{"id": "one", "priority": "high"}],
                    "total_count": 2,
                    "next_page_results": True,
                    "next_cursor": "c",
                },
                {"results": [{"id": "one", "priority": "high"}], "total_count": 2, "next_page_results": False},
            ],
            "duplicate_work_item_id",
        ),
        ([{"results": [{"priority": "high"}], "total_count": 1, "next_page_results": False}], "missing_work_item_id"),
        ([{"results": [{"id": "one"}], "total_count": 1, "next_page_results": True}], "missing_continuation_cursor"),
    ],
)
def test_mcp_count_refuses_duplicate_or_malformed_pages(monkeypatch, pages, reason):
    remaining = iter(pages)
    fake = SimpleNamespace(work_items=SimpleNamespace(_get=lambda path, params: next(remaining)))
    monkeypatch.setattr(module, "get_plane_client_context", lambda: (fake, "ws"))

    async def call():
        async with Client(make_mcp()) as client:
            return await client.call_tool("count_work_items", {"project_id": "p", "group_by": "priority"})

    result = asyncio.run(call()).structured_content
    assert result["error"] == "grouped_count_incomplete"
    assert result["reason"] == reason
    assert "grouped_counts" not in result


def test_explicit_null_or_empty_fields_are_full_payload_opt_in(monkeypatch):
    seen = []

    class WorkItems:
        def _get(self, path, params):
            seen.append(params)
            return {"results": []}

    monkeypatch.setattr(module, "get_plane_client_context", lambda: (SimpleNamespace(work_items=WorkItems()), "ws"))

    async def call(value):
        async with Client(make_mcp()) as client:
            return await client.call_tool("list_work_items", {"project_id": "p", "fields": value})

    asyncio.run(call(None))
    asyncio.run(call(""))
    assert seen[0]["fields"] == ""
    assert seen[1]["fields"] == ""


@pytest.mark.parametrize(
    "arguments",
    [
        {"project_id": "p", "per_page": 0},
        {"project_id": "p", "per_page": 101},
        {"project_id": "p", "fields": 12},
    ],
)
def test_invalid_list_arguments_are_rejected_before_network(arguments, monkeypatch):
    monkeypatch.setattr(module, "get_plane_client_context", lambda: pytest.fail("network must not run"))

    async def call():
        async with Client(make_mcp()) as client:
            return await client.call_tool("list_work_items", arguments)

    with pytest.raises(ToolError):
        asyncio.run(call())


def test_ungrouped_count_is_one_request_and_uses_backend_total(monkeypatch):
    calls = []

    class WorkItems:
        def _get(self, path, params):
            calls.append(params)
            return {"results": [], "total_count": 37}

    monkeypatch.setattr(module, "get_plane_client_context", lambda: (SimpleNamespace(work_items=WorkItems()), "ws"))
    registry = SimpleNamespace(tools={})

    def tool():
        return lambda fn: registry.tools.setdefault(fn.__name__, fn) or fn

    registry.tool = tool
    register_work_item_tools(registry)
    assert registry.tools["count_work_items"](project_id="p") == {
        "grouped_by": None,
        "sub_grouped_by": None,
        "total_count": 37,
        "grouped_counts": {},
    }
    assert calls == [{"per_page": 1, "fields": "id"}]


def test_grouped_scan_success_and_incomplete_progress_cases(monkeypatch):
    def run(responses, **kwargs):
        class WorkItems:
            def __init__(self):
                self.i = 0

            def _get(self, path, params):
                response = responses[min(self.i, len(responses) - 1)]
                self.i += 1
                return response

        monkeypatch.setattr(module, "get_plane_client_context", lambda: (SimpleNamespace(work_items=WorkItems()), "ws"))
        registry = SimpleNamespace(tools={})
        registry.tool = lambda: lambda fn: registry.tools.setdefault(fn.__name__, fn) or fn
        register_work_item_tools(registry)
        return registry.tools["count_work_items"](project_id="p", group_by="priority", **kwargs)

    assert run([{"results": [{"id": "i1", "priority": "high"}], "total_count": 1}])["total_count"] == 1
    for response, reason in [
        ({"results": [], "total_count": 2, "next_page_results": True, "next_cursor": "c"}, "empty_page_no_progress"),
        (
            {
                "results": [{"id": "i1", "priority": "high"}],
                "total_count": 2,
                "next_page_results": True,
                "next_cursor": "c",
            },
            "repeated_cursor",
        ),
        ({"results": [{"id": "i1", "priority": "high"}], "total_count": "2"}, "invalid_total_count"),
    ]:
        result = run([response, response], max_pages=2)
        assert result["count_incomplete"] is True
        assert result["reason"] == reason
        assert "retry the entire" in result["hint"].lower()


def test_grouped_scan_rejects_changed_total_and_subgroup_without_group(monkeypatch):
    registry = SimpleNamespace(tools={})
    registry.tool = lambda: lambda fn: registry.tools.setdefault(fn.__name__, fn) or fn
    register_work_item_tools(registry)
    with pytest.raises(ValueError, match="requires group_by"):
        registry.tools["count_work_items"](project_id="p", sub_group_by="priority")

    class WorkItems:
        i = 0

        def _get(self, path, params):
            self.i += 1
            return {
                "results": [{"id": "i1", "priority": "high"}],
                "total_count": self.i,
                "next_page_results": True,
                "next_cursor": str(self.i),
            }

    monkeypatch.setattr(module, "get_plane_client_context", lambda: (SimpleNamespace(work_items=WorkItems()), "ws"))
    result = registry.tools["count_work_items"](project_id="p", group_by="priority")
    assert result["count_incomplete"] is True
    assert result["reason"] == "total_count_changed"
