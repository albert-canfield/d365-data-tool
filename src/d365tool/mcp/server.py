"""MCP server exposing the query / metadata engine, jobs and runs, and guarded writes.

Every tool belongs to a group (see `mcp.access`); switches in Integrations > MCP decide
which groups each environment exposes, and every call is checked and logged (`mcp_audit`).
"""

from __future__ import annotations

import csv
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import sqlglot.errors
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS
from sqlglot import exp

from d365tool.client import DataverseClient, DataverseError
from d365tool.config import (
    ConfigError,
    Profile,
    data_dir,
    load_profiles,
    resolve_profile_name,
)
from d365tool.mcp import access
from d365tool.mcp.access import AccessDenied
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.query_runner import (
    explain_query,
    load_metadata,
    make_client,
    parse_sql,
    run_query,
)
from d365tool.sql import SqlTranslationError
from d365tool.store import open_mcp_store, open_store

DEFAULT_MAX_ROWS = 500
SPILL_CEILING = 100_000
SPILL_PREVIEW_ROWS = 20
LIST_ENTITIES_CAP = 500

ClientFactory = Callable[[Profile], DataverseClient]


@dataclass
class ServerContext:
    default_profile: str | None = None
    max_rows: int = DEFAULT_MAX_ROWS
    client_factory: ClientFactory = make_client
    results_dir: Path | None = None
    spill_ceiling: int = SPILL_CEILING
    # Jobs folder for list_jobs / list_flows / dry_run_job (default: ./jobs).
    jobs_dir: Path | None = None
    # Run folders of dry runs and MCP write runs (default: <data dir>/mcp-runs).
    runs_dir: Path | None = None

    def resolve(self, name: str | None) -> tuple[str, Profile]:
        """The environment to use; refused unless MCP clients may use it for this tool."""
        profiles = load_profiles()
        name = name or self.default_profile
        if not name:
            s = access.settings()
            open_envs = [n for n in profiles if s.env(n).enabled]
            if len(open_envs) == 1:
                name = open_envs[0]
            elif not open_envs:
                raise ValueError("No environment is open to MCP clients. Open one in the app.")
            else:
                raise ValueError(
                    "Several environments are open; pass `profile` with one of: "
                    + ", ".join(open_envs)
                    + "."
                )
        resolved = resolve_profile_name(name, profiles)
        prof = profiles[resolved]
        access.current_env.set(resolved)
        access.check_env(access.current_tool.get() or "query_sql", resolved, prof)
        return resolved, prof

    def spill_dir(self) -> Path:
        return self.results_dir or data_dir() / "mcp-results"

    def jobs_root(self) -> Path:
        return (self.jobs_dir or Path("jobs")).expanduser().resolve()

    def run_root(self) -> Path:
        return self.runs_dir or data_dir() / "mcp-runs"


def friendly_error(e: BaseException) -> str:
    if isinstance(e, UnknownEntityError):
        return str(e.args[0]) if e.args else "Unknown entity."
    if isinstance(e, SqlTranslationError):
        return f"SQL error: {e}"
    if isinstance(e, DataverseError):
        return f"Dataverse error: {e}"
    if isinstance(e, ConfigError):
        return f"Configuration error: {e}"
    if type(e).__module__.startswith("azure"):
        return f"Sign-in failed: {e}"
    if isinstance(e, ValueError | KeyError) or type(e).__name__ in PLAIN_ERRORS:
        return str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
    return f"{type(e).__name__}: {e}"


PLAIN_ERRORS = frozenset({"WriteGuardError", "JobRefused", "InputError"})


