"""Compact MCP discovery without changing tool execution or input contracts."""

from collections.abc import Sequence

from fastmcp.server.transforms import Transform
from fastmcp.tools.base import Tool


class CompactToolSchemas(Transform):
    """Omit optional output schemas from tools/list, not from execution.

    Descriptions and input schemas remain the source of agent-facing behavior.
    Clients still receive structuredContent, but cannot validate it using an
    advertised outputSchema. Set PLANE_MCP_COMPACT_SCHEMAS=false to opt out.
    """

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [tool.model_copy(update={"output_schema": None}) for tool in tools]
