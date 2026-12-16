"""`d365 mcp` command: start the MCP server."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated

import typer

from d365tool.cli._common import ProfileOpt, fail
from d365tool.config import MCP_HTTP_PORT, ConfigError, get_profile
from d365tool.mcp.access import INACTIVE_MESSAGE, settings
from d365tool.mcp.server import DEFAULT_MAX_ROWS, ServerContext, build_server


def mcp(
    profile: ProfileOpt = None,
    transport: Annotated[
        str, typer.Option(help="stdio (local clients) or http (streamable HTTP)")
    ] = "stdio",
    host: Annotated[str, typer.Option(help="Bind address for --transport http")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port for --transport http")] = MCP_HTTP_PORT,
    max_rows: Annotated[
        int, typer.Option(help="Hard cap on rows returned inline by query_sql")
    ] = DEFAULT_MAX_ROWS,
    jobs: Annotated[
        Path | None,
        typer.Option("--jobs", help="Jobs folder for list_jobs, list_flows and dry_run_job"),
    ] = None,
) -> None:
    """Start the MCP server. MCP access must be active (Integrations > MCP in the app).

    Without --profile it serves every environment whose MCP switch is open. The default
    (stdio) mode is started by your MCP client as a child process; nothing listens on the
    network. --transport http needs the HTTP access switch and a bearer token.
    """
    if transport not in ("stdio", "http"):
        raise fail("--transport must be 'stdio' or 'http'.")
    if max_rows < 1:
        raise fail("--max-rows must be at least 1.")
    try:
        s = settings()
    except ConfigError as e:
        raise fail(str(e)) from e
    if not s.active:
        raise fail(INACTIVE_MESSAGE)
    if transport == "http":
        from d365tool.mcp.http import has_token

        if not s.http_access:
            raise fail("HTTP access is off. Turn it on in the app: Integrations > MCP.")
        if not has_token():
            raise fail("No bearer token yet. Generate one in the app: Integrations > MCP.")
    default = None
    if profile:
        try:
            default = get_profile(profile)[0]
        except ConfigError as e:
            raise fail(str(e)) from e
        if not s.env(default).enabled:
            raise fail(
                f"Environment '{default}' is not open to MCP clients. Turn it on in the app: "
                "Integrations > MCP."
            )
    _prune(s.retention_days)
    server = build_server(ServerContext(default_profile=default, max_rows=max_rows, jobs_dir=jobs))
    if transport == "stdio":
        server.run("stdio")
    else:
        from d365tool.mcp.http import serve_http

        if host not in ("127.0.0.1", "localhost"):
            typer.secho(
                f"Warning: listening on {host}, not only this computer. Every request still "
                "needs the bearer token, and the connection is not encrypted.",
                fg="yellow",
                err=True,
            )
        serve_http(server, host=host, port=port)


def _prune(days: int) -> None:
    from d365tool.store import open_mcp_store

    try:
        with open_mcp_store() as store:
            store.prune_mcp_audit(time.time() - days * 86400)
    except Exception:
        pass