async def audited(
    ctx: ServerContext,
    tool: str,
    profile_arg: str | None,
    args: dict[str, Any],
    fn: Callable[[], Awaitable[Any]],
) -> Any:
    """Check the switches, run a tool body, log the call (`mcp_audit` in the MCP store) and
    map errors to clean ToolErrors."""
    start = time.perf_counter()
    outcome, error, result, size, rows = "ok", None, None, None, None
    tool_token = access.current_tool.set(tool)
    env_token = access.current_env.set(None)
    try:
        access.check_app(tool)
        result = await fn()
        size = len(json.dumps(result, default=str))
        rows = access.rows_returned(result)
        if isinstance(result, dict) and result.get("status") == "waiting_for_approval":
            outcome = "waiting"
    except AccessDenied as e:
        outcome, error = "refused", str(e)
    except ToolError as e:
        outcome, error = "error", str(e)
    except Exception as e:
        outcome, error = "error", friendly_error(e)
    finally:
        env = access.current_env.get() or profile_arg
        access.current_tool.reset(tool_token)
        access.current_env.reset(env_token)
        try:
            with open_mcp_store() as store:
                store.log_mcp_call(
                    tool,
                    json.dumps(access.redact(args), default=str),
                    outcome,
                    profile=env,
                    result_size=size,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    error=error,
                    client=access.current_client.get(),
                    rows_returned=rows,
                )
        except Exception:
            pass
    if error is not None:
        raise ToolError(error)
    return result


def require_select(sql: str) -> None:
    try:
        tree = parse_sql(sql)
    except sqlglot.errors.SqlglotError as e:
        raise SqlTranslationError(str(e)) from e
    # Queries only: SELECT, set operations (UNION / INTERSECT / EXCEPT) and CTEs over them.
    if not isinstance(tree, exp.Select | exp.Union | exp.Intersect | exp.Except):
        raise SqlTranslationError("Only SELECT statements are allowed here.")


SYSTEM_LOOKUPS = frozenset(
    {
        "createdby",
        "modifiedby",
        "createdonbehalfby",
        "modifiedonbehalfby",
        "owninguser",
        "owningteam",
        "owningbusinessunit",
        "ownerid",
    }
)
MAX_ONE_TO_MANY = 200


def compact_entity(meta: EntityMeta) -> dict[str, Any]:
    attrs = []
    for a in meta.attributes.values():
        d: dict[str, Any] = {"name": a.logical_name, "type": a.attribute_type}
        if a.display_name:
            d["display"] = a.display_name
        if a.is_primary_id:
            d["primary_id"] = True
        if a.is_primary_name:
            d["primary_name"] = True
        if a.targets:
            d["targets"] = a.targets
        if a.options:
            d["options"] = {str(o.value): o.label for o in a.options}
        if a.max_length:
            d["max_length"] = a.max_length
        if not a.is_valid_for_create and not a.is_valid_for_update:
            d["read_only"] = True
        attrs.append(d)

    def rel(r: Any) -> dict[str, str]:
        return {
            "name": r.schema_name,
            "referencing": f"{r.referencing_entity}.{r.referencing_attribute}",
            "referenced": f"{r.referenced_entity}.{r.referenced_attribute}",
        }

    # systemuser/team/businessunit are referenced by every table's audit and owner columns
    # (thousands of relationships), which would swamp a client's context.
    one_to_many = [r for r in meta.one_to_many if r.referencing_attribute not in SYSTEM_LOOKUPS]
    return {
        "logical_name": meta.logical_name,
        "entity_set": meta.entity_set_name,
        "display_name": meta.display_name,
        "primary_id": meta.primary_id_attribute,
        "primary_name": meta.primary_name_attribute,
        "attributes": attrs,
        "keys": [{"name": k.logical_name, "attributes": k.key_attributes} for k in meta.keys],
        "many_to_one": [rel(r) for r in meta.many_to_one],
        "one_to_many": [rel(r) for r in one_to_many[:MAX_ONE_TO_MANY]],
        "one_to_many_omitted": len(meta.one_to_many) - min(len(one_to_many), MAX_ONE_TO_MANY),
    }


