"""`d365 bc` commands: check a Business Central profile, list published web services and
the bound actions of an entity."""

from __future__ import annotations

import json
from typing import Annotated

import typer
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, fail, load_profile, run
from d365tool.config import Profile, ProfileKind

app = typer.Typer(no_args_is_help=True)

MARK = {
    "ok": "[green]ok[/green]  ",
    "warn": "[yellow]warn[/yellow]",
    "fail": "[red]FAIL[/red]",
    "skip": "[dim]skip[/dim]",
}


def _bc_profile(profile: str | None) -> tuple[str, Profile]:
    name, prof = load_profile(profile)
    if prof.kind != ProfileKind.BC:
        raise fail(f"profile '{name}' is a {prof.kind_label} profile, not Business Central")
    return name, prof


@app.command("doctor")
def doctor(
    profile: ProfileOpt = None,
    service: Annotated[
        str | None, typer.Option("--service", help="Also read this published web service")
    ] = None,
) -> None:
    """Check sign-in, environment, companies, a read, API routes and web services."""
    from d365tool.connectors.bc.doctor import run_checks

    _, prof = _bc_profile(profile)
    checks = run(run_checks(prof, service=service))
    for c in checks:
        console.print(f"{MARK[c.status]}  [bold]{c.title}[/bold]  {c.detail}", highlight=False)
        if c.fix:
            console.print(f"        [dim]fix:[/dim] {c.fix}", highlight=False)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)


async def _services(prof: Profile) -> list[tuple[str, str, str | None]]:
    from d365tool.connectors.bc.client import BCClient

    async with BCClient(prof) as client:
        return await client.web_services().services()


@app.command("services")
def services(
    profile: ProfileOpt = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print raw JSON")] = False,
) -> None:
    """List the published pages, queries and codeunits (OData V4 web services)."""
    _, prof = _bc_profile(profile)
    rows = run(_services(prof))
    if as_json:
        console.print_json(json.dumps([list(r) for r in rows]))
        return
    table = Table("Service", "Entity type", "Kind")
    for etype, name, kind in rows:
        table.add_row(name, etype, kind or "")
    console.print(table)


async def _actions(prof: Profile, entity: str, service: bool) -> list[str]:
    from d365tool.connectors.bc.client import BCClient
    from d365tool.connectors.bc.metadata import load_service

    async with BCClient(prof) as client:
        target = client.web_services() if service else client
        meta = await load_service(target)
        return meta.actions_of(meta.entity(entity))


@app.command("actions")
def actions(
    entity: Annotated[str, typer.Argument(help="Entity set or web service, e.g. salesInvoices")],
    profile: ProfileOpt = None,
    service: Annotated[
        bool, typer.Option("--service", help="ENTITY is a published web service")
    ] = False,
) -> None:
    """List the bound actions an entity offers (for `action: invoke`)."""
    from d365tool.metadata.models import UnknownEntityError

    _, prof = _bc_profile(profile)
    try:
        names = run(_actions(prof, entity, service))
    except UnknownEntityError:
        raise fail(f"No entity '{entity}'.") from None
    for n in names:
        console.print(n, highlight=False)
    if not names:
        console.print(f"{entity} has no bound actions.")
