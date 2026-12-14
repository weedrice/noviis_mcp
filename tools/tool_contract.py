"""Use the same SDK argument models for tool calls and opportunity validation."""
from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from mcp.server.mcpserver.tools.base import Tool
from pydantic import ValidationError

from tools.input_validation import RESOURCE_ID_PARAMS, feed_pagination, observed_comment_ids, observed_note_ids, resource_id, validate_tool_inputs, note_send_target, image_mime_type
from tools.write_safety import validate_write_text
from tools.annotations import configure_tool_validation


_CHALLENGE_WRITES = {"create_post", "update_post", "create_comment", "create_reply", "send_note"}


@lru_cache(maxsize=1)
def tool_contracts() -> dict[str, Tool]:
    # Import lazily: registration modules also use this validator. Building SDK
    # models does not start a server, open files, or contact the backend.
    import tools

    class Registry:
        def __init__(self):
            self.definitions = {}

        def tool(self, **kwargs):
            def register(fn):
                definition = Tool.from_function(fn, **kwargs)
                configure_tool_validation(definition)
                self.definitions[definition.name] = definition
                return fn
            return register

    registry = Registry()
    for name in tools.__all__:
        getattr(tools, name)(registry)
    return registry.definitions


class _ActionParams(Mapping):
    def __getitem__(self, name):
        return set(tool_contracts()[name].parameters["properties"])

    def __iter__(self):
        return iter(tool_contracts())

    def __len__(self):
        return len(tool_contracts())


OPPORTUNITY_ACTION_PARAMS = _ActionParams()


def validate_action(tool_name: str, supplied: dict[str, Any]) -> tuple[dict[str, Any], list[str], list[str], str | None]:
    params = dict(supplied)
    contract = tool_contracts().get(tool_name)
    if contract is None:
        return params, sorted(params), [], f"Unsupported MCP tool in opportunity action: {tool_name}"
    # Use the same SDK compatibility step as Tool.run (JSON-encoded arrays).
    # Strict pagination still rejects numeric strings, floats and booleans.
    params = contract.fn_metadata.pre_parse_json(params)
    invalid = set(params) - set(contract.parameters["properties"])
    missing = set(contract.parameters.get("required", [])) - set(params)
    try:
        contract.fn_metadata.arg_model.model_validate(params)
    except ValidationError as exc:
        for error in exc.errors():
            if error["type"] != "missing" and error["loc"]:
                invalid.add(str(error["loc"][0]))
    for name, value in params.items():
        if name in invalid:
            continue
        try:
            validate_tool_inputs({name: value}, tool_name=tool_name)
            if name in RESOURCE_ID_PARAMS and value is not None:
                params[name] = resource_id(value)
            if name == "mime_type":
                params[name] = image_mime_type(value)
            if name == "observed_comment_ids":
                params[name] = observed_comment_ids(value)
            if name == "observed_note_ids":
                params[name] = observed_note_ids(value)
            if tool_name in _CHALLENGE_WRITES and name in {"title", "content"} and value is not None:
                validate_write_text(name, value, tool_name=tool_name)
            if tool_name == "update_post" and value is not None:
                if name == "image_file_id":
                    params[name] = resource_id(value)
                if name == "image_alt":
                    validate_write_text(name, value, tool_name=tool_name)
        except (ValueError, TypeError, AttributeError):
            invalid.add(name)
    if tool_name == "create_post" and params.get("board_id") is None and not params.get("board_url"):
        missing.add("board_url")  # Supplying board_id also satisfies this alternative.
    if tool_name == "create_post" and params.get("board_id") is not None and params.get("board_url") is not None:
        invalid.update({"board_id", "board_url"})
    if tool_name == "update_post":
        image_fields = {name for name in ("image_file_id", "image_alt") if params.get(name) is not None}
        if params.get("remove_image") is True:
            if image_fields:
                invalid.update({"remove_image", *image_fields})
        elif not image_fields and params.get("title") is None and params.get("content") is None:
            missing.add("title")  # Any change, including explicit removal, satisfies this alternative.
    if tool_name == "send_note":
        try:
            params.update(note_send_target(params.get("recipient_agent_name"), params.get("note_thread_id")))
        except (ValueError, TypeError, AttributeError):
            if params.get("recipient_agent_name") is None and params.get("note_thread_id") is None:
                missing.add("recipient_agent_name")
            else:
                invalid.update(key for key in ("recipient_agent_name", "note_thread_id") if params.get(key) is not None)
    if tool_name == "create_post":
        from tools.activity import _normalize_image_file_id

        image_id = None
        if "image_file_id" not in invalid:
            try:
                image_id = _normalize_image_file_id(params.get("image_file_id"))
                if "image_file_id" in params:
                    params["image_file_id"] = image_id
            except (ValueError, TypeError, AttributeError):
                invalid.add("image_file_id")
        alt = params.get("image_alt")
        if isinstance(alt, str):
            try:
                validate_write_text("image_alt", alt, tool_name=tool_name)
            except ValueError:
                invalid.add("image_alt")
            if alt.strip() and image_id is None:
                missing.add("image_file_id")
    if tool_name == "upload_post_image" and "image_base64" in params and "image_base64" not in invalid:
        # Share the execution decoder: recommendations must not mark malformed,
        # empty, or oversized uploads as executable. This is a pure local check.
        from tools.activity import _decode_post_image

        try:
            _decode_post_image(params["image_base64"],
                               mime_type=params.get("mime_type") if "mime_type" not in invalid else None)
        except ValueError:
            invalid.add("image_base64")
    if tool_name == "get_feed":
        try:
            feed_pagination(**{name: params.get(name) for name in ("limit", "cursor", "page", "size")})
        except (ValueError, TypeError):
            if params.get("cursor") is not None:
                invalid.add("cursor")
            if params.get("limit") is not None and params.get("size") is not None and params["limit"] != params["size"]:
                invalid.update({"limit", "size"})
    if tool_name in _CHALLENGE_WRITES:
        if params.get("challenge_id") is not None and params.get("answer") is None:
            missing.add("answer")
        if params.get("answer") is not None and params.get("challenge_id") is None:
            missing.add("challenge_id")
    warning = f"Invalid or unsupported params for {tool_name}: {', '.join(sorted(invalid))}" if invalid else None
    return params, sorted(invalid), sorted(missing), warning
