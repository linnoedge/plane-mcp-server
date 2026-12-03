"""Lossless bounded project filtering, including pagination/error boundaries."""

import asyncio

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from plane_mcp.tools import projects


def scan(fetch, **overrides):
    args = dict(
        query=None,
        identifier=None,
        is_member=None,
        archived=None,
        lead_id=None,
        member_id=None,
        limit=1,
        max_pages=2,
        per_page=3,
    )
    args.update(overrides)
    return projects._filter_projects_from_pages(fetch_page=fetch, **args)


def test_consume_every_record_within_final_page():
    page = {"results": [{"id": str(i)} for i in range(3)], "total_count": 3, "next_page_results": False}
    cursor = None
    ids = []
    for _ in range(3):
        result = scan(lambda c: page, start_cursor=cursor)
        ids.extend(row["id"] for row in result["results"])
        cursor = result["next_cursor"]
        assert result["total_scanned"] == 3
    assert ids == ["0", "1", "2"]
    assert not result["has_more"] and cursor == ""


def test_exact_page_boundary_advances_without_refetch():
    calls = []
    pages = {
        None: {"results": [{"id": "one"}], "next_page_results": True, "next_cursor": "next"},
        "next": {"results": [{"id": "two"}], "next_page_results": False},
    }

    def fetch(c):
        calls.append(c)
        return pages[c]

    first = scan(fetch, order_by="name", workspace_identity="ws")
    assert first["next_cursor"].startswith("pmcp1:")
    second = scan(fetch, start_cursor=first["next_cursor"], order_by="name", workspace_identity="ws")
    assert calls == [None, "next"]
    assert second["results"] == [{"id": "two"}]
    for change in ({"order_by": "-name"}, {"workspace_identity": "other"}, {"per_page": 2}, {"query": "x"}):
        args = dict(order_by="name", workspace_identity="ws") | change
        with pytest.raises(ValueError, match="continuation"):
            scan(fetch, start_cursor=first["next_cursor"], **args)
    assert len(calls) == 2  # reject before fetching


def test_no_matches_on_scan_boundary_has_continuation():
    pages = {
        None: {"results": [{"name": "no"}], "next_page_results": True, "next_cursor": "next"},
        "next": {"results": [{"name": "match"}], "next_page_results": False},
    }
    first = scan(pages.__getitem__, query="match", max_pages=1)
    assert first["results"] == [] and first["has_more"]
    second = scan(pages.__getitem__, query="match", max_pages=1, start_cursor=first["next_cursor"])
    assert second["results"] == [{"name": "match"}]
    assert not second["has_more"]


@pytest.mark.parametrize(
    "page, message",
    [
        ({"results": [], "next_page_results": True, "next_cursor": "c"}, "no progress"),
        ({"results": [{"id": "1"}], "next_page_results": True}, "without a cursor"),
        ({"results": [{"id": "1"}], "next_page_results": True, "next_cursor": {}}, "without a cursor"),
    ],
)
def test_malformed_continuation_never_claims_complete(page, message):
    with pytest.raises(ValueError, match=message):
        scan(lambda c: page)


def test_repeated_cursor_cycle_detected():
    pages = {
        None: {"results": [{"name": "no"}], "next_page_results": True, "next_cursor": "a"},
        "a": {"results": [{"name": "no"}], "next_page_results": True, "next_cursor": "b"},
        "b": {"results": [{"name": "no"}], "next_page_results": True, "next_cursor": "a"},
    }
    with pytest.raises(ValueError, match="repeated"):
        scan(pages.__getitem__, query="never", max_pages=5)


def test_empty_member_list_and_null_lead_are_valid_nonmatches():
    page = {"results": [{"project_lead": None, "members": []}], "next_page_results": False}
    assert scan(lambda c: page, lead_id="user")["results"] == []
    assert scan(lambda c: page, member_id="user")["results"] == []
    for _field, args in (
        ("project_lead", {"lead_id": "u"}),
        ("is_member", {"is_member": False}),
        ("members", {"member_id": "u"}),
    ):
        with pytest.raises(ValueError, match="unsupported"):
            scan(lambda c: {"results": [{}]}, **args)


