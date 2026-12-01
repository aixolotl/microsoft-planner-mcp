"""Unit tests for the response-size middleware registered in src/server.py."""

from __future__ import annotations

import logging

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.middleware.rate_limiting import SlidingWindowRateLimitingMiddleware

from src.server import ResponseSizeLimitMiddleware, mcp

LIMIT = next(m for m in mcp.middleware if isinstance(m, ResponseSizeLimitMiddleware)).max_size


def make_server() -> FastMCP:
    # A throwaway server with the middleware stack src.server registers, in the
    # same order, so the test sees what a client gets, without Graph or auth.
    server = FastMCP("size-limit-test")
    for middleware in mcp.middleware:
        if isinstance(middleware, SlidingWindowRateLimitingMiddleware):
            middleware.limiters.clear()
        server.add_middleware(middleware)

    @server.tool
    def get_blob(size: int) -> dict:
        return {"data": "x" * size}

    @server.tool
    def get_text(size: int) -> str:  # no output schema
        return "x" * size

    return server


# ---------------------------------------------------------------------------
# Tests: oversized responses
# ---------------------------------------------------------------------------


async def test_oversized_response_is_a_tool_error_with_a_hint(caplog):
    # Before: the response was truncated to text without structuredContent,
    # which MCP clients reject for a tool with an output schema.
    async with Client(make_server()) as client:
        with caplog.at_level(logging.WARNING):
            result = await client.call_tool("get_blob", {"size": LIMIT}, raise_on_error=False)

    assert result.is_error
    assert result.content[0].text == (
        f"get_blob returned {LIMIT + 11:,} bytes, over the {LIMIT:,}-byte limit. "
        "Narrow the request with select, filter, search or top, where the tool has them."
    )
    # An expected condition: one WARNING naming the tool, no ERROR traceback.
    assert [r.levelno for r in caplog.records if "over the" in r.getMessage()] == [logging.WARNING]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_data_just_under_the_limit_is_returned_whole():
    # The data is counted once, although the result carries it twice
    # (structuredContent plus the same JSON as text).
    size = LIMIT - 11  # {"data":"..."} is 11 bytes of overhead
    async with Client(make_server()) as client:
        result = await client.call_tool("get_blob", {"size": size})

    assert result.structured_content == {"data": "x" * size}


async def test_tool_without_output_schema_is_limited_too():
    async with Client(make_server()) as client:
        result = await client.call_tool("get_text", {"size": LIMIT}, raise_on_error=False)

    assert result.is_error
    assert "get_text returned" in result.content[0].text


async def test_response_under_the_limit_is_unchanged():
    async with Client(make_server()) as client:
        result = await client.call_tool("get_blob", {"size": 3})

    assert result.structured_content == {"data": "xxx"}
    assert result.content[0].text == '{"data":"xxx"}'
