"""Read-only MCP resources: JSON Schemas, field help, SQL / FetchXML cheat sheets and the
shipped examples. They follow the Read group and are listed only while MCP is active."""

from __future__ import annotations

import json
from typing import Any

import yaml
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError

from d365tool.examples import example_names, read_example
from d365tool.mcp.server import ServerContext, audited
from d365tool.schema_export import schema_text
from d365tool.ui import fieldhelp


def field_help_json(prefix: str | None = None) -> str:
    """Field help as compact JSON: key -> text, format and examples."""
    out: dict[str, Any] = {}
    for key, h in fieldhelp.entries().items():
        if prefix and key != prefix and not key.startswith(prefix.rstrip(".") + "."):
            continue
        item: dict[str, Any] = {}
        if h.text:
            item["text"] = h.text
        if h.format:
            item["format"] = h.format
        if h.examples:
            item["examples"] = [
                {"label": e.label, "value": e.value} if e.label else {"value": e.value}
                for e in h.examples
            ]
        if item:
            out[key] = item
    if prefix and not out:
        raise ValueError(f"No field help under '{prefix}'. Keys look like source.csv or job.vars.")
    return json.dumps(out, ensure_ascii=False, default=str, separators=(",", ":"))


def cheat_sheet(name: str) -> str:
    """help/sql.yaml or help/fetchxml.yaml as Markdown."""
    data = yaml.safe_load((fieldhelp.HERE / "help" / f"{name}.yaml").read_text(encoding="utf-8"))
    lines = [f"# {data.get('title', name)}", ""]
    for section in data.get("sections") or []:
        lines += [f"## {section['title']}", ""]
        for item in section.get("items") or []:
            where = f" ({item['where']})" if item.get("where") else ""
            lines.append(f"### {item.get('title', '')}{where}")
            if item.get("text"):
                lines.append(str(item["text"]).strip())
            if item.get("snippet"):
                lang = "sql" if name == "sql" else "xml"
                lines += ["", f"```{lang}", str(item["snippet"]).rstrip(), "```"]
            lines.append("")
    ops = data.get("operators")
    if ops:
        lines += ["## Condition operators", ""]
        for o in ops:
            lines.append(f"- `{o['op']}`: {o.get('text', '')} (values: {o.get('values', '')})")
    return "\n".join(lines).strip() + "\n"


async def _serve(ctx: ServerContext, tool: str, args: dict[str, Any], make: Any) -> str:
    async def go() -> str:
        return make()

    try:
        return await audited(ctx, tool, None, args, go)
    except ToolError as e:
        raise ResourceError(str(e)) from e


def register(server: MCPServer, ctx: ServerContext) -> None:
    def schema(kind: str, what: str) -> None:
        async def read() -> str:
            return await _serve(
                ctx,
                "schema_resource",
                {"kind": kind},
                lambda: schema_text(kind, compact=True),
            )

        read.__name__ = f"{kind}_schema"
        server.resource(
            f"d365://schema/{kind}",
            name=f"{kind}_schema",
            title=f"{kind.capitalize()} JSON Schema",
            description=what,
            mime_type="application/schema+json",
        )(read)

    schema("job", "JSON Schema of a job file, with field descriptions and examples.")
    schema("flow", "JSON Schema of a flow file, with field descriptions and examples.")
    schema("checks", "JSON Schema of the `checks:` list of a job.")

    @server.resource(
        "d365://help/fields",
        name="field_help",
        title="Field help",
        description="Every job and flow field: what it does, its format and examples.",
        mime_type="application/json",
    )
    async def field_help() -> str:
        return await _serve(ctx, "help_resource", {"topic": "fields"}, field_help_json)

    @server.resource(
        "d365://help/fields/{prefix}",
        name="field_help_for",
        title="Field help for one family",
        description="Field help for keys under a prefix, e.g. source.csv or flow.task.foreach.",
        mime_type="application/json",
    )
    async def field_help_for(prefix: str) -> str:
        return await _serve(
            ctx,
            "help_resource",
            {"topic": "fields", "prefix": prefix},
            lambda: field_help_json(prefix),
        )

    for topic, what in (
        ("sql", "SQL cheat sheet: syntax, and what runs on the server or locally."),
        ("fetchxml", "FetchXML cheat sheet with the condition operators."),
    ):

        def sheet(topic: str = topic, what: str = what) -> None:
            async def read() -> str:
                return await _serve(
                    ctx, "help_resource", {"topic": topic}, lambda: cheat_sheet(topic)
                )

            read.__name__ = f"{topic}_help"
            server.resource(
                f"d365://help/{topic}",
                name=f"{topic}_help",
                title=f"{topic.upper() if topic == 'sql' else 'FetchXML'} help",
                description=what,
                mime_type="text/markdown",
            )(read)

        sheet()

    @server.resource(
        "d365://examples/{name}",
        name="example",
        title="Example job or flow",
        description="A small, valid example in YAML. Names: " + ", ".join(example_names()) + ".",
        mime_type="application/yaml",
    )
    async def example(name: str) -> str:
        return await _serve(
            ctx, "examples_resource", {"name": name}, lambda: read_example(name).text
        )