async def _with_cache[T](
    ctx: ServerContext, profile: str | None, fn: Callable[[MetadataCache], Awaitable[T]]
) -> T:
    name, prof = ctx.resolve(profile)
    with open_store(name) as store:
        async with ctx.client_factory(prof) as client:
            return await fn(MetadataCache(client, store))


async def describe(ctx: ServerContext, profile: str | None, entity: str) -> dict[str, Any]:
    async def go(cache: MetadataCache) -> dict[str, Any]:
        key = entity.strip().lower()
        await load_metadata(cache, [key])
        meta = cache.lookup_loaded(key) or cache.lookup_by_set(key)
        if meta is None:
            raise UnknownEntityError(f"No entity '{entity}'.")
        return compact_entity(meta)

    return await _with_cache(ctx, profile, go)


class D365MCPServer(MCPServer):
    """Lists only the tools whose group is switched on, and notes the calling client's name
    (from its initialize `clientInfo`) for the call log."""

    async def list_tools(self) -> Any:
        tools = await super().list_tools()
        try:
            shown = set(access.visible_tools([t.name for t in tools]))
        except ConfigError:
            shown = set()
        return [t for t in tools if t.name in shown]

    async def list_resources(self) -> Any:
        return await super().list_resources() if access.reads_open() else []

    async def list_resource_templates(self) -> Any:
        return await super().list_resource_templates() if access.reads_open() else []

    async def list_prompts(self) -> Any:
        return await super().list_prompts() if access.reads_open() else []

    async def get_prompt(
        self, name: str, arguments: dict[str, Any] | None = None, context: Any = None
    ) -> Any:
        try:
            access.check_app("prompt")
        except AccessDenied as e:
            raise MCPError(code=INVALID_PARAMS, message=str(e)) from None
        token = access.current_client.set(client_name(context))
        try:
            return await super().get_prompt(name, arguments, context)
        finally:
            access.current_client.reset(token)

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        token = access.current_client.set(client_name(context))
        try:
            return await super().call_tool(name, arguments, context)
        finally:
            access.current_client.reset(token)

    async def read_resource(self, uri: Any, context: Any = None) -> Any:
        token = access.current_client.set(client_name(context))
        try:
            return await super().read_resource(uri, context)
        finally:
            access.current_client.reset(token)


def client_name(context: Any) -> str | None:
    """`name version` from the client's initialize request, when it sent one."""
    try:
        info = context.request_context.session.client_params.client_info
    except (AttributeError, ValueError):
        return None
    if info is None or not getattr(info, "name", None):
        return None
    version = getattr(info, "version", None)
    return f"{info.name} {version}".strip() if version else str(info.name)


def build_server(ctx: ServerContext | None = None) -> MCPServer:
    from d365tool.mcp import authoring, prompts, resources, writes
    from d365tool.mcp import tools as more_tools

    ctx = ctx or ServerContext()
    server = D365MCPServer(
        "d365tool",
        instructions=(
            "Access to Dynamics 365 / Dataverse environments, limited to what was switched on "
            "in the D365 Data Tools app (Integrations > MCP). Call list_profiles to see the open "
            "environments; when more than one is open, pass `profile` to every tool. "
            "Use describe_entity or the "
            "d365:// resources to learn the schema, explain_sql to preview a query and "
            "query_sql (T-SQL SELECT) to read data. Writes are two steps: plan_write (a dry "
            "run) and then execute_plan. For jobs: read the d365://schema/job resource and the "
            "examples, then validate_job, dry_run_job, run_status; dry runs and run reports "
            "start with a summary (pass detail=true for everything). When the Jobs authoring "
            "tools are listed, create_job / update_job check content before saving."
        ),
    )
    server._d365_ctx = ctx  # type: ignore[attr-defined]
    register_read_tools(server, ctx)
    for registrar in EXTRA_REGISTRARS:
        registrar(server, ctx)
    more_tools.register(server, ctx)
    writes.register(server, ctx)
    authoring.register(server, ctx)
    resources.register(server, ctx)
    prompts.register(server, ctx)
    return server


