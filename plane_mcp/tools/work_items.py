"""Work item-related tools for Plane MCP Server."""

import os
import time
import uuid
from html import escape
from typing import Annotated, Any, Literal, get_args

from fastmcp import FastMCP
from plane.errors.errors import HttpError
from plane.models.enums import PriorityEnum
from plane.models.query_params import RetrieveQueryParams, WorkItemQueryParams
from plane.models.work_items import (
    CreateWorkItem,
    UpdateWorkItem,
    WorkItem,
    WorkItemSearch,
)
from pydantic import Field

from plane_mcp.client import get_plane_cache_scope, get_plane_client_context
from plane_mcp.work_item_cache import WorkItemCache, sync_work_items

_DEFAULT_WORK_ITEM_FIELDS = (
    "id,name,sequence_id,priority,project,state,assignees,labels,type_id,parent,"
    "created_at,updated_at,start_date,target_date,completed_at"
)


def _validate_page(value: int | None, name: str, default: int) -> int:
    value = default if value is None else value
    if isinstance(value, bool) or not 1 <= value <= 100:
        raise ValueError(f"{name} must be between 1 and 100")
    return value


def _resolve_description_html(description_html: str | None, description_stripped: str | None) -> str | None:
    """Resolve the description_html to persist.

    Plane recomputes description_stripped server-side from description_html on
    every save, so a stripped value sent on write is silently discarded. When the
    caller supplies only plain text, wrap it into minimal HTML so the description
    actually lands. description_html always wins when both are given.
    """
    if description_html is not None:
        return description_html
    if description_stripped is not None:
        return "<p>" + escape(description_stripped).replace("\n", "<br/>") + "</p>"
    return None


def _id_list(values: Any) -> list[str]:
    if not values:
        return []
    ids = []
    for value in values:
        if isinstance(value, str):
            ids.append(value)
        elif isinstance(value, dict):
            value_id = value.get("id")
            if value_id:
                ids.append(value_id)
        elif hasattr(value, "id") and value.id:
            ids.append(value.id)
    return ids


def _value_id(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("id")
    if hasattr(value, "id"):
        return value.id
    return None


def _work_item_scan_record(item: dict[str, Any]) -> dict[str, Any]:
    state = item.get("state")
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "sequence_id": item.get("sequence_id"),
        "priority": item.get("priority"),
        "state_id": _value_id(state),
        "state_group": state.get("group") if isinstance(state, dict) else None,
        "assignee_ids": _id_list(item.get("assignees")),
        "label_ids": _id_list(item.get("labels")),
    }


def _work_item_matches(
    item: dict[str, Any],
    priority: str | None,
    state_group: str | None,
    state_id: str | None,
    assignee_id: str | None,
    label_id: str | None,
) -> bool:
    if priority is not None and item.get("priority") != priority:
        return False
    if state_id is not None and item.get("state_id") != state_id:
        return False
    if state_group is not None and item.get("state_group") != state_group:
        return False
    if assignee_id is not None and assignee_id not in item.get("assignee_ids", []):
        return False
    if label_id is not None and label_id not in item.get("label_ids", []):
        return False
    return True


def _filter_items_from_pages(
    fetch_page: Any,
    priority: str | None,
    state_group: str | None,
    state_id: str | None,
    assignee_id: str | None,
    label_id: str | None,
    limit: int,
    max_pages: int,
    start_cursor: str | None = None,
) -> dict[str, Any]:
    results = []
    cursor = start_cursor
    pages_scanned = 0
    total_scanned = 0
    total_available = None
    next_cursor = ""
    has_more = False

    while pages_scanned < max_pages and len(results) < limit:
        page = fetch_page(cursor)
        pages_scanned += 1
        items = page.get("results") or []
        total_available = page.get("total_count", total_available)
        total_scanned += len(items)
        next_cursor = page.get("next_cursor") or ""
        has_more = bool(page.get("next_page_results"))

        for item in items:
            scan_record = _work_item_scan_record(item)
            if _work_item_matches(scan_record, priority, state_group, state_id, assignee_id, label_id):
                results.append(scan_record)
                if len(results) >= limit:
                    break

        if not has_more or not next_cursor:
            break
        cursor = next_cursor

    return {
        "results": results,
        "count": len(results),
        "total_scanned": total_scanned,
        "pages_scanned": pages_scanned,
        "total_available": total_available,
        "next_cursor": next_cursor if has_more else "",
        "has_more": has_more,
    }


