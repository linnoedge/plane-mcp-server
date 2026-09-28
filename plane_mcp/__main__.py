"""Main entry point for the Plane MCP Server."""

import json
import logging
import os
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from enum import Enum

import uvicorn
from fastmcp.server.dependencies import get_access_token
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.routing import Mount

from plane_mcp.client import close_plane_clients
from plane_mcp.server import get_header_mcp, get_oauth_mcp, get_stdio_mcp

LOG_USER_INFO: bool = os.getenv("LOG_USER_INFO", "").lower() == "true"


class UserContextFilter(logging.Filter):
    """Attach authenticated user/workspace context to every log record.

    Pulls the current request's access token via FastMCP's dependency, which
    returns None (never raises) outside a request context — so startup logs fall
    back to environment config and otherwise carry no user info.

    Always logs the opaque user id (sub claim) and the workspace slug; neither is
    PII. The display name IS PII and is only included when LOG_USER_INFO=true.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        user_id = None
        display_name = None
        workspace_slug = None
        try:
            token = get_access_token()
            if token:
                user_id = token.claims.get("sub")
                workspace_slug = token.claims.get("workspace_slug")
                if LOG_USER_INFO:
                    display_name = token.claims.get("display_name")
        except Exception as exc:
            # Never let logging enrichment break a request, but leave a signal.
            record.user_context_enrichment_error = type(exc).__name__
        record.user_id = user_id
        record.display_name = display_name
        # stdio mode has no token; fall back to the configured workspace.
        record.workspace_slug = workspace_slug or os.getenv("PLANE_WORKSPACE_SLUG") or None
        return True


class JSONFormatter(logging.Formatter):
    """JSON log formatter for structured logging (Datadog, ELK, etc.)."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
        }
        # The logging middleware emits a JSON object as its log message. Promote
        # those keys to top-level fields (event, method, tool, duration_ms, ...)
        raw_message = record.getMessage()
        try:
            parsed = json.loads(raw_message)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            log_entry.update(parsed)
        else:
            log_entry["message"] = raw_message
        user_id = getattr(record, "user_id", None)
        if user_id:
            log_entry["user_id"] = user_id
        workspace_slug = getattr(record, "workspace_slug", None)
        if workspace_slug:
            log_entry["workspace_slug"] = workspace_slug
        display_name = getattr(record, "display_name", None)
        if display_name:
            log_entry["display_name"] = display_name
        err = getattr(record, "user_context_enrichment_error", None)
        if err:
            log_entry["user_context_enrichment_error"] = err
        if record.exc_info and record.exc_info[1]:
            log_entry["error"] = str(record.exc_info[1])
            log_entry["error_type"] = type(record.exc_info[1]).__name__
        return json.dumps(log_entry)


def configure_json_logging():
    """Replace FastMCP's Rich handlers with a JSON formatter on the fastmcp logger."""
    fastmcp_logger = logging.getLogger("fastmcp")

    # Remove all existing handlers (Rich)
    for handler in fastmcp_logger.handlers[:]:
        fastmcp_logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JSONFormatter())
    handler.addFilter(UserContextFilter())
    fastmcp_logger.addHandler(handler)
    fastmcp_logger.setLevel(logging.INFO)
    fastmcp_logger.propagate = False


configure_json_logging()

logger = logging.getLogger("fastmcp.plane_mcp")


class ServerMode(Enum):
    STDIO = "stdio"
    SSE = "sse"
    HTTP = "http"


