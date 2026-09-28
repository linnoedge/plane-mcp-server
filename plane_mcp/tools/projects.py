"""Project-related tools for Plane MCP Server."""

import base64
import hashlib
import json
from binascii import Error as Base64Error
from typing import Annotated, Any, get_args

from fastmcp import FastMCP
from plane.errors.errors import HttpError
from plane.models.enums import TimezoneEnum
from plane.models.projects import (
    CreateProject,
    PaginatedProjectLiteResponse,
    PaginatedProjectMemberResponse,
    Project,
    UpdateProject,
)
from plane.models.query_params import MemberListQueryParams, ProjectLiteListQueryParams
from pydantic import Field

from plane_mcp.client import get_plane_client_context
from plane_mcp.tools._compat import paginated_payload


def _project_value_id(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("id")
    if hasattr(value, "id"):
        return value.id
    return None


def _project_member_ids(project: dict[str, Any]) -> list[str]:
    values = project.get("members") or project.get("project_members") or []
    ids = []
    for value in values:
        value_id = _project_value_id(value)
        if value_id:
            ids.append(value_id)
    return ids


def _project_matches(
    project: dict[str, Any],
    query: str | None,
    identifier: str | None,
    is_member: bool | None,
    archived: bool | None,
    lead_id: str | None,
    member_id: str | None,
) -> bool:
    # Validate requested metadata before ordinary filters can short-circuit.
    if is_member is not None and ("is_member" not in project or project["is_member"] is None):
        raise ValueError("is_member filtering is unsupported when Plane omits membership metadata")
    if lead_id is not None and "project_lead" not in project:
        raise ValueError("lead_id filtering is unsupported when Plane omits project_lead metadata")
    if member_id is not None and not any(isinstance(project.get(key), list) for key in ("members", "project_members")):
        raise ValueError("member_id filtering is unsupported when Plane omits project member metadata")
    if query:
        needle = query.lower()
        haystacks = [project.get("name"), project.get("identifier"), project.get("description")]
        if not any(needle in str(value or "").lower() for value in haystacks):
            return False
    if identifier is not None and str(project.get("identifier") or "").lower() != identifier.lower():
        return False
    if is_member is not None:
        if bool(project["is_member"]) != is_member:
            return False
    if archived is not None and bool(project.get("archived_at")) != archived:
        return False
    if lead_id is not None and _project_value_id(project.get("project_lead")) != lead_id:
        return False
    if member_id is not None and member_id not in _project_member_ids(project):
        return False
    return True


_CURSOR_PREFIX = "pmcp1:"


def _cursor_fingerprint(
    query: str | None,
    identifier: str | None,
    is_member: bool | None,
    archived: bool | None,
    lead_id: str | None,
    member_id: str | None,
    per_page: int,
    order_by: str | None = None,
    workspace_identity: str | None = None,
) -> str:
    value = json.dumps(
        [workspace_identity, query, identifier, is_member, archived, lead_id, member_id, per_page, order_by],
        separators=(",", ":"),
    )
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _encode_project_cursor(upstream: str | None, offset: int, fingerprint: str) -> str:
    payload = {"v": 1, "u": upstream or "", "o": offset, "f": fingerprint}
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    return _CURSOR_PREFIX + encoded


def _decode_project_cursor(cursor: str | None, fingerprint: str) -> tuple[str | None, int]:
    if not cursor:
        return None, 0
    if not cursor.startswith(_CURSOR_PREFIX):
        # Plane's native cursor remains accepted for backwards compatibility.
        return cursor, 0
    try:
        encoded = cursor[len(_CURSOR_PREFIX) :] + "=" * (-len(cursor[len(_CURSOR_PREFIX) :]) % 4)
        if len(encoded) > 4096:
            raise ValueError("cursor is too large")
        payload = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True).decode())
        if (
            not isinstance(payload, dict)
            or type(payload.get("v")) is not int
            or payload["v"] != 1
            or payload.get("f") != fingerprint
        ):
            raise ValueError("cursor was created with different filters or page size")
        offset = payload["o"]
        upstream = payload.get("u")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("cursor has an invalid intra-page offset")
        if upstream is not None and not isinstance(upstream, str):
            raise ValueError("cursor has an invalid upstream cursor")
        return upstream or None, offset
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, UnicodeError, Base64Error) as exc:
        raise ValueError("malformed project continuation cursor") from exc