def _work_item_list_payload(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        if "results" in response:
            results = response.get("results") or []
            total_count = response.get("total_count", len(results))
            count = response.get("count", len(results))
            return {
                "results": results,
                "total_count": total_count,
                "count": count,
                "next_cursor": response.get("next_cursor", ""),
                "prev_cursor": response.get("prev_cursor", ""),
                "next_page_results": response.get("next_page_results", False),
                "prev_page_results": response.get("prev_page_results", False),
                "shape_note": (
                    "assignees, labels, state, project, parent, type_id are UUIDs unless expanded by the Plane API."
                ),
            }
        return {
            "results": [response],
            "total_count": 1,
            "count": 1,
            "next_cursor": "",
            "prev_cursor": "",
            "next_page_results": False,
            "prev_page_results": False,
            "shape_note": (
                "assignees, labels, state, project, parent, type_id are UUIDs unless expanded by the Plane API."
            ),
        }
    results = [item.model_dump() if hasattr(item, "model_dump") else item for item in (response.results or [])]
    return {
        "results": results,
        "total_count": response.total_count,
        "count": response.count,
        "next_cursor": response.next_cursor,
        "prev_cursor": response.prev_cursor,
        "next_page_results": response.next_page_results,
        "prev_page_results": response.prev_page_results,
        "shape_note": (
            "assignees, labels, state, project, parent, type_id are UUIDs unless expanded by the Plane API."
        ),
    }


def _work_item_detail_payload(
    client: Any,
    workspace_slug: str,
    project_id: str,
    work_item_id: str,
    params: RetrieveQueryParams,
) -> dict[str, Any]:
    query_params = params.model_dump(exclude_none=True)
    return client.work_items._get(
        f"{workspace_slug}/projects/{project_id}/work-items/{work_item_id}",
        params=query_params,
    )


def _work_item_identifier_payload(
    client: Any,
    workspace_slug: str,
    project_identifier: str,
    sequence_id: int,
    params: RetrieveQueryParams,
) -> dict[str, Any]:
    query_params = params.model_dump(exclude_none=True)
    return client.work_items._get(
        f"{workspace_slug}/work-items/{project_identifier}-{sequence_id}",
        params=query_params,
    )


def _item_value(item: dict[str, Any], field: str) -> Any:
    aliases = {
        "project_id": "project",
        "state_id": "state",
        "type": "type_id",
        "assignees__id": "assignees",
        "labels__id": "labels",
        "issue_module__module_id": "module_ids",
        "cycle_id": "cycle_id",
        "milestone_id": "milestone_id",
    }
    value = item.get(aliases.get(field, field))
    if isinstance(value, dict):
        return value.get("id")
    if isinstance(value, list):
        return [entry.get("id") if isinstance(entry, dict) else entry for entry in value]
    return value


def _count_items(items: list[dict[str, Any]], group_by: str | None, sub_group_by: str | None) -> dict[str, Any]:
    if group_by is None:
        return {
            "grouped_by": None,
            "sub_grouped_by": None,
            "total_count": len(items),
            "grouped_counts": {},
        }
    grouped: dict[str, dict[str, Any]] = {}
    for item in items:
        actual = _item_value(item, group_by)
        keys = actual if isinstance(actual, list) else [actual]
        for raw_key in keys or [None]:
            key = str(raw_key or "None")
            entry = grouped.setdefault(key, {"count": 0})
            entry["count"] += 1
            if sub_group_by is not None:
                sub_actual = _item_value(item, sub_group_by)
                sub_keys = sub_actual if isinstance(sub_actual, list) else [sub_actual]
                sub_counts = entry.setdefault("sub_grouped_counts", {})
                for raw_sub_key in sub_keys or [None]:
                    sub_key = str(raw_sub_key or "None")
                    sub_counts[sub_key] = {"count": sub_counts.get(sub_key, {}).get("count", 0) + 1}
    return {
        "grouped_by": group_by,
        "sub_grouped_by": sub_group_by,
        "total_count": len(items),
        "grouped_counts": grouped,
    }


def _invalidate_project_cache(workspace_slug: str, project_id: str) -> None:
    """Cache failures must never turn a successful upstream write into an error."""
    try:
        server = os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so")
        WorkItemCache().invalidate_freshness(server, f"{workspace_slug}:{get_plane_cache_scope()}", project_id)
    except Exception:
        pass


def register_work_item_tools(mcp: FastMCP) -> None:
    """Register all work item-related tools with the MCP server."""

    @mcp.tool()
    def list_work_items(
        project_id: str | None = None,
        order_by: str | None = None,
        per_page: Annotated[int | None, Field(ge=1, le=100)] = 50,
        cursor: str | None = None,
        expand: str | None = None,
        fields: str | None = _DEFAULT_WORK_ITEM_FIELDS,
        external_id: str | None = None,
        external_source: str | None = None,
    ) -> dict[str, Any]:
        """
        Enumerate a native Plane page; use filter_work_items for client-side filters
        (self-host PQL/structured filtering is unreliable). No cross-project scan.
        Returns results,total_count,count,next_cursor,prev_cursor and page flags.
        Follow next_cursor with unchanged page size/order. CE v1.3.1/v1.4.2 may
        return 404 without project_id. Use retrieve_work_item for one full record.

        Args:
            project_id: Project UUID; omit only where workspace listing is supported.
            order_by: Upstream sort field; '-' means descending.
            per_page: Page size 1-100; defaults to 50, including null.
            cursor: Native next_cursor from previous page.
            expand: Comma-separated relations in fields (assignees,state,labels,parent); expanded values may be objects
                instead of UUIDs.
            fields: Server-side sparse fieldset by default; null/empty requests full payload. Use project, not
                project_id; description_html, not description. Omitted/misnamed fields may be null.
            external_id: Exact server-side external ID lookup.
            external_source: Exact server-side source filter; combine with external_id.
        Returns:
            results: Current page of work items.
            total_count: Total matching count reported by Plane, not page-bounded.
            count: Number of results in this page.
            next_cursor / prev_cursor: Pagination cursors.
            next_page_results / prev_page_results: Whether more pages exist.
        """
        client, workspace_slug = get_plane_client_context()

        per_page = _validate_page(per_page, "per_page", 50)
        # None is an explicit full-payload opt-in; the default above is sparse.
        request_fields = "" if fields is None else fields
        params = WorkItemQueryParams(
            order_by=order_by,
            per_page=per_page,
            cursor=cursor,
            expand=expand,
            fields=request_fields,
            external_id=external_id,
            external_source=external_source,
        )
        try:
            query_params = params.model_dump(exclude_none=True)
            if project_id:
                response = client.work_items._get(
                    f"{workspace_slug}/projects/{project_id}/work-items/",
                    params=query_params,
                )
            else:
                response = client.work_items._get(
                    f"{workspace_slug}/work-items",
                    params=query_params,
                )
        except HttpError:
            raise

        return _work_item_list_payload(response)

    @mcp.tool()
    def filter_work_items(
        project_id: str,
        priority: Literal["urgent", "high", "medium", "low", "none"] | None = None,
        state_id: str | None = None,
        state_group: Literal["backlog", "unstarted", "started", "completed", "cancelled"] | None = None,
        assignee_id: str | None = None,
        label_id: str | None = None,
        query: str | None = None,
        priorities: list[Literal["urgent", "high", "medium", "low", "none"]] | None = None,
        state_ids: list[str] | None = None,
        state_groups: list[Literal["backlog", "unstarted", "started", "completed", "cancelled"]] | None = None,
        assignee_ids: list[str] | None = None,
        label_ids: list[str] | None = None,
        relation_match: Literal["any", "all"] | None = None,
        type_id: str | None = None,
        parent_id: str | None = None,
        cycle_id: str | None = None,
        module_id: str | None = None,
        created_by: str | None = None,
        created_at_from: str | None = None,
        created_at_to: str | None = None,
        updated_at_from: str | None = None,
        updated_at_to: str | None = None,
        start_date_from: str | None = None,
        start_date_to: str | None = None,
        target_date_from: str | None = None,
        target_date_to: str | None = None,
        completed_at_from: str | None = None,
        completed_at_to: str | None = None,
        sequence_id_from: int | None = None,
        sequence_id_to: int | None = None,
        is_draft: bool | None = None,
        has_assignee: bool | None = None,
        has_label: bool | None = None,
        has_parent: bool | None = None,
        overdue: bool | None = None,
        sort_by: Literal[
            "updated_at", "created_at", "sequence_id", "priority", "start_date", "target_date", "name"
        ] = "updated_at",
        sort_direction: Literal["asc", "desc"] = "desc",
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
        per_page: Annotated[int, Field(ge=1, le=100)] = 50,
        max_pages: Annotated[int, Field(ge=1, le=100)] = 10,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """
        Filter client-side cached records; self-host server filters are unreliable.
        Cache isolation: server/workspace/credential/project; shared on one filesystem.
        Sync scans -updated_at, at most max_pages*per_page; filters do not narrow it.
        synced=completed; partial=resume saved cursor next call; busy=another sync owns
        lease. Partial/busy counts may be incomplete. Daily full scans reconcile deletions.
        fresh=initialized, no cursor, completed sync younger than
        PLANE_MCP_CACHE_FRESH_SECONDS (60; 0 disables), full sync not due:
        age_seconds, pages_fetched=0, items_upserted=0, watermark. refresh=True bypasses;
        successful MCP writes invalidate freshness. External edits can lag this window.
        Timestamp bounds: ISO 8601 with Z/offset, normalized UTC; dates: YYYY-MM-DD;
        all inclusive. Overdue: due before today UTC, excluding completed/cancelled.
        Returns results,count,total_count,sync,filter_note; lightweight records.
        Use retrieve_work_item for full details, list_work_items for native pagination.

        Args:
            refresh: Bypass freshness; default false.
            project_id: Required project UUID; no workspace scan.
            priority: Exact priority.
            state_id: Exact state UUID.
            state_group: Exact state group.
            assignee_id: Required assignee UUID.
            label_id: Required label UUID.
            query: Case-insensitive name text or exact sequence ID.
            priorities: Priorities matched with OR.
            state_ids: State UUIDs matched with OR.
            state_groups: State groups matched with OR.
            assignee_ids: Assignee UUIDs matched using relation_match.
            label_ids: Label UUIDs matched using relation_match.
            relation_match: any (default, including null) or all per relation list; lists allow at most 100 values.
            type_id: Exact work item type UUID.
            parent_id: Exact parent work item UUID.
            cycle_id: Exact cycle UUID.
            module_id: Required module UUID.
            created_by: Exact creator UUID.
            created_at_from: Inclusive minimum creation timestamp.
            created_at_to: Inclusive maximum creation timestamp.
            updated_at_from: Inclusive minimum update timestamp.
            updated_at_to: Inclusive maximum update timestamp.
            start_date_from: Inclusive minimum start date.
            start_date_to: Inclusive maximum start date.
            target_date_from: Inclusive minimum target date.
            target_date_to: Inclusive maximum target date.
            completed_at_from: Inclusive minimum completion timestamp.
            completed_at_to: Inclusive maximum completion timestamp.
            sequence_id_from: Inclusive minimum sequence ID.
            sequence_id_to: Inclusive maximum sequence ID.
            is_draft: Match draft status.
            has_assignee: Assignee presence.
            has_label: Label presence.
            has_parent: Parent presence.
            overdue: Match whether the target date is overdue.
            sort_by: Cached sort field; default updated_at, with stable ID tie-breaking.
            sort_direction: Sort direction, asc or desc.
            offset: Number of matching cached records to skip.
            limit: Returned rows, 1-100, default 25; total_count counts all cached matches before offset/limit.
            per_page: Items fetched per sync page, 1-100. Defaults to 50.
            max_pages: Sync page budget, default 10; pending cursor resumes next call.

        Returns:
            results: Matching lightweight cached work items.
            count: Number of matching results returned.
            total_count: Number of matching cached records before pagination.
            sync: Synchronization status, pages fetched, items upserted, and watermark.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be between 1 and 100")
        if not 1 <= max_pages <= 100:
            raise ValueError("max_pages must be between 1 and 100")

        client, workspace_slug = get_plane_client_context()
        list_fields = (
            "id,name,sequence_id,priority,state,assignees,labels,type_id,parent,cycle,modules,created_by,"
            "created_at,updated_at,start_date,target_date,completed_at,is_draft"
        )
        list_expand = "state"
        server = os.getenv("PLANE_INTERNAL_BASE_URL") or os.getenv("PLANE_BASE_URL", "https://api.plane.so")
        cache_workspace = f"{workspace_slug}:{get_plane_cache_scope()}"
        cache = WorkItemCache()

        def fetch_page(page_cursor: str | None) -> dict[str, Any]:
            params = WorkItemQueryParams(
                order_by="-updated_at",
                per_page=per_page,
                cursor=page_cursor,
                expand=list_expand,
                fields=list_fields,
            )
            response = client.work_items._get(
                f"{workspace_slug}/projects/{project_id}/work-items/",
                params=params.model_dump(exclude_none=True),
            )
            return _work_item_list_payload(response)

        sync_result = None if refresh else cache.fresh_sync(server, cache_workspace, project_id, time.time())
        if sync_result is None:
            sync_result = sync_work_items(
                cache=cache,
                server=server,
                workspace=cache_workspace,
                project_id=project_id,
                fetch_page=fetch_page,
                owner=str(uuid.uuid4()),
                now=time.time(),
                max_pages=max_pages,
            )
        filtered = cache.filter_items(
            server=server,
            workspace=cache_workspace,
            project_id=project_id,
            priority=priority,
            state_id=state_id,
            state_group=state_group,
            assignee_id=assignee_id,
            label_id=label_id,
            query=query,
            priorities=priorities,
            state_ids=state_ids,
            state_groups=state_groups,
            assignee_ids=assignee_ids,
            label_ids=label_ids,
            relation_match=relation_match or "any",
            type_id=type_id,
            parent_id=parent_id,
            cycle_id=cycle_id,
            module_id=module_id,
            created_by=created_by,
            created_at_from=created_at_from,
            created_at_to=created_at_to,
            updated_at_from=updated_at_from,
            updated_at_to=updated_at_to,
            start_date_from=start_date_from,
            start_date_to=start_date_to,
            target_date_from=target_date_from,
            target_date_to=target_date_to,
            completed_at_from=completed_at_from,
            completed_at_to=completed_at_to,
            sequence_id_from=sequence_id_from,
            sequence_id_to=sequence_id_to,
            is_draft=is_draft,
            has_assignee=has_assignee,
            has_label=has_label,
            has_parent=has_parent,
            overdue=overdue,
            sort_by=sort_by,
            sort_direction=sort_direction,
            offset=offset,
            limit=limit,
        )
        results = filtered["results"]
        return {
            "results": results,
            "count": len(results),
            "total_count": filtered["total_count"],
            "sync": sync_result,
            "filter_note": "Work items were filtered from the shared incremental SQLite cache.",
        }

    @mcp.tool()
    def count_work_items(
        project_id: str | None = None,
        group_by: str | None = None,
        sub_group_by: str | None = None,
        max_pages: Annotated[int, Field(ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        """
        Count work items in a project with optional grouping. Use this instead of
        list_work_items for a raw total or analytics such as distribution by state;
        ungrouped counts use Plane's server-reported total_count with one lightweight
        GET (per_page=1, fields=id). Grouped counts require an expensive client-side
        full scan and are bounded by max_pages. Plane self-host has no safe workspace
        count endpoint, so project_id is required for actual counting.

        Success returns grouped_by,sub_grouped_by,total_count,grouped_counts; group keys
        are UUIDs, scalar strings, ISO dates or "None" for unset; nested grouping uses
        sub_grouped_counts.

        Args:
            group_by: Dimension to group counts by. Supported values:
                state_id, state__group, priority, project_id, type_id,
                labels__id, assignees__id, issue_module__module_id,
                release_work_items__release_id, cycle_id, milestone_id,
                created_by, target_date, start_date.
            sub_group_by: Second dimension for nested grouping (requires group_by);
                validation fails before any network request when group_by is absent.
            max_pages: Client-side grouped scan budget, 1-100, default 20, at 100 items/page; ignored ungrouped.
                Bound exhaustion, repeated/missing cursors, duplicate/missing IDs, empty continuing pages or
                inconsistent totals return grouped_count_incomplete:
                count_incomplete,reason,pages_scanned,total_scanned,total_available,hint, no partial counts.
                No continuation; retry entire scan with larger budget or after edits settle. Offset scans are not
                snapshot-isolated; no automatic retries.

        Returns:
            grouped_by: The group_by field used (null if none).
            sub_grouped_by: The sub_group_by field used (null if none).
            total_count: Total matching work items.
            grouped_counts: Dict of group_key → {count} or
                {count, sub_grouped_counts} when sub_group_by is set.
                Keys are UUIDs for FK fields, plain strings for priority/state__group,
                ISO dates for target_date/start_date, "None" for unset values.
        """
        if isinstance(max_pages, bool) or not 1 <= max_pages <= 100:
            raise ValueError("max_pages must be between 1 and 100")
        if sub_group_by is not None and group_by is None:
            raise ValueError("sub_group_by requires group_by")
        client, workspace_slug = get_plane_client_context()
        if project_id is None:
            return {
                "error": "workspace_count_unavailable_on_plane_self_host",
                "hint": "Pass project_id so count_work_items can count safely on Plane self-host.",
            }
        path = f"{workspace_slug}/projects/{project_id}/work-items"
        if group_by is None:
            response = client.work_items._get(path, params={"per_page": 1, "fields": "id"})
            total = response.get("total_count")
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                return {
                    "error": "invalid_total_count",
                    "hint": "Plane returned no usable total_count; retry or use grouped count.",
                }
            return _count_items([], None, None) | {"total_count": total}

        params = WorkItemQueryParams(per_page=100, expand="assignees,labels,state", fields=None)
        items: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        pages = 0
        total_available = None
        incomplete_reason = None
        while pages < max_pages:
            response = client.work_items._get(path, params=params.model_dump(exclude_none=True))
            pages += 1
            page_items = response.get("results") or []
            items.extend(page_items)
            page_total = response.get("total_count")
            if isinstance(page_total, bool) or not isinstance(page_total, int) or page_total < 0:
                incomplete_reason = "invalid_total_count"
                total_available = page_total
                break
            if total_available is None:
                total_available = page_total
            elif page_total != total_available:
                incomplete_reason = "total_count_changed"
                break
            if not page_items and response.get("next_page_results"):
                incomplete_reason = "empty_page_no_progress"
                break
            more = bool(response.get("next_page_results"))
            cursor = response.get("next_cursor")
            if more:
                if not isinstance(cursor, str) or not cursor:
                    incomplete_reason = "missing_continuation_cursor"
                    break
                if cursor in seen_cursors:
                    incomplete_reason = "repeated_cursor"
                    break
                seen_cursors.add(cursor)
            for item in page_items:
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    incomplete_reason = "missing_work_item_id"
                    break
                if item_id in seen_ids:
                    incomplete_reason = "duplicate_work_item_id"
                    break
                seen_ids.add(item_id)
            if incomplete_reason:
                break
            if not more:
                if total_available != len(items):
                    incomplete_reason = "total_count_mismatch"
                break
            params.cursor = cursor
        else:
            incomplete_reason = "max_pages_reached"
        if incomplete_reason:
            return {
                "error": "grouped_count_incomplete",
                "count_incomplete": True,
                "pages_scanned": pages,
                "total_scanned": len(items),
                "total_available": total_available,
                "hint": "Retry the entire grouped count with a larger max_pages, or use filter_work_items/cache.",
                "reason": incomplete_reason,
            }
        return _count_items(items, group_by, sub_group_by)

    @mcp.tool()
    def create_work_item(
        project_id: str,
        name: str,
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        type_id: str | None = None,
        point: int | None = None,
        description_html: str | None = None,
        description_stripped: str | None = None,
        priority: str | None = None,
        start_date: str | None = None,
        target_date: str | None = None,
        sort_order: float | None = None,
        is_draft: bool | None = None,
        external_source: str | None = None,
        external_id: str | None = None,
        parent: str | None = None,
        state: str | None = None,
        estimate_point: str | None = None,
        type: str | None = None,
    ) -> WorkItem:
        """
        Create and return a WorkItem; successful writes invalidate filter_work_items freshness.
        Cache invalidation errors are ignored. Invalid priority is omitted. Use manage_work_item_*
        to change individual relations; assignees/labels here replace full lists.

        Args:
            project_id: Project UUID
            name: Required name
            assignees: Assignee UUIDs
            labels: Label UUIDs
            type_id: Type UUID
            point: Story points
            description_html: HTML description
            description_stripped: Plain text wrapped as HTML; ignored when description_html is set. Plane derives
                stripped text.
            priority: Priority level (urgent, high, medium, low, none)
            start_date: Start date, YYYY-MM-DD
            target_date: Due date, YYYY-MM-DD
            sort_order: Sort order
            is_draft: Draft flag
            external_source: External source
            external_id: External ID
            parent: Parent UUID
            state: State UUID
            estimate_point: Estimate points
            type: Type identifier

        Returns:
            Created WorkItem object
        """
        client, workspace_slug = get_plane_client_context()

        validated_priority: PriorityEnum | None = (
            priority if priority in get_args(PriorityEnum) else None  # type: ignore[assignment]
        )

        data = CreateWorkItem(
            name=name,
            assignees=assignees,
            labels=labels,
            type_id=type_id,
            point=point,
            description_html=_resolve_description_html(description_html, description_stripped),
            priority=validated_priority,
            start_date=start_date,
            target_date=target_date,
            sort_order=sort_order,
            is_draft=is_draft,
            external_source=external_source,
            external_id=external_id,
            parent=parent,
            state=state,
            estimate_point=estimate_point,
            type=type,
        )

        result = client.work_items.create(workspace_slug=workspace_slug, project_id=project_id, data=data)
        _invalidate_project_cache(workspace_slug, project_id)
        return result

    @mcp.tool()
    def retrieve_work_item(
        project_id: str,
        work_item_id: str,
        expand: str | None = None,
        fields: str | None = None,
        external_id: str | None = None,
        external_source: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        """
        Retrieve a work item by ID.

        Args:
            project_id: UUID of the project
            work_item_id: UUID of the work item
            expand: Comma-separated fields to expand if supported by Plane.
            fields: Sparse fieldset. Use description_html for description. On Plane self-host v1.3.1,
                assignees, labels, state, project, parent, and type_id are returned as UUIDs.
            external_id: External system identifier for filtering
            external_source: External system source name for filtering
            order_by: Field to order results by

        Returns:
            Raw work item payload.
        """
        client, workspace_slug = get_plane_client_context()

        params = RetrieveQueryParams(
            expand=expand,
            fields=fields,
            external_id=external_id,
            external_source=external_source,
            order_by=order_by,
        )

        return _work_item_detail_payload(client, workspace_slug, project_id, work_item_id, params)

    @mcp.tool()
    def retrieve_work_item_by_identifier(
        work_item_identifier: str,
        expand: str | None = None,
        fields: str | None = None,
        external_id: str | None = None,
        external_source: str | None = None,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        """
        Retrieve a work item by its full identifier (project prefix + sequence number).

        The identifier must be in PROJECT-N format where PROJECT is the project's
        identifier string and N is the sequence number. Both parts are required.

        Valid sparse `fields` values include: id, name, sequence_id, priority,
        state, project, workspace, parent, assignees, labels, type_id,
        start_date, target_date, created_at, updated_at, created_by,
        updated_by, is_draft, external_source, external_id, estimate_point.
        Use `project` (not `project_id`) to get the project UUID.

        If you need the project UUID from a short identifier like "SHO",
        use `list_projects()` instead — it returns `id` and `identifier`
        for every project.

        Args:
            work_item_identifier: Full work item identifier in PROJECT-N format
            expand: Comma-separated fields to expand if supported by Plane.
            fields: Comma-separated sparse fieldset (see valid values above). On Plane self-host v1.3.1,
                assignees, labels, state, project, parent, and type_id are returned as UUIDs.
            external_id: External system identifier for filtering
            external_source: External system source name for filtering
            order_by: Field to order results by

        Returns:
            Raw work item payload.
        """
        parts = work_item_identifier.rsplit("-", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            raise ValueError(
                f"Invalid work item identifier {work_item_identifier!r}. "
                "Expected PROJECT-N format where N is the sequence number."
            )
        project_identifier, sequence_str = parts
        client, workspace_slug = get_plane_client_context()

        params = RetrieveQueryParams(
            expand=expand,
            fields=fields,
            external_id=external_id,
            external_source=external_source,
            order_by=order_by,
        )

        return _work_item_identifier_payload(client, workspace_slug, project_identifier, int(sequence_str), params)

    @mcp.tool()
    def update_work_item(
        project_id: str,
        work_item_id: str,
        name: str | None = None,
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        type_id: str | None = None,
        point: int | None = None,
        description_html: str | None = None,
        description_stripped: str | None = None,
        priority: str | None = None,
        start_date: str | None = None,
        target_date: str | None = None,
        sort_order: float | None = None,
        is_draft: bool | None = None,
        external_source: str | None = None,
        external_id: str | None = None,
        parent: str | None = None,
        state: str | None = None,
        estimate_point: str | None = None,
        type: str | None = None,
    ) -> WorkItem:
        """
        Update and return a WorkItem by ID; successful writes invalidate filter_work_items freshness.
        Cache invalidation errors are ignored. Invalid priority is omitted. Use manage_work_item_*
        to change individual relations; assignees/labels here replace full lists.

        Args:
            project_id: Project UUID
            work_item_id: Work-item UUID
            name: Work item name
            assignees: Assignee UUIDs
            labels: Label UUIDs
            type_id: Type UUID
            point: Story points
            description_html: HTML description
            description_stripped: Plain text wrapped as HTML; ignored when description_html is set. Plane derives
                stripped text.
            priority: Priority level (urgent, high, medium, low, none)
            start_date: Start date, YYYY-MM-DD
            target_date: Due date, YYYY-MM-DD
            sort_order: Sort order
            is_draft: Draft flag
            external_source: External source
            external_id: External ID
            parent: Parent UUID
            state: State UUID
            estimate_point: Estimate points
            type: Type identifier

        Returns:
            Updated WorkItem object
        """
        client, workspace_slug = get_plane_client_context()

        validated_priority: PriorityEnum | None = (
            priority if priority in get_args(PriorityEnum) else None  # type: ignore[assignment]
        )

        data = UpdateWorkItem(
            name=name,
            assignees=assignees,
            labels=labels,
            type_id=type_id,
            point=point,
            description_html=_resolve_description_html(description_html, description_stripped),
            priority=validated_priority,
            start_date=start_date,
            target_date=target_date,
            sort_order=sort_order,
            is_draft=is_draft,
            external_source=external_source,
            external_id=external_id,
            parent=parent,
            state=state,
            estimate_point=estimate_point,
            type=type,
        )

        result = client.work_items.update(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=work_item_id,
            data=data,
        )
        _invalidate_project_cache(workspace_slug, project_id)
        return result

    @mcp.tool()
    def delete_work_item(project_id: str, work_item_id: str) -> None:
        """
        Successful writes invalidate filter_work_items project freshness (cache errors are ignored).

        Delete a work item by ID.

        Args:
            project_id: UUID of the project
            work_item_id: UUID of the work item
        """
        client, workspace_slug = get_plane_client_context()
        client.work_items.delete(workspace_slug=workspace_slug, project_id=project_id, work_item_id=work_item_id)
        _invalidate_project_cache(workspace_slug, project_id)

    @mcp.tool()
    def manage_work_item_assignee(
        project_id: str,
        work_item_id: str,
        add_user_id: str | None = None,
        remove_user_id: str | None = None,
    ) -> WorkItem:
        """
        Successful writes invalidate filter_work_items project freshness (cache errors are ignored).

        Add or remove a single assignee on a work item without replacing the full list.

        Provide add_user_id, remove_user_id, or both. If both are given the
        removal is applied first, then the addition. Already-assigned users in
        add_user_id are silently skipped.

        Args:
            project_id: UUID of the project
            work_item_id: UUID of the work item
            add_user_id: UUID of the user to add as assignee
            remove_user_id: UUID of the user to remove from assignees

        Returns:
            Updated WorkItem object
        """
        client, workspace_slug = get_plane_client_context()
        current = _work_item_detail_payload(client, workspace_slug, project_id, work_item_id, RetrieveQueryParams())
        ids = _id_list(current.get("assignees"))
        if remove_user_id:
            ids = [uid for uid in ids if uid != remove_user_id]
        if add_user_id and add_user_id not in ids:
            ids.append(add_user_id)
        result = client.work_items.update(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=work_item_id,
            data=UpdateWorkItem(assignees=ids),
        )
        _invalidate_project_cache(workspace_slug, project_id)
        return result

    @mcp.tool()
    def manage_work_item_label(
        project_id: str,
        work_item_id: str,
        add_label_id: str | None = None,
        remove_label_id: str | None = None,
    ) -> WorkItem:
        """
        Successful writes invalidate filter_work_items project freshness (cache errors are ignored).

        Add or remove a single label on a work item without replacing the full list.

        Provide add_label_id, remove_label_id, or both. If both are given the
        removal is applied first, then the addition. Already-attached labels in
        add_label_id are silently skipped.

        Args:
            project_id: UUID of the project
            work_item_id: UUID of the work item
            add_label_id: UUID of the label to add
            remove_label_id: UUID of the label to remove

        Returns:
            Updated WorkItem object
        """
        client, workspace_slug = get_plane_client_context()
        current = _work_item_detail_payload(client, workspace_slug, project_id, work_item_id, RetrieveQueryParams())
        ids = _id_list(current.get("labels"))
        if remove_label_id:
            ids = [lid for lid in ids if lid != remove_label_id]
        if add_label_id and add_label_id not in ids:
            ids.append(add_label_id)
        result = client.work_items.update(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=work_item_id,
            data=UpdateWorkItem(labels=ids),
        )
        _invalidate_project_cache(workspace_slug, project_id)
        return result

    @mcp.tool()
    def search_work_items(
        query: str,
        expand: str | None = None,
        fields: str | None = None,
        external_id: str | None = None,
        external_source: str | None = None,
        order_by: str | None = None,
    ) -> WorkItemSearch:
        """
        Search work items by text across the workspace.

        Use this for quick text lookup when you know part of the work item name,
        sequence id (for example BAM-11 or 11), or project identifier. This is not
        a structured filter tool: it does not search description_html and should
        not be used for assignee/state/label filtering. For those, use
        list_work_items with project_id, sparse fields, small per_page, and
        client-side filtering across pages.

        Args:
            query: Free-text query matched by Plane against work item name,
                sequence id, and project identifier.
            expand: Optional comma-separated relations to expand if the search
                endpoint returns them, e.g. assignees,state,labels,parent.
            fields: Optional sparse fieldset. Common fields: id,name,sequence_id,
                priority,state,project,assignees,labels,type_id,description_html,
                created_at,updated_at,parent,is_draft.
            external_id: Exact external system id constraint when supported by the
                search endpoint.
            external_source: Exact external source constraint when supported by the
                search endpoint.
            order_by: Sort field; prefix '-' for descending when supported.

        Returns:
            Search result object from Plane. Shape may differ from list_work_items;
            use list_work_items when you need paginated, field-controlled pages.
        """
        client, workspace_slug = get_plane_client_context()

        params = RetrieveQueryParams(
            expand=expand,
            fields=fields,
            external_id=external_id,
            external_source=external_source,
            order_by=order_by,
        )

        search_params = {"search": query}
        search_params.update(params.model_dump(exclude_none=True))
        response = client.work_items._get(f"{workspace_slug}/work-items/search", params=search_params)
        return WorkItemSearch.model_validate(response)
