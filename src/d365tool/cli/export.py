"""`d365 export` command."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Annotated, Any

import typer

from d365tool.cli._common import ProfileOpt, console, load_profile, make_client, run
from d365tool.config import Profile, ProfileKind
from d365tool.metadata.cache import MetadataCache
from d365tool.metadata.models import UnknownEntityError
from d365tool.store import open_store

FORMATTED = "@OData.Community.Display.V1.FormattedValue"


def _scalar(v: Any) -> Any:
    return "" if v is None else v


async def _export(
    name: str,
    profile: Profile,
    entity: str,
    out: Path,
    select: list[str] | None,
    odata_filter: str | None,
    top: int | None,
    labels: bool,
) -> int:
    with open_store(name) as store:
        run_id = store.start_run("export", entity)
        count = 0
        try:
            async with make_client(profile) as client:
                meta = await MetadataCache(client, store).get(entity)
                params: dict[str, Any] = {}
                cols: list[str] | None = None
                if select:
                    cols = []
                    for s in select:
                        a = meta.attribute(s)
                        cols.append(f"_{a.logical_name}_value" if a and a.is_lookup else s.lower())
                    params["$select"] = ",".join(cols)
                if odata_filter:
                    params["$filter"] = odata_filter
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open("w", newline="", encoding="utf-8") as fh:
                    writer: csv.DictWriter[str] | None = None
                    async for rec in client.iter_records(meta.entity_set_name, params, top=top):
                        if writer is None:
                            base = cols or [
                                k
                                for k in rec
                                if "@" not in k and not k.startswith("_") or k.endswith("_value")
                            ]
                            header = list(base)
                            if labels:
                                header += [f"{c}@label" for c in base if f"{c}{FORMATTED}" in rec]
                            writer = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
                            writer.writeheader()
                        row = {c: _scalar(rec.get(c)) for c in writer.fieldnames or []}
                        if labels:
                            for c in writer.fieldnames or []:
                                if c.endswith("@label"):
                                    row[c] = _scalar(rec.get(c[: -len("@label")] + FORMATTED))
                        writer.writerow(row)
                        count += 1
        except BaseException as e:
            store.finish_run(run_id, "failed", rows_read=count, detail=str(e)[:500])
            raise
        store.finish_run(run_id, "ok", rows_read=count)
        return count


async def _export_odata(
    name: str,
    profile: Profile,
    entity: str,
    out: Path,
    select: list[str] | None,
    odata_filter: str | None,
    top: int | None,
) -> int:
    """Export from an F&O or Business Central entity set."""
    from d365tool.connectors.odata import open_client
    from d365tool.metadata.odata import ODataMetadataCache

    with open_store(name) as store:
        run_id = store.start_run("export", entity)
        count = 0
        try:
            async with open_client(profile) as client:
                meta = await ODataMetadataCache(client, store).get(entity)
                cols = [p.name for p in meta.properties]
                if select:
                    cols = []
                    for s in select:
                        p = meta.prop(s)
                        if p is None:
                            raise UnknownEntityError(f"{meta.name} has no field '{s}'")
                        cols.append(p.name)
                params: dict[str, Any] = {"$select": ",".join(cols)} if select else {}
                if odata_filter:
                    params["$filter"] = odata_filter
                if top is not None:
                    params["$top"] = str(top)
                out.parent.mkdir(parents=True, exist_ok=True)
                with out.open("w", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh)
                    writer.writerow(cols)
                    async for rec in client.iter_records(meta.name, params, top=top):
                        writer.writerow([_scalar(rec.get(c)) for c in cols])
                        count += 1
        except BaseException as e:
            store.finish_run(run_id, "failed", rows_read=count, detail=str(e)[:500])
            raise
        store.finish_run(run_id, "ok", rows_read=count)
        return count


def export(
    entity: Annotated[
        str, typer.Argument(help="Entity logical name (F&O / Business Central: entity set)")
    ],
    out: Annotated[Path, typer.Option("--out", "-o", help="CSV file to write")],
    profile: ProfileOpt = None,
    select: Annotated[str | None, typer.Option(help="Comma-separated attributes")] = None,
    filter_: Annotated[
        str | None, typer.Option("--filter", help="OData $filter expression")
    ] = None,
    top: Annotated[int | None, typer.Option(help="Stop after N rows")] = None,
    labels: Annotated[
        bool, typer.Option("--labels", help="Add <col>@label columns with formatted values")
    ] = False,
) -> None:
    """Read one entity to a CSV file."""
    name, prof = load_profile(profile)
    cols = [c.strip() for c in select.split(",") if c.strip()] if select else None
    try:
        if prof.kind != ProfileKind.DATAVERSE:
            n = run(_export_odata(name, prof, entity, out, cols, filter_, top))
        else:
            n = run(_export(name, prof, entity, out, cols, filter_, top, labels))
    except UnknownEntityError as e:
        msg = str(e.args[0]) if e.args and "field" in str(e.args[0]) else f"No entity '{entity}'."
        console.print(f"[red]Error:[/red] {msg}")
        raise typer.Exit(1) from None
    console.print(f"Wrote {n} rows to {out}")