def register_read_tools(server: MCPServer, ctx: ServerContext) -> None:
    @server.tool()
    async def list_profiles() -> list[dict[str, Any]]:
        """List the environments open to MCP clients (never includes secrets)."""

        async def go() -> list[dict[str, Any]]:
            s = access.settings()
            open_envs = {n: p for n, p in load_profiles().items() if s.env(n).enabled}
            only = next(iter(open_envs)) if len(open_envs) == 1 else None
            default = ctx.default_profile or only
            return [
                {
                    "name": n,
                    "url": p.url,
                    "auth": p.auth.value,
                    "allow_writes": p.allow_writes,
                    "default": n == default,
                }
                for n, p in open_envs.items()
            ]

        return await audited(ctx, "list_profiles", None, {}, go)

    @server.tool()
    async def whoami(profile: str | None = None) -> dict[str, Any]:
        """Show the signed-in Dataverse user, business unit and organization."""

        async def go() -> dict[str, Any]:
            name, prof = ctx.resolve(profile)
            async with ctx.client_factory(prof) as client:
                who = await client.whoami()
                info: dict[str, Any] = {
                    "profile": name,
                    "url": prof.url,
                    "user_id": who.get("UserId"),
                    "business_unit_id": who.get("BusinessUnitId"),
                    "organization_id": who.get("OrganizationId"),
                }
                try:
                    u = await client.get(f"systemusers({who['UserId']})", {"$select": "fullname"})
                    info["fullname"] = u.get("fullname")
                    bu = await client.get(
                        f"businessunits({who['BusinessUnitId']})", {"$select": "name"}
                    )
                    info["business_unit"] = bu.get("name")
                    org = await client.get(
                        f"organizations({who['OrganizationId']})", {"$select": "name"}
                    )
                    info["organization"] = org.get("name")
                except DataverseError:
                    pass
                return info

        return await audited(ctx, "whoami", profile, {"profile": profile}, go)

    @server.tool()
    async def list_entities(
        profile: str | None = None, filter: str | None = None
    ) -> dict[str, Any]:
        """List entities (logical name, entity set, display name); `filter` is a substring."""

        async def go() -> dict[str, Any]:
            async def inner(cache: MetadataCache) -> dict[str, Any]:
                rows = await cache.list_entities()
                if filter:
                    f = filter.lower()
                    rows = [r for r in rows if any(f in (x or "").lower() for x in r)]
                shown = rows[:LIST_ENTITIES_CAP]
                return {
                    "total": len(rows),
                    "shown": len(shown),
                    "entities": [
                        {"logical_name": ln, "entity_set": es, "display_name": dn}
                        for ln, es, dn in shown
                    ],
                }

            return await _with_cache(ctx, profile, inner)

        return await audited(
            ctx, "list_entities", profile, {"profile": profile, "filter": filter}, go
        )

    @server.tool()
    async def describe_entity(entity: str, profile: str | None = None) -> dict[str, Any]:
        """Compact entity schema: attributes (type, targets, option labels), keys, relationships."""
        return await audited(
            ctx,
            "describe_entity",
            profile,
            {"entity": entity, "profile": profile},
            lambda: describe(ctx, profile, entity),
        )

    @server.tool()
    async def query_sql(
        sql: str,
        profile: str | None = None,
        max_rows: int | None = None,
        columns: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run a T-SQL SELECT against Dataverse.

        Small results come back inline as `rows`. Results larger than the row cap are written
        to a CSV file (`file`) and only the first rows are returned, with `row_count`.
        `columns` keeps only those result columns (in that order); `max_rows` lowers the
        inline row cap.
        """

        async def go() -> dict[str, Any]:
            require_select(sql)
            cap = ctx.max_rows if max_rows is None else max(1, min(max_rows, ctx.max_rows))
            name, prof = ctx.resolve(profile)
            res = await run_query(
                name,
                prof,
                sql,
                max_rows=ctx.spill_ceiling,
                client_factory=ctx.client_factory,
            )
            header = res.header
            result_rows = res.rows
            if columns:
                low = {h.lower(): i for i, h in enumerate(header)}
                missing = [c for c in columns if str(c).lower() not in low]
                if missing:
                    raise ValueError(
                        f"No column {', '.join(map(str, missing))} in the result. Columns: {header}"
                    )
                idx = [low[str(c).lower()] for c in columns]
                header = [header[i] for i in idx]
                result_rows = [[r[i] for i in idx] for r in res.rows]
            warnings = list(res.warnings)
            out: dict[str, Any] = {"profile": name, "columns": header, "row_count": len(res.rows)}
            if res.truncated:
                warnings.append(
                    f"Stopped at the {ctx.spill_ceiling} row safety ceiling; more rows exist."
                )
                out["truncated"] = True
            if len(res.rows) <= cap:
                out["rows"] = [dict(zip(header, r, strict=False)) for r in result_rows]
            else:
                d = ctx.spill_dir()
                d.mkdir(parents=True, exist_ok=True)
                path = d / f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.csv"
                with path.open("w", newline="", encoding="utf-8") as fh:
                    w = csv.writer(fh)
                    w.writerow(header)
                    w.writerows(["" if v is None else v for v in r] for r in result_rows)
                preview = min(cap, SPILL_PREVIEW_ROWS)
                out["file"] = str(path)
                out["rows"] = [dict(zip(header, r, strict=False)) for r in result_rows[:preview]]
                out["note"] = (
                    f"{len(res.rows)} rows exceed the inline cap of {cap}; full result in 'file', "
                    f"first {preview} rows shown."
                )
            if warnings:
                out["warnings"] = warnings
            return out

        return await audited(
            ctx,
            "query_sql",
            profile,
            {"sql": sql, "profile": profile, "max_rows": max_rows, "columns": columns},
            go,
        )

    @server.tool()
    async def explain_sql(sql: str, profile: str | None = None) -> dict[str, Any]:
        """Translate a T-SQL SELECT to FetchXML / OData and show warnings, without running it."""

        async def go() -> dict[str, Any]:
            require_select(sql)
            name, prof = ctx.resolve(profile)
            text = await explain_query(name, prof, sql, client_factory=ctx.client_factory)
            return {"profile": name, "explain": text}

        return await audited(ctx, "explain_sql", profile, {"sql": sql, "profile": profile}, go)

    @server.resource("d365://{profile}/entities/{logical_name}", mime_type="application/json")
    async def entity_resource(profile: str, logical_name: str) -> str:
        """Compact entity metadata (attributes, keys, relationships) for one entity."""

        async def go() -> str:
            return json.dumps(await describe(ctx, profile, logical_name), indent=1)

        try:
            return await audited(
                ctx,
                "entity_resource",
                profile,
                {"profile": profile, "entity": logical_name},
                go,
            )
        except ToolError as e:
            raise ValueError(str(e)) from e

    @server.resource("d365://{profile}/entities", mime_type="application/json")
    async def entities_resource(profile: str) -> str:
        """Entity list (logical name, entity set, display name) for a profile."""

        async def inner(cache: MetadataCache) -> str:
            rows = await cache.list_entities()
            return json.dumps(
                [{"logical_name": a, "entity_set": b, "display_name": c} for a, b, c in rows]
            )

        try:
            return await audited(
                ctx,
                "entities_resource",
                profile,
                {"profile": profile},
                lambda: _with_cache(ctx, profile, inner),
            )
        except ToolError as e:
            raise ValueError(str(e)) from e


# Extension point: other modules (jobs.mcp_tools: validate_job, run_status) register more
# tools by appending `def register(server, ctx) -> None` here.
EXTRA_REGISTRARS: list[Callable[[MCPServer, ServerContext], None]] = []
