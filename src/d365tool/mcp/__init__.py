"""MCP server over the query and metadata engine."""

from d365tool.jobs import mcp_tools as _job_tools
from d365tool.mcp.server import ServerContext, build_server

_job_tools.install()

__all__ = ["ServerContext", "build_server"]