def test_full_404_is_not_retried_and_lite_fallback_is_one_logical_page(monkeypatch):
    from types import SimpleNamespace

    from plane.errors.errors import HttpError

    calls = []

    def get(path, params):
        calls.append(path)
        if path.endswith("projects-lite"):
            raise HttpError("No lite endpoint", status_code=404)
        return {"results": [{"id": "p1"}], "next_page_results": False}

    fake = SimpleNamespace(projects=SimpleNamespace(_get=get))
    monkeypatch.setattr(projects, "get_plane_client_context", lambda: (fake, "ws"))

    async def scenario():
        mcp = FastMCP("project-errors")
        projects.register_project_tools(mcp)
        async with Client(mcp) as client:
            definition = next(t for t in await client.list_tools() if t.name == "filter_projects")
            contract = definition.description + str(definition.inputSchema)
            assert "2*max_pages" in contract
            assert "logical" in contract
            assert "clamped to 1-100" in contract
            result = await client.call_tool("filter_projects", {"max_pages": 1})
            assert result.structured_content["pages_scanned"] == 1
            assert calls == ["ws/projects-lite", "ws/projects"]
            calls.clear()

            def fail(path, params):
                calls.append(path)
                raise HttpError("No full endpoint", status_code=404)

            fake.projects._get = fail
            with pytest.raises(ToolError):
                await client.call_tool("filter_projects", {"is_member": True, "max_pages": 1})
            assert calls == ["ws/projects"]

    asyncio.run(scenario())


def test_real_mcp_archive_selection_and_continuation_contract(monkeypatch):
    class API:
        def __init__(self):
            self.params = []

        def _get(self, path, params):
            assert path == "ws/projects-lite"
            self.params.append(params)
            rows = [{"id": "active", "archived_at": None}, {"id": "old", "archived_at": "2026-01-01T00:00:00Z"}]
            return {"results": rows, "total_count": 2, "next_page_results": False}

    api = API()
    from types import SimpleNamespace

    monkeypatch.setattr(projects, "get_plane_client_context", lambda: (SimpleNamespace(projects=api), "ws"))

    async def scenario():
        mcp = FastMCP("project-tests")
        projects.register_project_tools(mcp)
        async with Client(mcp) as client:
            tool = next(t for t in await client.list_tools() if t.name == "filter_projects")
            for text in (
                "archived",
                "null includes both",
                "order_by",
                "workspace",
                "max_pages",
                "Offset scans",
                "empty",
                "total_available",
                "revisited",
            ):
                assert text in tool.description + str(tool.inputSchema)
            schema = tool.inputSchema["properties"]
            assert schema["max_pages"]["maximum"] == 100
            assert schema["max_pages"]["default"] == 10
            assert schema["per_page"]["minimum"] == 1
            assert {s["type"] for s in schema["archived"]["anyOf"]} == {"boolean", "null"}
            for archived, expected in ((None, ["active", "old"]), (True, ["old"]), (False, ["active"])):
                result = await client.call_tool("filter_projects", {"archived": archived})
                assert [r["id"] for r in result.structured_content["results"]] == expected
                assert api.params[-1]["include_archived"] == (archived is not False)
            first = await client.call_tool("filter_projects", {"limit": 1, "order_by": "name"})
            cursor = first.structured_content["next_cursor"]
            second = await client.call_tool("filter_projects", {"limit": 1, "order_by": "name", "cursor": cursor})
            assert second.structured_content["results"][0]["id"] == "old"
            with pytest.raises(ToolError):
                await client.call_tool("filter_projects", {"order_by": "-name", "cursor": cursor})

    asyncio.run(scenario())
