"""Work item activity-related tools for Plane MCP Server."""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from fastmcp import FastMCP
from plane.models.work_items import WorkItemActivity

from plane_mcp.client import get_plane_client_context

_RANGE_PARAM_MAP = {
    "created_at__gt": ("created_at", "minimum", False),
    "created_at__gte": ("created_at", "minimum", True),
    "created_at__lt": ("created_at", "maximum", False),
    "created_at__lte": ("created_at", "maximum", True),
    "updated_at__gt": ("updated_at", "minimum", False),
    "updated_at__gte": ("updated_at", "minimum", True),
    "updated_at__lt": ("updated_at", "maximum", False),
    "updated_at__lte": ("updated_at", "maximum", True),
}
_EXACT_FILTERS = ("activity_type", "verb", "field", "actor")


def _activity_payload(activity: Any) -> dict[str, Any]:
    if isinstance(activity, dict):
        return activity
    if hasattr(activity, "model_dump"):
        return activity.model_dump()
    return vars(activity)


def _page_payload(page: Any) -> dict[str, Any]:
    if isinstance(page, dict):
        return page
    if hasattr(page, "model_dump"):
        return page.model_dump()
    return vars(page)


def _parse_timestamp(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        if "T" not in value:
            raise ValueError
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be a strict ISO-8601 timestamp with timezone") from error
    return parsed.astimezone(timezone.utc)


def _activity_matches(
    activity: dict[str, Any],
    ranges: dict[str, dict[str, tuple[datetime | None, bool]]],
    activity_type: str | None,
    verb: str | None,
    field: str | None,
    actor: str | None,
) -> bool:
    for timestamp_field, bounds in ranges.items():
        minimum, minimum_inclusive = bounds["minimum"]
        maximum, maximum_inclusive = bounds["maximum"]
        if minimum is None and maximum is None:
            continue
        value = _parse_timestamp(activity.get(timestamp_field), timestamp_field)
        if value is None:
            return False
        if minimum is not None and (value < minimum or not minimum_inclusive and value == minimum):
            return False
        if maximum is not None and (value > maximum or not maximum_inclusive and value == maximum):
            return False

    exact_filters = {
        "activity_type": activity_type,
        "verb": verb,
        "field": field,
        "actor": actor,
    }
    return all(expected is None or activity.get(name) == expected for name, expected in exact_filters.items())


def _filter_activity_pages(
    fetch_page: Callable[[str | None], Any],
    created_at_from: str | None = None,
    created_at_to: str | None = None,
    updated_at_from: str | None = None,
    updated_at_to: str | None = None,
    activity_type: str | None = None,
    verb: str | None = None,
    field: str | None = None,
    actor: str | None = None,
    limit: int = 50,
    cursor: str | None = None,
    max_pages: int = 10,
    range_inclusive: dict[str, bool] | None = None,
) -> dict[str, Any]:
    inclusive = range_inclusive or {}
    ranges = {
        "created_at": {
            "minimum": (_parse_timestamp(created_at_from, "created_at_from"), inclusive.get("created_at_from", True)),
            "maximum": (_parse_timestamp(created_at_to, "created_at_to"), inclusive.get("created_at_to", True)),
        },
        "updated_at": {
            "minimum": (_parse_timestamp(updated_at_from, "updated_at_from"), inclusive.get("updated_at_from", True)),
            "maximum": (_parse_timestamp(updated_at_to, "updated_at_to"), inclusive.get("updated_at_to", True)),
        },
    }
    for name, bounds in ranges.items():
        minimum = bounds["minimum"][0]
        maximum = bounds["maximum"][0]
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError(f"{name}_from must not be after {name}_to")

    matches = []
    total_scanned = 0
    pages_scanned = 0
    next_cursor = cursor or ""
    has_more = False
    while pages_scanned < max_pages:
        page = _page_payload(fetch_page(next_cursor or None))
        pages_scanned += 1
        activities = page.get("results") or []
        total_scanned += len(activities)
        next_cursor = page.get("next_cursor") or ""
        has_more = bool(page.get("next_page_results") and next_cursor)

        matches.extend(
            _activity_payload(item)
            for item in activities
            if _activity_matches(_activity_payload(item), ranges, activity_type, verb, field, actor)
        )

        if not has_more:
            break

    results_truncated = len(matches) > limit
    return {
        "results": matches[:limit],
        "count": min(len(matches), limit),
        "total_matches": len(matches),
        "total_scanned": total_scanned,
        "pages_scanned": pages_scanned,
        "results_truncated": results_truncated,
        "scan_has_more": has_more,
        "next_cursor": next_cursor if has_more and not results_truncated else "",
        "has_more": has_more and not results_truncated,
    }


def _validate_bound(name: str, value: int) -> None:
    if not 1 <= value <= 100:
        raise ValueError(f"{name} must be between 1 and 100")


def _legacy_filters(
    params: dict[str, Any],
    explicit_ranges: dict[str, str | None],
    explicit_exact: dict[str, str | None],
) -> tuple[dict[str, str | None], dict[str, str | None], dict[str, bool]]:
    ranges = explicit_ranges.copy()
    exact = explicit_exact.copy()
    inclusive = {}

    for parameter, (timestamp_field, boundary, is_inclusive) in _RANGE_PARAM_MAP.items():
        argument = f"{timestamp_field}_{'from' if boundary == 'minimum' else 'to'}"
        if ranges[argument] is None and parameter in params:
            ranges[argument] = params[parameter]
            inclusive[argument] = is_inclusive

    for name in _EXACT_FILTERS:
        if exact[name] is None and name in params:
            exact[name] = params[name]

    return ranges, exact, inclusive


def register_work_item_activity_tools(mcp: FastMCP) -> None:
    """Register all work item activity-related tools with the MCP server."""

    def filter_activities(
        project_id: str,
        work_item_id: str,
        params: dict[str, Any] | None,
        created_at_from: str | None,
        created_at_to: str | None,
        updated_at_from: str | None,
        updated_at_to: str | None,
        activity_type: str | None,
        verb: str | None,
        field: str | None,
        actor: str | None,
        limit: int,
        per_page: int | None,
        cursor: str | None,
        max_pages: int,
    ) -> dict[str, Any]:
        legacy_params = params or {}
        effective_per_page = per_page if per_page is not None else legacy_params.get("per_page", 100)
        effective_cursor = cursor if cursor is not None else legacy_params.get("cursor")
        _validate_bound("limit", limit)
        _validate_bound("per_page", effective_per_page)
        _validate_bound("max_pages", max_pages)
        ranges, exact, inclusive = _legacy_filters(
            legacy_params,
            {
                "created_at_from": created_at_from,
                "created_at_to": created_at_to,
                "updated_at_from": updated_at_from,
                "updated_at_to": updated_at_to,
            },
            {"activity_type": activity_type, "verb": verb, "field": field, "actor": actor},
        )
        client, workspace_slug = get_plane_client_context()

        def fetch_page(page_cursor: str | None) -> Any:
            return client.work_items.activities.list(
                workspace_slug=workspace_slug,
                project_id=project_id,
                work_item_id=work_item_id,
                params={"cursor": page_cursor, "per_page": effective_per_page},
            )

        return _filter_activity_pages(
            fetch_page=fetch_page,
            **ranges,
            **exact,
            limit=limit,
            cursor=effective_cursor,
            max_pages=max_pages,
            range_inclusive=inclusive,
        )

    @mcp.tool()
    def list_work_item_activities(
        project_id: str,
        work_item_id: str,
        params: dict[str, Any] | None = None,
        created_at_from: str | None = None,
        created_at_to: str | None = None,
        updated_at_from: str | None = None,
        updated_at_to: str | None = None,
        activity_type: str | None = None,
        verb: str | None = None,
        field: str | None = None,
        actor: str | None = None,
        limit: int = 50,
        per_page: int | None = None,
        cursor: str | None = None,
        max_pages: int = 10,
    ) -> list[WorkItemActivity]:
        """List activities with the legacy list[WorkItemActivity] shape; use
        filter_work_item_activities for metadata and safe continuation.
        Self-host filters run client-side: created_at_from/created_at_to and
        updated_at_from/updated_at_to are inclusive ISO-8601 ranges with timezone,
        compared UTC. activity_type/verb/field/actor are case-sensitive exact matches.
        per_page*max_pages bounds fetching; limit caps matches.
        Args:
            params: Legacy created_at/updated_at __gt/__gte/__lt/__lte (exclusive/inclusive) and exact keys; explicit
                args win.
            per_page: Server page size 1-100; null uses legacy params.per_page or 100.
            cursor: First upstream cursor; null uses legacy params.cursor.
            max_pages: Maximum scanned pages 1-100; default 10.
            limit: Maximum returned matches 1-100; default 50.
        """
        result = filter_activities(
            project_id,
            work_item_id,
            params,
            created_at_from,
            created_at_to,
            updated_at_from,
            updated_at_to,
            activity_type,
            verb,
            field,
            actor,
            limit,
            per_page,
            cursor,
            max_pages,
        )
        return [WorkItemActivity.model_validate(activity) for activity in result["results"]]

    @mcp.tool()
    def filter_work_item_activities(
        project_id: str,
        work_item_id: str,
        params: dict[str, Any] | None = None,
        created_at_from: str | None = None,
        created_at_to: str | None = None,
        updated_at_from: str | None = None,
        updated_at_to: str | None = None,
        activity_type: str | None = None,
        verb: str | None = None,
        field: str | None = None,
        actor: str | None = None,
        limit: int = 50,
        per_page: int | None = None,
        cursor: str | None = None,
        max_pages: int = 10,
    ) -> dict[str, Any]:
        """Filter activities with scan metadata. Use this when continuation is needed.
        Returns results,count,total_matches,total_scanned,pages_scanned,results_truncated,
        scan_has_more,has_more,next_cursor. Truncation clears has_more/next_cursor to
        avoid skipped matches; otherwise page-bound stops permit continuation.
        Self-host filters run client-side: created_at_from/created_at_to and
        updated_at_from/updated_at_to are inclusive ISO-8601 ranges with timezone,
        compared UTC. activity_type/verb/field/actor are case-sensitive exact matches.
        per_page*max_pages bounds fetching; limit caps matches.
        Args:
            params: Legacy created_at/updated_at __gt/__gte/__lt/__lte (exclusive/inclusive) and exact keys; explicit
                args win.
            per_page: Server page size 1-100; null uses legacy params.per_page or 100.
            cursor: First upstream cursor; null uses legacy params.cursor.
            max_pages: Maximum scanned pages 1-100; default 10.
            limit: Maximum returned matches 1-100; default 50.
        """
        return filter_activities(
            project_id,
            work_item_id,
            params,
            created_at_from,
            created_at_to,
            updated_at_from,
            updated_at_to,
            activity_type,
            verb,
            field,
            actor,
            limit,
            per_page,
            cursor,
            max_pages,
        )

    @mcp.tool()
    def retrieve_work_item_activity(
        project_id: str,
        work_item_id: str,
        activity_id: str,
    ) -> WorkItemActivity:
        """Retrieve a specific activity for a work item."""
        client, workspace_slug = get_plane_client_context()
        return client.work_items.activities.retrieve(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=work_item_id,
            activity_id=activity_id,
        )