def _filter_projects_from_pages(
    fetch_page: Any,
    query: str | None,
    identifier: str | None,
    is_member: bool | None,
    archived: bool | None,
    lead_id: str | None,
    member_id: str | None,
    limit: int,
    max_pages: int,
    start_cursor: str | None = None,
    per_page: int = 100,
    order_by: str | None = None,
    workspace_identity: str | None = None,
) -> dict[str, Any]:
    fingerprint = _cursor_fingerprint(
        query, identifier, is_member, archived, lead_id, member_id, per_page, order_by, workspace_identity
    )
    cursor, offset = _decode_project_cursor(start_cursor, fingerprint)
    results: list[dict[str, Any]] = []
    pages_scanned = total_scanned = 0
    total_available = None
    next_cursor = ""
    has_more = False
    upstream_more = False
    seen_cursors: set[str | None] = set()

    while pages_scanned < max_pages and len(results) < limit:
        if cursor in seen_cursors:
            raise ValueError("Plane returned a repeated project continuation cursor")
        seen_cursors.add(cursor)
        page = fetch_page(cursor)
        pages_scanned += 1
        projects = page.get("results") or []
        total_scanned += len(projects)  # includes any server-repeated page, for transparency
        total_available = page.get("total_count", total_available)
        upstream_next = page.get("next_cursor")
        upstream_more = bool(page.get("next_page_results"))
        if upstream_more:
            if not isinstance(upstream_next, str) or not upstream_next:
                raise ValueError("Plane reported another project page without a cursor")
            if upstream_next in seen_cursors:
                raise ValueError("Plane returned a repeated project continuation cursor")
            if not projects:
                raise ValueError("Plane returned an empty project page with continuation; no progress")
        if offset > len(projects):
            raise ValueError("continuation offset exceeds the returned page")

        for index in range(offset, len(projects)):
            project = projects[index]
            if _project_matches(project, query, identifier, is_member, archived, lead_id, member_id):
                results.append(project)
                if len(results) == limit:
                    has_more = index + 1 < len(projects) or upstream_more
                    if index + 1 < len(projects):
                        next_cursor = _encode_project_cursor(cursor, index + 1, fingerprint)
                    elif upstream_more:
                        next_cursor = _encode_project_cursor(upstream_next, 0, fingerprint)
                    else:
                        next_cursor = ""
                    break
        if len(results) == limit:
            break
        if not upstream_more:
            break
        if upstream_next == cursor:
            raise ValueError("Plane returned a repeated project continuation cursor")
        cursor, offset = upstream_next, 0

    if len(results) < limit and pages_scanned >= max_pages and upstream_more:
        next_cursor = _encode_project_cursor(cursor, 0, fingerprint)
        has_more = True
    elif len(results) < limit:
        next_cursor = ""
        has_more = False
    return {
        "results": results,
        "count": len(results),
        "total_scanned": total_scanned,
        "pages_scanned": pages_scanned,
        "total_available": total_available,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def _project_list_payload(response: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        return response
    return response.model_dump()


def register_project_tools(mcp: FastMCP) -> None:
    """Register project-related tools with the MCP server."""

    @mcp.tool()
    def list_projects(
        cursor: str | None = None,
        per_page: Annotated[int | None, Field(ge=1, le=100)] = 50,
        order_by: str | None = None,
    ) -> PaginatedProjectLiteResponse:
        """List projects in a workspace using cursor pagination.

        The lite endpoint normally excludes archived projects; a 404 fallback to
        the full endpoint may include archived records because that API lacks the
        lite endpoint's server-side toggle. ``per_page`` is normalized to a safe default of 50 when omitted or null
        (and to Plane's 1-100 range). Pass the returned native ``next_cursor`` as
        ``cursor`` to continue. The lite endpoint is preferred; only HTTP 404
        falls back to the full endpoint (authorization errors are not swallowed).
        """
        client, workspace_slug = get_plane_client_context()
        safe_per_page = 50 if per_page is None else per_page
        params = ProjectLiteListQueryParams(
            cursor=cursor, per_page=safe_per_page, order_by=order_by, include_archived=False
        )
        try:
            return client.projects.list_lite(workspace_slug=workspace_slug, params=params)
        except HttpError as e:
            if e.status_code != 404:
                raise
            response = client.projects.list(workspace_slug=workspace_slug, params=params)
            return PaginatedProjectLiteResponse.model_validate(response.model_dump())

    @mcp.tool()
    def filter_projects(
        query: str | None = None,
        identifier: str | None = None,
        is_member: bool | None = None,
        archived: bool | None = None,
        lead_id: str | None = None,
        member_id: str | None = None,
        limit: int = 25,
        per_page: Annotated[int, Field(ge=1, le=100)] = 100,
        cursor: str | None = None,
        max_pages: Annotated[int, Field(ge=1, le=100)] = 10,
        order_by: str | None = None,
    ) -> dict[str, Any]:
        """
        Filter/search projects client-side across paginated project pages.

        Use this to find projects by exact identifier or search-like text matching
        on name, identifier, and description. Plane self-host project-lite exposes
        ordering, archived toggle, and cursor pagination but no rich server-side
        filters, so this tool scans pages and filters client-side.

        Args:
            query: Case-insensitive contains match over name, identifier, description.
            identifier: Exact project identifier match, case-insensitive (e.g. BAM).
            is_member: Match the full project serializer's membership flag. This
                intentionally uses Plane's full endpoint because lite serializers omit it.
            archived: False returns only active projects; True returns only archived;
                null includes both. The lite request includes archived records for
                True/null, then this tool filters archived_at client-side. No date
                range or timestamp conversion is performed.
            lead_id: Project lead user UUID; this uses the full endpoint because lite
                serializers omit it. A missing lead field is an error; explicit null
                means no lead and is a valid non-match for a supplied UUID.
            member_id: Project member UUID. Full responses must include a members
                or project_members array; an empty array is valid and means no match.
                Missing/null metadata raises an unsupported-filter error, not an empty
                result. CE project lists may not expose member arrays.
            limit: Maximum matching projects to return, clamped to 1-100; may be
                changed between continuation calls without changing filters.
            per_page: Projects fetched per scanned page, 1-100. Continuations must
                reuse the same filters and page size; opaque versioned cursors preserve
                unconsumed items within a page. Native Plane cursors are accepted initially.
            cursor: Optional starting cursor; malformed or mismatched opaque continuations
                are rejected. Use the returned cursor when has_more is true.
            max_pages: Maximum logical upstream pages in this call, 1-100 (default
                10). A lite 404 fallback adds a second HTTP request for that page;
                at most 2*max_pages data requests, excluding authentication.
            order_by: Sort before scanning, e.g. created_at, -created_at, name;
                continuation fingerprints include this ordering and workspace identity.

        Returns an envelope with results, count, total_scanned, pages_scanned,
        total_available, next_cursor, and has_more. Filtering is client-side and
        continuation cursors are opaque ``pmcp1`` tokens preserving intra-page
        offsets; use them unchanged. Native Plane cursors are accepted only as
        initial cursors. Malformed/mismatched cursors, repeated cursors, empty
        continuing pages, missing continuation or invalid intra-page offsets raise
        an error; max_pages bounds logical pages, not fallback attempts. The source is offset-based,
        not snapshot-isolated: concurrent edits may shift records between pages.
        Only 404 from lite falls back to full; authorization errors propagate.

        Returns:
            results: Matching projects (lite or full records depending on filters).
            total_available: Latest upstream total before local filters, not match count.
            total_scanned: Records fetched, including revisited pages on continuation.
            pages_scanned: Logical pages fetched; a lite/full fallback pair counts once.
            next_cursor: Cursor to pass back when has_more is true; empty at exhaustion.
            has_more: True if unconsumed records/pages remain, not necessarily matches.
        """
        client, workspace_slug = get_plane_client_context()
        safe_limit = max(1, min(limit, 100))
        safe_per_page = max(1, min(per_page, 100))
        safe_max_pages = max(1, min(max_pages, 100))

        def fetch_page(page_cursor: str | None) -> dict[str, Any]:
            params = ProjectLiteListQueryParams(
                cursor=page_cursor,
                per_page=safe_per_page,
                order_by=order_by,
                include_archived=archived,
            )
            # Lite serializers intentionally omit membership, lead, and members.
            # Use the full endpoint for those filters so omission cannot become a
            # false negative. The lite endpoint remains the inexpensive default.
            use_full = is_member is not None or lead_id is not None or member_id is not None
            try:
                if use_full:
                    # SDK Project models can discard serializer-only fields; retain raw JSON.
                    response = client.projects._get(
                        f"{workspace_slug}/projects", params=params.model_dump(exclude_none=True)
                    )
                else:
                    # Plane 1.4 expects include_archived on projects-lite (not archived).
                    raw_params = params.to_query_params()
                    raw_params["include_archived"] = archived is not False
                    response = client.projects._get(f"{workspace_slug}/projects-lite", params=raw_params)
            except HttpError as e:
                if use_full or e.status_code != 404:
                    raise
                response = client.projects._get(
                    f"{workspace_slug}/projects", params=params.model_dump(exclude_none=True)
                )
            return _project_list_payload(response)

        result = _filter_projects_from_pages(
            fetch_page=fetch_page,
            query=query,
            identifier=identifier,
            is_member=is_member,
            archived=archived,
            lead_id=lead_id,
            member_id=member_id,
            limit=safe_limit,
            max_pages=safe_max_pages,
            start_cursor=cursor,
            per_page=safe_per_page,
            order_by=order_by,
            workspace_identity=workspace_slug,
        )
        result["filter_note"] = (
            "Projects were filtered client-side after scanning Plane self-host project pages. "
            "Use next_cursor to continue scanning if has_more is true."
        )
        return result

    @mcp.tool()
    def create_project(
        name: str,
        identifier: str,
        description: str | None = None,
        project_lead: str | None = None,
        default_assignee: str | None = None,
        emoji: str | None = None,
        cover_image: str | None = None,
        module_view: bool | None = None,
        cycle_view: bool | None = None,
        issue_views_view: bool | None = None,
        page_view: bool | None = None,
        intake_view: bool | None = None,
        guest_view_all_features: bool | None = None,
        archive_in: int | None = None,
        close_in: int | None = None,
        timezone: str | None = None,
        external_source: str | None = None,
        external_id: str | None = None,
        is_issue_type_enabled: bool | None = None,
    ) -> Project:
        """Create a new project."""
        client, workspace_slug = get_plane_client_context()
        data = CreateProject(
            name=name,
            identifier=identifier,
            description=description,
            project_lead=project_lead,
            default_assignee=default_assignee,
            emoji=emoji,
            cover_image=cover_image,
            module_view=module_view,
            cycle_view=cycle_view,
            issue_views_view=issue_views_view,
            page_view=page_view,
            intake_view=intake_view,
            guest_view_all_features=guest_view_all_features,
            archive_in=archive_in,
            close_in=close_in,
            timezone=timezone if timezone in get_args(TimezoneEnum) else None,  # type: ignore[assignment]
            external_source=external_source,
            external_id=external_id,
            is_issue_type_enabled=is_issue_type_enabled,
        )
        return client.projects.create(workspace_slug=workspace_slug, data=data)

    @mcp.tool()
    def retrieve_project(project_id: str) -> Project:
        """Retrieve a project by ID."""
        client, workspace_slug = get_plane_client_context()
        return client.projects.retrieve(workspace_slug=workspace_slug, project_id=project_id)

    @mcp.tool()
    def update_project(
        project_id: str,
        name: str | None = None,
        description: str | None = None,
        project_lead: str | None = None,
        default_assignee: str | None = None,
        identifier: str | None = None,
        emoji: str | None = None,
        cover_image: str | None = None,
        network: int | None = None,
        module_view: bool | None = None,
        cycle_view: bool | None = None,
        issue_views_view: bool | None = None,
        page_view: bool | None = None,
        intake_view: bool | None = None,
        guest_view_all_features: bool | None = None,
        archive_in: int | None = None,
        close_in: int | None = None,
        timezone: str | None = None,
        external_source: str | None = None,
        external_id: str | None = None,
        is_issue_type_enabled: bool | None = None,
        is_time_tracking_enabled: bool | None = None,
        default_state: str | None = None,
        estimate: str | None = None,
    ) -> Project:
        """Update a project by ID."""
        client, workspace_slug = get_plane_client_context()
        data = UpdateProject(
            name=name,
            description=description,
            project_lead=project_lead,
            default_assignee=default_assignee,
            identifier=identifier,
            emoji=emoji,
            cover_image=cover_image,
            network=network,
            module_view=module_view,
            cycle_view=cycle_view,
            issue_views_view=issue_views_view,
            page_view=page_view,
            intake_view=intake_view,
            guest_view_all_features=guest_view_all_features,
            archive_in=archive_in,
            close_in=close_in,
            timezone=timezone if timezone in get_args(TimezoneEnum) else None,  # type: ignore[assignment]
            external_source=external_source,
            external_id=external_id,
            is_issue_type_enabled=is_issue_type_enabled,
            is_time_tracking_enabled=is_time_tracking_enabled,
            default_state=default_state,
            estimate=estimate,
        )
        return client.projects.update(workspace_slug=workspace_slug, project_id=project_id, data=data)

    @mcp.tool()
    def delete_project(project_id: str) -> None:
        """Delete a project by ID."""
        client, workspace_slug = get_plane_client_context()
        client.projects.delete(workspace_slug=workspace_slug, project_id=project_id)

    @mcp.tool()
    def manage_project_archive(project_id: str, archive: bool) -> None:
        """Archive or unarchive a project."""
        client, workspace_slug = get_plane_client_context()
        if archive:
            client.projects.archive(workspace_slug=workspace_slug, project_id=project_id)
        else:
            client.projects.unarchive(workspace_slug=workspace_slug, project_id=project_id)

    @mcp.tool()
    def get_project_members(
        project_id: str,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        display_name: str | None = None,
        role_slug: str | None = None,
        is_active: bool | None = None,
        is_bot: bool | None = None,
        cursor: str | None = None,
        per_page: int | None = 100,
        order_by: str | None = None,
    ) -> PaginatedProjectMemberResponse:
        """List members of a project."""
        client, workspace_slug = get_plane_client_context()
        params = MemberListQueryParams(
            first_name=first_name,
            last_name=last_name,
            email=email,
            display_name=display_name,
            role_slug=role_slug,
            is_active=is_active,
            is_bot=is_bot,
            cursor=cursor,
            per_page=per_page,
            order_by=order_by,
        )
        try:
            return client.projects.get_members_lite(workspace_slug=workspace_slug, project_id=project_id, params=params)
        except HttpError as e:
            if e.status_code != 404:
                raise
            members = client.projects.get_members(workspace_slug=workspace_slug, project_id=project_id)
            return PaginatedProjectMemberResponse.model_validate(paginated_payload(members))
