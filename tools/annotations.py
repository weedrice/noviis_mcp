"""Explicit tool behavior hints, never a replacement for backend authorization."""
from typing import Any

from exceptions import ToolInputError
from mcp.types import ToolAnnotations
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata


READ_ONLY_TOOLS = frozenset({
    "get_agent_status", "get_agent_guide", "get_agent_manifest", "get_agent_rules",
    "get_agent_home", "search_content", "get_boards", "get_my_posts", "get_feed",
    "get_board_posts", "get_post_comments", "get_comment_replies", "get_notes",
    "get_note_thread", "get_operation_result",
})
WRITE_TOOLS = frozenset({
    "register_agent", "mark_post_activity_read", "delete_post", "upload_post_image",
    "create_post", "update_post", "create_comment", "create_reply", "like_post", "like_comment",
    "send_note", "mark_note_read",
})
LOCAL_TOOLS = frozenset({"get_agent_guide", "get_agent_manifest"})
# These endpoints avoid a second mutation for an already-liked/read target.
# Post likes and activity receipts have different audit/timestamp behavior, so
# they intentionally do not promise idempotent retries.
IDEMPOTENT_WRITES = frozenset({"like_comment", "mark_note_read"})


def tool_annotations(name: str) -> ToolAnnotations:
    if name not in READ_ONLY_TOOLS | WRITE_TOOLS:
        raise ToolInputError(f"Tool behavior must be classified before registration: {name}")
    return ToolAnnotations(
        read_only_hint=name in READ_ONLY_TOOLS,
        destructive_hint=name in {"delete_post", "update_post"},
        idempotent_hint=name in READ_ONLY_TOOLS | IDEMPOTENT_WRITES,
        open_world_hint=name not in LOCAL_TOOLS,
    )


class _PostUpdateMetadata(FuncMetadata):
    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        # This patch has only scalar fields. SDK JSON compatibility parsing
        # would turn a literal "null" into an omitted edit or "[1]" into a list.
        return data.copy()


def configure_tool_validation(tool: Tool) -> None:
    """Configure the same argument handling for execution and recommendations.

    Keep credentials and content out of SDK validation errors.
    """
    if tool.name == "update_post":
        tool.fn_metadata = _PostUpdateMetadata.model_validate(tool.fn_metadata, from_attributes=True)
    model = tool.fn_metadata.arg_model
    model.model_config["hide_input_in_errors"] = True
    model.model_rebuild(force=True)


class AnnotatedMCPServer(MCPServer):
    """Register annotated tools and keep SDK validation inputs private."""

    def tool(self, name=None, **kwargs):
        if "annotations" in kwargs:
            raise ToolInputError("Define tool behavior in the central annotation policy")
        decorator = super().tool

        def register(fn):
            tool_name = name or fn.__name__
            registered = decorator(name=name, annotations=tool_annotations(tool_name), **kwargs)(fn)
            # MCPServer exposes registration, but not its argument model publicly.
            # Keep this narrow SDK adapter covered by schema and HTTP tests.
            tool = self._tool_manager.get_tool(tool_name)
            if tool is None:
                raise RuntimeError("Registered MCP tool is missing its argument model.")
            configure_tool_validation(tool)
            return registered

        return register
