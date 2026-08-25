"""Nullable unions must be flattened out of the advertised schema.

Microsoft 365 Copilot's orchestrator rejects `anyOf: [X, {"type": "null"}]` during
its own parameter validation and never dispatches the call. Teams rejects it
outright. Every Max skill parameter is is_required=False, so pydantic emits such a
union for all of them unless we rewrite it.
"""
from typing import Optional

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from mcp_server.tool_registry import _flatten_nullable_schema


def _mcp_with_tool(fn, name):
    mcp = FastMCP("test")
    mcp.add_tool(fn, name=name, description=name)
    return mcp


def _props(mcp, name):
    return mcp._tool_manager._tools[name].parameters["properties"]


def test_nullable_union_is_replaced_by_its_non_null_branch():
    async def tool(growth_type: Optional[str] = None):
        return "ok"

    mcp = _mcp_with_tool(tool, "trend")
    assert "anyOf" in _props(mcp, "trend")["growth_type"]  # pydantic's default shape

    _flatten_nullable_schema(mcp, "trend")

    prop = _props(mcp, "trend")["growth_type"]
    assert "anyOf" not in prop
    assert prop["type"] == "string"


def test_array_item_types_survive_flattening():
    async def tool(metrics: Optional[list[str]] = None):
        return "ok"

    mcp = _mcp_with_tool(tool, "breakout")
    _flatten_nullable_schema(mcp, "breakout")

    prop = _props(mcp, "breakout")["metrics"]
    assert "anyOf" not in prop
    assert prop["type"] == "array"
    # Regression guard for PR #19: array params must keep `items`.
    assert prop["items"] == {"type": "string"}


def test_description_hoisted_to_the_wrapper_is_preserved():
    async def tool(growth_type: Optional[str] = Field(None, description="growth")):
        return "ok"

    mcp = _mcp_with_tool(tool, "described")
    _flatten_nullable_schema(mcp, "described")

    assert _props(mcp, "described")["growth_type"]["description"] == "growth"


def test_null_default_is_dropped_but_real_default_is_kept():
    async def tool(a: Optional[str] = None, b: Optional[str] = "P/P"):
        return "ok"

    mcp = _mcp_with_tool(tool, "defaults")
    _flatten_nullable_schema(mcp, "defaults")

    props = _props(mcp, "defaults")
    # `default: null` contradicts a now non-nullable type -- the key must be gone,
    # not merely null (.get() would pass either way).
    assert "default" not in props["a"]
    assert props["b"]["default"] == "P/P"


def test_non_nullable_and_multi_branch_unions_are_left_alone():
    async def tool(required: str, three: "int | str | None" = None):
        return "ok"

    mcp = _mcp_with_tool(tool, "untouched")
    before = dict(_props(mcp, "untouched")["three"])
    _flatten_nullable_schema(mcp, "untouched")

    props = _props(mcp, "untouched")
    assert props["required"]["type"] == "string"       # never had a union
    assert props["three"] == before                    # 3 branches -> not our case


def test_missing_tool_does_not_raise():
    _flatten_nullable_schema(FastMCP("test"), "nope")  # logs a warning, returns