def build_http_app(server_mode: ServerMode = ServerMode.HTTP) -> Starlette:
    """Build only the requested authentication/transport apps.

    The historical all-transports deployment remains the default. Single-user
    self-hosts can select PLANE_MCP_HTTP_AUTH=api-key without configuring OAuth.
    PLANE_MCP_ENABLE_SSE defaults to true only for legacy `all`/`sse` mode.
    """
    auth_mode = os.getenv("PLANE_MCP_HTTP_AUTH", "all").lower()
    if auth_mode not in {"all", "api-key", "oauth"}:
        raise ValueError("PLANE_MCP_HTTP_AUTH must be all, api-key, or oauth")
    default_sse = server_mode == ServerMode.SSE or auth_mode == "all"
    enable_sse = os.getenv("PLANE_MCP_ENABLE_SSE", str(default_sse)).lower() == "true"
    if auth_mode == "api-key" and (enable_sse or server_mode == ServerMode.SSE):
        raise ValueError("Legacy SSE requires OAuth; select HTTP api-key mode without SSE")
    prefix = os.getenv("MCP_PATH_PREFIX", "").rstrip("/")
    if prefix and not prefix.startswith("/"):
        raise ValueError("MCP_PATH_PREFIX must start with /")

    apps = []
    closers = []
    routes = []
    well_known_routes = []
    if auth_mode in {"all", "oauth"}:
        oauth_mcp = get_oauth_mcp(prefix + "/http")
        oauth_app = oauth_mcp.http_app(stateless_http=True)
        apps.append(oauth_app)
        well_known_routes.extend(oauth_mcp.auth.get_well_known_routes(mcp_path="/mcp"))
    if auth_mode in {"all", "api-key"}:
        header_mcp = get_header_mcp()
        header_app = header_mcp.http_app(stateless_http=True)
        apps.append(header_app)
        closers.append(header_mcp.auth.aclose)
        # The more specific path must precede the /http mount.
        routes.append(Mount(prefix + "/http/api-key", app=header_app))
    if auth_mode in {"all", "oauth"}:
        routes.append(Mount(prefix + "/http", app=oauth_app))
    if enable_sse:
        sse_mcp = get_oauth_mcp(prefix)
        sse_app = sse_mcp.http_app(transport="sse")
        apps.append(sse_app)
        well_known_routes.extend(sse_mcp.auth.get_well_known_routes(mcp_path="/sse"))
        routes.append(Mount(prefix or "/", app=sse_app))

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with AsyncExitStack() as stack:
                for child in apps:
                    await stack.enter_async_context(child.lifespan(child))
                yield
        finally:
            # Child lifespans stop serving calls before shared transports close.
            try:
                for close in closers:
                    await close()
            finally:
                close_plane_clients()

    app = Starlette(routes=[*well_known_routes, *routes], lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    return app


def main() -> None:
    """Run the MCP server."""
    server_mode = ServerMode.STDIO
    if len(sys.argv) > 1:
        server_mode = ServerMode(sys.argv[1])

    if server_mode == ServerMode.STDIO:
        # Validate API_KEY and PLANE_WORKSPACE_SLUG are set
        if not os.getenv("PLANE_API_KEY"):
            raise ValueError("PLANE_API_KEY is not set")
        if not os.getenv("PLANE_WORKSPACE_SLUG"):
            raise ValueError("PLANE_WORKSPACE_SLUG is not set")

        try:
            get_stdio_mcp().run()
        finally:
            close_plane_clients()
        return

    if server_mode in {ServerMode.HTTP, ServerMode.SSE}:
        app = build_http_app(server_mode)

        # Configure uvicorn loggers to use JSON formatting too
        for uv_logger_name in ("uvicorn", "uvicorn.error"):
            uv_logger = logging.getLogger(uv_logger_name)
            for h in uv_logger.handlers[:]:
                uv_logger.removeHandler(h)
            uv_handler = logging.StreamHandler(sys.stderr)
            uv_handler.setFormatter(JSONFormatter())
            uv_handler.addFilter(UserContextFilter())
            uv_logger.addHandler(uv_handler)

        logger.info("Starting HTTP server at URLs: /mcp and /header/mcp")
        uvicorn.run(
            app,
            host="0.0.0.0",
            port=8211,
            log_level="info",
            access_log=False,
        )
        return


if __name__ == "__main__":
    main()
