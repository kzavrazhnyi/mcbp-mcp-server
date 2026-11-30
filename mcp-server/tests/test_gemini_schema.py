"""Gemini compatibility of every tool `inputSchema` as the server emits it over `tools/list`.

Gemini-based MCP clients (Gemini CLI, Google ADK, google-genai SDK) translate tool schemas into
function declarations, which accept only an OpenAPI-3.0 subset of JSON Schema. A schema using a
construct outside that subset is rejected (HTTP 400 for the whole request) or silently mangled.
The schemas are taken from the in-memory `Client.list_tools()` — exactly what a client receives —
for both inventories (read-only and `MCP_ALLOW_WRITE`). Offline: mock `MCBPClient`, no network.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from mcbp_core.client import ConnectionConfig, MCBPClient
from mcbp_core.tools import tool_specs
from mcp import Client
from mcp.server import Server

from mcbp_mcp_server.registry import make_on_call_tool, make_on_list_tools
from mcbp_mcp_server.server import AppContext

_FORBIDDEN_KEYS = ("$ref", "$defs", "definitions", "anyOf", "oneOf", "allOf",
                   "additionalProperties", "const", "examples", "$schema")
_ALLOWED_FORMATS = {"enum", "date-time"}
_PY_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,), "boolean": (bool,), "object": (dict,), "array": (list,),
    "integer": (int,), "number": (int, float),
}


def _mock_server(allow_write: bool) -> Server[AppContext]:
    @asynccontextmanager
    async def _lifespan(server: Server[AppContext]) -> AsyncIterator[AppContext]:
        client = MCBPClient(ConnectionConfig(mock=True))
        await client.startup()
        try:
            yield AppContext(client=client, allow_write=allow_write)
        finally:
            await client.shutdown()

    return Server("mcbp-ai-gemini-test", lifespan=_lifespan,
                  on_list_tools=make_on_list_tools(allow_write),
                  on_call_tool=make_on_call_tool(allow_write))


def _default_matches(type_: str, value: Any) -> bool:
    if type_ in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _PY_TYPES.get(type_, (object,)))


def _violations(node: Any, path: str) -> Iterator[tuple[str, str]]:
    """Yields `(construct, json_path)` for every Gemini-incompatible construct under `node`."""
    if not isinstance(node, dict):
        return
    for key in _FORBIDDEN_KEYS:
        if key in node:
            yield key, f"{path}.{key}"
    type_ = node.get("type")
    if isinstance(type_, list):
        yield "type-list", f"{path}.type"
    if type_ == "array" and "items" not in node:
        yield "array-without-items", path
    fmt = node.get("format")
    if fmt is not None and fmt not in _ALLOWED_FORMATS:
        yield f"format={fmt}", f"{path}.format"
    if "default" in node and isinstance(type_, str) and not _default_matches(type_, node["default"]):
        yield "default-type-mismatch", f"{path}.default"
    if "enum" in node and not all(isinstance(v, str) for v in node["enum"]):
        yield "non-string-enum", f"{path}.enum"
    props = node.get("properties")
    if isinstance(props, dict):
        for name in node.get("required", []):
            if name not in props:
                yield "required-not-in-properties", f"{path}.required[{name}]"
        for name, sub in props.items():
            yield from _violations(sub, f"{path}.properties.{name}")
    if "items" in node:
        yield from _violations(node["items"], f"{path}.items")
    for key in ("anyOf", "oneOf", "allOf"):
        for i, sub in enumerate(node.get(key) or []):
            yield from _violations(sub, f"{path}.{key}[{i}]")
    for key in ("$defs", "definitions"):
        for name, sub in (node.get(key) or {}).items():
            yield from _violations(sub, f"{path}.{key}.{name}")


@pytest.mark.parametrize("allow_write", [False, True], ids=["read_only", "with_write"])
async def test_every_input_schema_is_gemini_compatible(allow_write: bool):
    async with Client(_mock_server(allow_write)) as client:
        result = await client.list_tools()
    tools = result.tools
    assert [t.name for t in tools] == [
        s.name for s in tool_specs(surface="mcp", include_write=allow_write)
    ]
    assert tools, "empty inventory would make this test vacuous"
    problems = [
        f"{tool.name}: {construct} at {where}"
        for tool in tools
        for construct, where in _violations(tool.input_schema, "$")
    ]
    assert not problems, "Gemini-incompatible schema constructs:\n" + "\n".join(problems)


def test_checker_flags_every_listed_construct():
    """The walker itself must catch each construct, or a green run above proves nothing."""
    bad = {
        "type": "object", "$schema": "x", "additionalProperties": False, "required": ["ghost"],
        "$defs": {"D": {"type": "string"}},
        "properties": {
            "r": {"$ref": "#/$defs/D"},
            "n": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "o": {"oneOf": [{"type": "string"}]}, "a": {"allOf": [{"type": "string"}]},
            "t": {"type": ["string", "null"]}, "arr": {"type": "array"},
            "c": {"const": 1}, "f": {"type": "string", "format": "uuid"},
            "d": {"type": "integer", "default": "5"}, "e": {"type": "string", "examples": ["x"]},
            "en": {"type": "integer", "enum": [1, 2]},
            "ok": {"type": "string", "format": "date-time", "title": "fine"},
        },
    }
    found = {c for c, _ in _violations(bad, "$")}
    assert found == {"$schema", "additionalProperties", "required-not-in-properties", "$defs",
                     "$ref", "anyOf", "oneOf", "allOf", "type-list", "array-without-items",
                     "const", "format=uuid", "default-type-mismatch", "examples",
                     "non-string-enum"}
