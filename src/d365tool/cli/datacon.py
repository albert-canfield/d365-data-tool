"""`d365 connection`: list, test and switch writes on named data connections
(connections.yaml)."""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer
from rich.table import Table

from d365tool.cli._common import console, fail
from d365tool.config import (
    ConfigError,
    data_connections_path,
    load_data_connections,
    save_data_connections,
)

app = typer.Typer(no_args_is_help=True)


def _where(c: object) -> str:
    for f in ("base_url", "site", "host", "account", "container", "connection", "token_url"):
        v = getattr(c, f, None)
        if v:
            return str(v) if f != "connection" or "=" not in str(v) else "(connection string)"
    return ""


@app.command("list")
def list_connections() -> None:
    """List the saved data connections."""
    try:
        conns = load_data_connections()
    except ConfigError as e:
        raise fail(str(e)) from e
    if not conns:
        console.print(f"No data connections in {data_connections_path()}.")
        return
    t = Table(title="Data connections")
    for c in ("Name", "Type", "Auth", "Where", "Writes"):
        t.add_column(c)
    for name, c in conns.items():
        t.add_row(name, c.kind.value, c.auth, _where(c), "yes" if c.allow_writes else "no")
    console.print(t)


@app.command("set")
def set_(
    name: Annotated[str, typer.Argument(help="Data connection name from connections.yaml.")],
    allow_writes: Annotated[
        bool | None,
        typer.Option("--allow-writes/--read-only", help="Turn writes on or off"),
    ] = None,
) -> None:
    """Change settings on a data connection. While writes are off (the default), real runs
    send nothing through it that could change data: only reads."""
    try:
        conns = load_data_connections()
    except ConfigError as e:
        raise fail(str(e)) from e
    if name not in conns:
        raise fail(f"No data connection named '{name}'.")
    if allow_writes is None:
        raise fail("Nothing to change; pass --allow-writes or --read-only.")
    conns[name] = conns[name].model_copy(update={"allow_writes": allow_writes})
    try:
        save_data_connections(conns)
    except ConfigError as e:
        raise fail(str(e)) from e
    writes = "on" if allow_writes else "off (read-only)"
    console.print(f"Updated data connection [bold]{name}[/bold] (writes {writes}).")


@app.command("test")
def test(
    name: Annotated[str, typer.Argument(help="Data connection name from connections.yaml.")],
) -> None:
    """Connect and do one harmless thing: list the folder, run SELECT 1, get a token, or
    log in to the mail server (nothing is sent)."""
    from d365tool.connectors.datacon import test_data_connection

    try:
        msg = asyncio.run(test_data_connection(name))
    except Exception as e:  # noqa: BLE001 - every connector has its own error type
        raise fail(f"{name}: {e}") from e
    console.print(f"[green]OK[/green] {name}: {msg}")
