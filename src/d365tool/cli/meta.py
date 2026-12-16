"""`d365 meta` command."""

from __future__ import annotations

import json
from typing import Annotated

import typer
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, load_profile, make_client, run
from d365tool.config import Profile, ProfileKind
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import EntityMeta, UnknownEntityError
from d365tool.metadata.odata import ODataEntity, ODataMetadataCache
from d365tool.store import open_store


async def _odata(name: str, profile: Profile, entity: str | None, refresh: bool) -> object:
    from d365tool.connectors.odata import open_client

    with open_store(name) as store:
        async with open_client(profile) as client:
            cache = ODataMetadataCache(client, store)
            if entity is None:
                return await cache.list_entities(refresh=refresh)
            return await cache.get(entity, refresh=refresh)


def _show_odata(m: ODataEntity, profile: Profile) -> None:
    console.print(
        f"[bold]{m.name}[/bold]  type={m.namespace}.{m.type_name}  keys={', '.join(m.keys)}  "
        f"({profile.kind_label})",
        highlight=False,
    )
    table = Table("Field", "Type", "Values", "Flags")
    for p in m.properties:
        values = ""
        if p.members:
            shown = [f"{v}={k}" for k, v in list(p.members.items())[:6]]
            values = "; ".join(shown) + (" ..." if len(p.members) > 6 else "")
        flags = " ".join(
            f
            for f in (
                "K" if p.name in m.keys else "",
                "required" if not p.nullable else "",
                "ro" if p.read_only else "",
                f"max {p.max_length}" if p.max_length else "",
            )
            if f
        )
        table.add_row(p.name, p.type, values, flags)
    console.print(table)
    if m.navigation:
        console.print(f"[bold]Navigation[/bold]: {', '.join(m.navigation)}")


async def _load_entity(name: str, entity: str, profile: Profile, refresh: bool) -> EntityMeta:
    with open_store(name) as store:
        async with make_client(profile) as client:
            return await MetadataCache(client, store).get(entity, refresh=refresh)


async def _load_list(
    name: str, profile: Profile, refresh: bool
) -> list[tuple[str, str, str | None]]:
    with open_store(name) as store:
        async with make_client(profile) as client:
            return await MetadataCache(client, store).list_entities(refresh=refresh)


def meta(
    entity: Annotated[str | None, typer.Argument(help="Entity logical name, e.g. account")] = None,
    profile: ProfileOpt = None,
    refresh: Annotated[bool, typer.Option("--refresh", help="Ignore the cache")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print raw JSON")] = False,
    list_: Annotated[bool, typer.Option("--list", help="List all entities")] = False,
) -> None:
    """Show an entity's fields, keys and relationships (or --list entities)."""
    name, prof = load_profile(profile)
    if prof.kind != ProfileKind.DATAVERSE:
        if not list_ and not entity:
            raise typer.BadParameter("Give an ENTITY or use --list.")
        try:
            got = run(_odata(name, prof, None if list_ else entity, refresh))
        except UnknownEntityError:
            console.print(f"[red]Error:[/red] No entity '{entity}'.")
            raise typer.Exit(1) from None
        if isinstance(got, ODataEntity):
            if as_json:
                console.print_json(got.model_dump_json())
            else:
                _show_odata(got, prof)
            return
        rows = got
    elif list_:
        rows = run(_load_list(name, prof, refresh))
    if list_:
        if as_json:
            console.print_json(json.dumps([list(r) for r in rows]))
            return
        table = Table("Logical name", "Set name", "Display name")
        if prof.kind != ProfileKind.DATAVERSE:
            table = Table("Entity type", "Entity set", "Label")
        for r in rows:
            table.add_row(*(c or "" for c in r))
        console.print(table)
        return
    if not entity:
        raise typer.BadParameter("Give an ENTITY or use --list.")
    try:
        m = run(_load_entity(name, entity, prof, refresh))
    except UnknownEntityError:
        console.print(f"[red]Error:[/red] No entity '{entity}'.")
        raise typer.Exit(1) from None
    if as_json:
        console.print_json(m.model_dump_json())
        return
    console.print(
        f"[bold]{m.logical_name}[/bold]  set={m.entity_set_name}  id={m.primary_id_attribute}  "
        f"name={m.primary_name_attribute}  display={m.display_name}"
    )
    table = Table("Attribute", "Type", "Targets / options", "Flags")
    for a in sorted(m.attributes.values(), key=lambda x: x.logical_name):
        detail = ", ".join(a.targets)
        if a.options:
            shown = [f"{o.value}={o.label}" for o in a.options[:6]]
            detail = "; ".join(shown) + (" ..." if len(a.options) > 6 else "")
        flags = "".join(
            [
                "K" if a.is_primary_id else "",
                "N" if a.is_primary_name else "",
                "" if a.is_valid_for_read else " no-read",
                "" if a.is_valid_for_update else " ro",
            ]
        )
        table.add_row(a.logical_name, a.attribute_type, detail, flags.strip())
    console.print(table)
    if m.keys:
        console.print("[bold]Alternate keys[/bold]")
        for k in m.keys:
            console.print(f"  {k.logical_name}: {', '.join(k.key_attributes)}")
    rel = Table("Relationship", "Direction", "Referencing", "Referenced")
    for r in m.many_to_one:
        rel.add_row(
            r.schema_name,
            "N:1",
            f"{r.referencing_entity}.{r.referencing_attribute}",
            f"{r.referenced_entity}.{r.referenced_attribute}",
        )
    for r in m.one_to_many:
        rel.add_row(
            r.schema_name,
            "1:N",
            f"{r.referencing_entity}.{r.referencing_attribute}",
            f"{r.referenced_entity}.{r.referenced_attribute}",
        )
    if rel.row_count:
        console.print(rel)
