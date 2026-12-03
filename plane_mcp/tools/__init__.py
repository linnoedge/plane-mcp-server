"""Tools for Plane MCP Server."""

import os

from fastmcp import FastMCP

from plane_mcp.tools.cycles import register_cycle_tools
from plane_mcp.tools.initiatives import register_initiative_tools
from plane_mcp.tools.intake import register_intake_tools
from plane_mcp.tools.labels import register_label_tools
from plane_mcp.tools.modules import register_module_tools
from plane_mcp.tools.pages import register_page_tools
from plane_mcp.tools.projects import register_project_tools
from plane_mcp.tools.states import register_state_tools
from plane_mcp.tools.users import register_user_tools
from plane_mcp.tools.weekly_report import register_weekly_report_tools
from plane_mcp.tools.work_item_activities import register_work_item_activity_tools
from plane_mcp.tools.work_item_attachments import register_work_item_attachment_tools
from plane_mcp.tools.work_item_comments import register_work_item_comment_tools
from plane_mcp.tools.work_item_links import register_work_item_link_tools
from plane_mcp.tools.work_item_properties import register_work_item_property_tools
from plane_mcp.tools.work_item_relations import register_work_item_relation_tools
from plane_mcp.tools.work_item_types import register_work_item_type_tools
from plane_mcp.tools.work_items import register_work_item_tools
from plane_mcp.tools.workspaces import register_workspace_tools


def register_tools(mcp: FastMCP) -> None:
    """Register supported self-host tools with the MCP server."""
    groups = {
        "core": (
            register_project_tools,
            register_work_item_tools,
            register_state_tools,
            register_label_tools,
            register_user_tools,
            register_workspace_tools,
        ),
        "activities": (register_work_item_activity_tools,),
        "collab": (
            register_work_item_comment_tools,
            register_work_item_link_tools,
            register_work_item_relation_tools,
            register_work_item_attachment_tools,
        ),
        "planning": (
            register_cycle_tools,
            register_module_tools,
            register_page_tools,
            register_intake_tools,
            register_initiative_tools,
            register_work_item_type_tools,
            register_work_item_property_tools,
        ),
        "report": (register_weekly_report_tools,),
    }
    selected = {name.strip().lower() for name in os.getenv("PLANE_MCP_TOOLSETS", "all").split(",")}
    unknown = selected - groups.keys() - {"all"}
    if unknown:
        raise ValueError(
            f"Unknown PLANE_MCP_TOOLSETS: {', '.join(sorted(unknown))}. Valid names: all, {', '.join(groups)}"
        )
    for name, registrations in groups.items():
        if "all" in selected or name in selected:
            for register in registrations:
                register(mcp)
