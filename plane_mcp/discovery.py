"""Compact MCP discovery without changing tool execution or input contracts."""

from collections.abc import Sequence

from fastmcp.server.transforms import Transform
from fastmcp.tools.base import Tool
from mcp.types import ToolAnnotations


class CompactToolSchemas(Transform):
    """Omit optional output schemas from tools/list, not from execution.

    Descriptions and input schemas remain the source of agent-facing behavior.
    Clients still receive structuredContent, but cannot validate it using an
    advertised outputSchema. Set PLANE_MCP_COMPACT_SCHEMAS=false to opt out.
    """

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [
            tool.model_copy(
                update={
                    "output_schema": None,
                    "parameters": self._compact_schema(tool.parameters),
                }
            )
            for tool in tools
        ]

    @classmethod
    def _compact_schema(cls, schema: dict) -> dict:
        """Remove redundant JSON Schema metadata from the advertised input schema."""
        result = {}
        for key, value in schema.items():
            if key == "title" and isinstance(value, str):
                continue
            if key == "properties" and isinstance(value, dict):
                result[key] = {name: cls._compact_schema(prop) for name, prop in value.items()}
            elif key == "$defs" and isinstance(value, dict):
                result[key] = {name: cls._compact_schema(definition) for name, definition in value.items()}
            elif key in {"items", "additionalProperties"} and isinstance(value, dict):
                result[key] = cls._compact_schema(value)
            elif key == "anyOf" and isinstance(value, list):
                result[key] = [cls._compact_schema(entry) if isinstance(entry, dict) else entry for entry in value]
            else:
                result[key] = value

        props = result.get("properties")
        required = set(result.get("required", []))
        if isinstance(props, dict):
            for name, prop in props.items():
                variants = prop.get("anyOf")
                if (
                    prop.get("default", object()) is None
                    and isinstance(variants, list)
                    and len(variants) == 2
                    and sum(variant.get("type") == "null" for variant in variants if isinstance(variant, dict)) == 1
                ):
                    value_schema = next(v for v in variants if v.get("type") != "null")
                    description = prop.get("description")
                    prop.clear()
                    prop.update(value_schema)
                    if description is not None:
                        prop["description"] = description
                if prop.get("default", object()) is None and name not in required:
                    prop.pop("default", None)
        return result


class ToolPolicy(Transform):
    """Apply annotations and block writes consistently in discovery and execution."""

    def __init__(self, read_only: bool):
        self.read_only = read_only

    @staticmethod
    def is_write(name: str) -> bool:
        return name.startswith(("create_", "update_", "delete_", "manage_", "upload_"))

    def annotate(self, tool: Tool) -> Tool:
        read = not self.is_write(tool.name)
        destructive = tool.name.startswith("delete_") or tool.name == "manage_project_archive"
        return tool.model_copy(
            update={
                "annotations": ToolAnnotations(
                    readOnlyHint=read,
                    destructiveHint=destructive,
                    idempotentHint=read or destructive or tool.name.startswith("update_"),
                )
            }
        )

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        return [self.annotate(t) for t in tools if not self.read_only or not self.is_write(t.name)]

    async def get_tool(self, name, call_next, *, version=None):
        if self.read_only and self.is_write(name):
            return None
        tool = await call_next(name, version=version)
        return self.annotate(tool) if tool else None
