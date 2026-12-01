from __future__ import annotations
# ruff: noqa: E402

# OpenTelemetry must be configured before FastMCP is imported so the
# TracerProvider is in place when FastMCP's instrumentation hooks initialise.
# configure() is a safe no-op when OTEL_EXPORTER_OTLP_ENDPOINT is absent.
# Docs: https://gofastmcp.com/servers/telemetry#programmatic-configuration
from .telemetry import configure as _configure_telemetry
_configure_telemetry()

import logging

import pydantic_core
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import CallNext, MiddlewareContext
from fastmcp.server.middleware.error_handling import ErrorHandlingMiddleware
from fastmcp.server.middleware.logging import StructuredLoggingMiddleware
from fastmcp.server.middleware.rate_limiting import SlidingWindowRateLimitingMiddleware
from fastmcp.server.middleware.response_limiting import ResponseLimitingMiddleware
from fastmcp.server.middleware.timing import TimingMiddleware
from fastmcp.tools.base import ToolResult
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from .auth_provider import auth
from .config import settings
from .tools.buckets import buckets_router
from .tools.groups import groups_router
from .tools.me import me_router
from .tools.plans import plans_router
from .tools.tasks import tasks_router
from .tools.users import users_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP(
    "Microsoft Planner MCP",
    auth=auth,
    instructions=(
        "MCP server for Microsoft Planner. "
        "Authenticate with your Microsoft account to read and manage Planner tasks."
    ),
    mask_error_details=True,
    version="0.4.2",
    # Forward ctx.info() / ctx.debug() log messages to MCP clients at INFO
    # level and above. Without this, tool-level ctx.info() calls are silently
    # suppressed even though the tools emit them. Clients (Claude, MCP
    # Inspector) display these as real-time progress messages alongside tool
    # results.
    # Docs: https://gofastmcp.com/servers/logging
    client_log_level="info",
)

# --- Middleware stack (order matters: first added = outermost = runs first on
#     the way in and last on the way out) ---
# Docs: https://gofastmcp.com/servers/middleware#built-in-middleware

class ResponseSizeLimitMiddleware(ResponseLimitingMiddleware):
    """ResponseLimitingMiddleware that returns a tool error instead of truncating."""

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> ToolResult:
        result = await call_next(context)
        # Every tool here has an output schema, so its result must carry
        # structuredContent. The parent truncates to text only: clients reject
        # that ("Tool has an output schema but did not return structured
        # content") and the text is JSON cut mid-object. A tool error needs no
        # structured content and tells the model how to ask for less.
        # Docs: https://modelcontextprotocol.io/specification/2025-06-18/server/tools#structured-content
        # Measure the data once: a result with structuredContent also carries
        # the same data as JSON text in content, so measuring the whole
        # ToolResult would trip at about half of max_size.
        payload = result.structured_content if result.structured_content is not None else result.content
        size = len(pydantic_core.to_json(payload, fallback=str))
        if size > self.max_size:
            tool = context.message.name
            logger.warning("Tool %r response is %d bytes, over the %d-byte limit", tool, size, self.max_size)
            raise ToolError(
                f"{tool} returned {size:,} bytes, over the {self.max_size:,}-byte limit. "
                "Narrow the request with select, filter, search or top, where the tool has them."
            )
        return result


# Rejects tool responses whose data exceeds 500 KB. Microsoft Graph list
# endpoints (list_tasks, list_my_tasks) can return very large payloads when a
# plan has many tasks with full field sets. Without this, an oversized response
# can overflow the LLM's context window, causing the client to error or
# silently drop content. Added first (outermost) so its ToolError reaches the
# client as-is: inside ErrorHandlingMiddleware it would become "Internal
# error: ..." and be logged at ERROR with a traceback, though it is an
# expected, user-driven condition (logged above at WARNING instead).
# Docs: https://gofastmcp.com/servers/middleware#response-limiting
mcp.add_middleware(ResponseSizeLimitMiddleware(max_size=500_000))

# Catches any unhandled exception from all downstream middleware and tools,
# logs the full stack trace server-side, and converts it to a clean MCP error
# response. Without this, an unexpected exception in a tool (e.g. a Graph SDK
# bug or a network blip) would propagate as an unformatted 500 and may crash
# the request context entirely.
# Docs: https://gofastmcp.com/servers/middleware#error-handling
mcp.add_middleware(ErrorHandlingMiddleware(include_traceback=True))

def _rate_limit_key(context: MiddlewareContext) -> str:
    """Rate-limit bucket for a request: the signed-in Entra user (oid claim)."""
    # Without a key function the middleware counts every request under one
    # "global" key, so one user's agent uses up the limit for all users.
    # Docs: https://gofastmcp.com/servers/middleware#rate-limiting
    token = get_access_token()
    claims = token.claims if token is not None else {}
    return str(claims.get("oid") or claims.get("sub") or "anonymous")


# Enforces a configurable sliding-window rate limit per signed-in user. LLM agents can
# fan out tool calls rapidly (e.g. fetching details for every task in a plan).
# This stops one runaway agent from eating the Microsoft Graph throttling quota
# (10,000 req/10min per tenant). It is not a server-wide cap: total traffic is
# up to (active users x RATE_LIMIT_MAX_REQUESTS), per server instance.
# Docs: https://gofastmcp.com/servers/middleware#rate-limiting
mcp.add_middleware(SlidingWindowRateLimitingMiddleware(
    max_requests=settings.RATE_LIMIT_MAX_REQUESTS,
    window_minutes=settings.RATE_LIMIT_WINDOW_MINUTES,
    get_client_id=_rate_limit_key,
))

# Records wall-clock duration for every MCP operation and emits it to the log.
# Useful for spotting which Graph API calls are slow (e.g. list_tasks
# paginating a large plan). Without this there is no observability into latency
# and slow requests are invisible until users complain.
# Docs: https://gofastmcp.com/servers/middleware#timing
mcp.add_middleware(TimingMiddleware())

# Emits one structured JSON log line per request/response — method, status,
# timing, and client info. Placed after TimingMiddleware so the log record
# includes the duration. Without this, the only logs are the basicConfig lines
# from uvicorn and the Python root logger, which are hard to query in Docker
# log aggregators (Datadog, CloudWatch, etc.).
# Docs: https://gofastmcp.com/servers/middleware#logging
mcp.add_middleware(StructuredLoggingMiddleware())

mcp.mount(me_router)
mcp.mount(groups_router)
mcp.mount(plans_router)
mcp.mount(tasks_router)
mcp.mount(buckets_router)
mcp.mount(users_router)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    return JSONResponse({"status": "healthy", "service": mcp.name, "version": mcp.version})


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
async def oauth_protected_resource_root(request: Request) -> RedirectResponse:
    # Some OAuth clients (e.g. MCP Inspector) request the root path; redirect
    # to the FastMCP-managed path that carries the actual metadata.
    return RedirectResponse(
        url="/.well-known/oauth-protected-resource/mcp", status_code=301
    )


# ASGI app — used by uvicorn in production: uvicorn src.server:app
app = mcp.http_app(
    stateless_http=True,
    middleware=[
        Middleware(
            CORSMiddleware,
            allow_origins=settings.ALLOWED_ORIGINS,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["mcp-protocol-version", "mcp-session-id", "Authorization", "Content-Type"],
            expose_headers=["mcp-session-id"],
        )
    ],
)

if __name__ == "__main__":
    mcp.run(
        transport="http",
        host="0.0.0.0",
        port=8000,
        stateless_http=True,
    )
