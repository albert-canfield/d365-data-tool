"""MCP switches: app-level access, per-environment access and per-environment tool groups.

Every tool call checks them again (`check_app` before the tool runs, `check_env` when the
tool picks its environment), so a change in the app applies at once to a running server.
"""

from __future__ import annotations

import contextvars
import re
from typing import Any

from d365tool.config import (
    ConfigError,
    McpSettings,
    Profile,
    load_mcp_settings,
    load_profiles,
    mcp_settings_path,
)

GROUP_LABELS = {
    "read": "Read",
    "control": "Run control",
    "writes": "Writes",
    "authoring": "Jobs authoring",
}
GROUP_DESCRIPTIONS = {
    "read": "Schema, SQL and FetchXML queries and their translation, jobs, flows and runs, "
    "run events, rows of a run's staging data and job dry-run reports. Never changes data.",
    "control": "Pause, resume and stop runs that are in progress.",
    "writes": "Plan a create, update, upsert or delete (a dry run with counts and samples), "
    "then run the plan. Only on environments that allow writes.",
    "authoring": "List the examples, read job and flow files, and create or change them in the "
    "jobs folder. Content is checked before it is saved; the previous version is kept as .bak "
    "and in the file's version history. Changes files only, never data.",
}
TOOL_GROUPS: dict[str, str | None] = {
    "list_profiles": None,
    "whoami": "read",
    "list_entities": "read",
    "describe_entity": "read",
    "query_sql": "read",
    "explain_sql": "read",
    "fetchxml_to_sql": "read",
    "sql_to_fetchxml": "read",
    "validate_job": "read",
    "run_status": "read",
    "list_jobs": "read",
    "list_flows": "read",
    "list_runs": "read",
    "run_events": "read",
    "data_viewer_rows": "read",
    "dry_run_job": "read",
    "entity_resource": "read",
    "entities_resource": "read",
    "schema_resource": "read",
    "help_resource": "read",
    "examples_resource": "read",
    "prompt": "read",
    "pause_run": "control",
    "resume_run": "control",
    "stop_run": "control",
    "plan_write": "writes",
    "execute_plan": "writes",
    "plan_status": "writes",
    "list_examples": "authoring",
    "get_job": "authoring",
    "get_flow": "authoring",
    "create_job": "authoring",
    "update_job": "authoring",
    "create_flow": "authoring",
    "update_flow": "authoring",
    "file_history": "authoring",
    "file_diff": "authoring",
}
# Audit names of resources and prompts: they follow the Read group but are not tools.
NOT_TOOLS = frozenset(
    {
        "entity_resource",
        "entities_resource",
        "schema_resource",
        "help_resource",
        "examples_resource",
        "prompt",
    }
)
INACTIVE_MESSAGE = (
    "MCP access is inactive. Turn it on in the app: Integrations > MCP (MCP access: Active)."
)

current_tool: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "d365_mcp_tool", default=None
)
current_env: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "d365_mcp_env", default=None
)
current_client: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "d365_mcp_client", default=None
)


class AccessDenied(Exception):
    """A switch in Integrations > MCP is off for this call."""


_cache: dict[str, tuple[float, McpSettings]] = {}


def settings() -> McpSettings:
    """mcp.yaml, re-read whenever the file changes."""
    path = mcp_settings_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return McpSettings()
    hit = _cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    s = load_mcp_settings(path)
    _cache[str(path)] = (mtime, s)
    return s


def group_of(tool: str) -> str | None:
    return TOOL_GROUPS.get(tool, "read")


def check_app(tool: str, s: McpSettings | None = None) -> None:
    """Refuse when MCP access is off, or the tool's group is on for no environment."""
    s = s or settings()
    if not s.active:
        raise AccessDenied(INACTIVE_MESSAGE)
    group = group_of(tool)
    if group is None:
        return
    if not any(e.enabled and getattr(e.groups, group) for e in s.environments.values()):
        raise AccessDenied(
            f"The {GROUP_LABELS[group]} tools are off for every environment. "
            "Turn them on in the app: Integrations > MCP."
        )


def check_env(tool: str, name: str, profile: Profile, s: McpSettings | None = None) -> None:
    """Refuse when `name` isn't open to MCP clients or the tool's group is off there."""
    s = s or settings()
    if not s.active:
        raise AccessDenied(INACTIVE_MESSAGE)
    env = s.env(name)
    if not env.enabled:
        raise AccessDenied(
            f"Environment '{name}' is not open to MCP clients. "
            "Turn it on in the app: Integrations > MCP."
        )
    group = group_of(tool)
    if group is None:
        return
    if not getattr(env.groups, group):
        raise AccessDenied(
            f"The {GROUP_LABELS[group]} tools are off for environment '{name}'. "
            "Turn them on in the app: Integrations > MCP."
        )
    if group == "writes" and not profile.allow_writes:
        raise AccessDenied(
            f"Environment '{name}' is read-only; writes through MCP need writes allowed on "
            "the Environments page."
        )


def reads_open(s: McpSettings | None = None) -> bool:
    """Resources and prompts are listed and readable while MCP is active and the Read tools
    are on for at least one open environment."""
    try:
        check_app("schema_resource", s)
    except (AccessDenied, ConfigError):
        return False
    return True


def enabled_environments(s: McpSettings | None = None) -> list[str]:
    s = s or settings()
    if not s.active:
        return []
    try:
        profiles = load_profiles()
    except ConfigError:
        return []
    return [n for n in profiles if s.env(n).enabled]


def visible_tools(names: list[str], s: McpSettings | None = None) -> list[str]:
    """Tools a client sees: those whose group is on for at least one environment."""
    s = s or settings()
    out = []
    for n in names:
        try:
            check_app(n, s)
        except AccessDenied:
            continue
        out.append(n)
    return out


SECRET_KEY = re.compile(
    r"(secret|password|passwd|pwd|token|api[_-]?key|authorization|cookie|credential|"
    r"connection[_-]?string|sas|private[_-]?key)",
    re.I,
)
SECRET_VALUE = re.compile(
    r"(keychain:\S+|env:[A-Z_][A-Z0-9_]*|bearer\s+\S+|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]+|"
    r"(?:password|pwd|accountkey|sharedaccesssignature|sig)=[^;&\s]+)",
    re.I,
)
REDACTED = "[redacted]"
MAX_ARG_TEXT = 4000
MAX_ARG_ITEMS = 5


def redact(value: Any, key: str = "") -> Any:
    """Arguments as stored in the log: secrets masked, long lists and texts shortened."""
    if key and SECRET_KEY.search(key):
        return REDACTED if value not in (None, "") else value
    if isinstance(value, dict):
        return {str(k): redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        items = [redact(v) for v in list(value)[:MAX_ARG_ITEMS]]
        if len(value) > MAX_ARG_ITEMS:
            items.append(f"... {len(value) - MAX_ARG_ITEMS} more")
        return items
    if isinstance(value, str):
        text = SECRET_VALUE.sub(REDACTED, value)
        if len(text) > MAX_ARG_TEXT:
            text = text[:MAX_ARG_TEXT] + f"... ({len(value)} characters)"
        return text
    return value


ROW_KEYS = ("rows", "runs", "events", "jobs", "flows", "entities", "plans", "tools")


def rows_returned(result: Any) -> int | None:
    """How many rows/items a tool returned (for the log)."""
    if isinstance(result, list):
        return len(result)
    if isinstance(result, dict):
        if isinstance(result.get("row_count"), int):
            return int(result["row_count"])
        for k in ROW_KEYS:
            if isinstance(result.get(k), list):
                return len(result[k])
    return None
