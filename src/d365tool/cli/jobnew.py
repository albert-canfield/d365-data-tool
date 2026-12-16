"""`d365 job ...`: create job files from templates; manage change-tracking tokens."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal
from xml.etree import ElementTree as ET

import typer

from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client
from d365tool.cli._common import run as arun
from d365tool.jobs import history
from d365tool.jobs.io import dump_job
from d365tool.jobs.models import ColumnMap, DataverseChangesSource, Job
from d365tool.metadata.models import AttributeMeta, EntityMeta

app = typer.Typer(no_args_is_help=True)
new_app = typer.Typer(no_args_is_help=True, help="Write a new job file from a template.")
app.add_typer(new_app, name="new")

# System columns a copy leaves alone: the target environment sets them itself.
SKIP_ATTRIBUTES = {
    "createdby",
    "createdon",
    "createdonbehalfby",
    "modifiedby",
    "modifiedon",
    "modifiedonbehalfby",
    "ownerid",
    "owningbusinessunit",
    "owningteam",
    "owninguser",
    "importsequencenumber",
    "overriddencreatedon",
    "statecode",
    "statuscode",
    "timezoneruleversionnumber",
    "utcconversiontimezonecode",
    "versionnumber",
}
SKIP_TYPES = {"Virtual", "EntityName", "PartyList", "CalendarRules", "ManagedProperty"}


def copyable(a: AttributeMeta) -> bool:
    if a.logical_name in SKIP_ATTRIBUTES or a.attribute_type in SKIP_TYPES:
        return False
    if a.is_file or a.is_image or not a.is_valid_for_read:
        return False
    return a.is_valid_for_create or a.is_valid_for_update


def _fetch(entity: str, attrs: list[str], base: str | None) -> str:
    """FetchXML with explicit attributes (all-attributes replaced), keeping filters."""
    root = ET.fromstring(base) if base else ET.Element("fetch")
    ent = root.find("entity")
    if ent is None:
        ent = ET.SubElement(root, "entity", {"name": entity})
    if (ent.get("name") or "").lower() != entity:
        raise ValueError(f"the FetchXML reads '{ent.get('name')}', not '{entity}'")
    for el in list(ent):
        if el.tag in ("attribute", "all-attributes"):
            ent.remove(el)
    for i, a in enumerate(attrs):
        el = ET.Element("attribute", {"name": a})
        ent.insert(i, el)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode")


def build_copy_job(
    meta: EntityMeta | None,
    *,
    entity: str,
    from_profile: str,
    to_profile: str,
    fetchxml: str | None = None,
    columns: list[str] | None = None,
    key: str | None = None,
    action: Literal["upsert", "create"] = "upsert",
    name: str | None = None,
) -> tuple[Job, list[str]]:
    """A job that reads `entity` on one profile and writes it to another.

    Records keep their ids (match on the primary key) unless `key` names an alternate key;
    lookups are written by id, so the records they point to must exist in the target.
    """
    entity = entity.lower()
    notes: list[str] = []
    base_attrs: list[str] = []
    if fetchxml:
        root = ET.fromstring(fetchxml)
        ent = root.find("entity")
        if ent is not None and ent.find("all-attributes") is None:
            base_attrs = [(a.get("name") or "").lower() for a in ent.findall("attribute")]
    if columns:
        attrs = [c.lower() for c in columns]
    elif base_attrs:
        attrs = base_attrs
    elif meta is not None:
        attrs = sorted(a.logical_name for a in meta.attributes.values() if copyable(a))
    else:
        raise ValueError("pass --columns (no metadata to choose them from)")
    pk = meta.primary_id_attribute.lower() if meta else f"{entity}id"
    match: dict[str, object] = {}
    if key:
        if meta is None:
            raise ValueError("--key needs the entity's metadata")
        k = next((x for x in meta.keys if x.logical_name.lower() == key.lower()), None)
        if k is None:
            names = ", ".join(x.logical_name for x in meta.keys) or "none"
            raise ValueError(f"{entity} has no alternate key '{key}' (keys: {names})")
        key_attrs = [a.lower() for a in k.key_attributes]
        attrs = [a for a in attrs if a != pk]
        attrs += [a for a in key_attrs if a not in attrs]
        match = {"alternate_key": key_attrs if len(key_attrs) > 1 else key_attrs[0]}
        match["key_name"] = k.logical_name
        read = [pk, *attrs] if action == "upsert" else attrs
        notes.append(f"Records are matched on the alternate key {k.logical_name}.")
    else:
        attrs = [pk] + [a for a in attrs if a != pk]
        read = attrs
        if action == "upsert":
            match = {"primary_key": pk}
        notes.append("Records keep their ids: they are matched on the primary key.")
    mapped: dict[str, str | ColumnMap] = {}
    for a in attrs:
        am = meta.attribute(a) if meta else None
        if meta is not None and am is None:
            raise ValueError(f"{entity} has no attribute '{a}'")
        if a == pk and key:
            continue
        if am is not None and am.is_lookup and len(am.targets) > 1:
            mapped[a] = ColumnMap(column=a, target_from=f"{a}type")
        else:
            mapped[a] = a
    if meta is not None and any(
        (am := meta.attribute(a)) is not None and am.is_lookup for a in attrs
    ):
        notes.append(
            "Lookups are written by id: the records they point to must exist in the target "
            "(copy those entities first)."
        )
    if meta is None:
        notes.append("Written without metadata: check lookups that can point to several tables.")
    notes.append("Owner, state and status are left out; add them if both sides match.")
    source = {
        "type": "dataverse",
        "profile": from_profile,
        "description": f"{entity} records in {from_profile}",
        "fetchxml": _fetch(entity, list(dict.fromkeys(read)), fetchxml),
    }
    dest = {
        "description": f"{action} {entity} in {to_profile}",
        "entity": entity,
        "from": "source_rows",
        "action": action,
        "columns": mapped,
        "errors": {"mode": "redirect"},
        "name": "written",
        "notes": notes,
    }
    if match:
        dest["match"] = match
    job = Job.model_validate(
        {
            "job": name or f"copy-{entity}-{from_profile}-to-{to_profile}",
            "description": f"Copy {entity} from {from_profile} to {to_profile}.",
            "profile": to_profile,
            "sources": {"source_rows": source},
            "destinations": [dest],
        }
    )
    return job, notes


async def _load_meta(profile_name: str, entity: str) -> EntityMeta:
    from d365tool.metadata.cache import MetadataCache
    from d365tool.metadata.models import UnknownEntityError
    from d365tool.store import open_store

    name, prof = load_profile(profile_name)
    with open_store(name) as store:
        async with make_client(prof) as client:
            try:
                return await MetadataCache(client, store).get(entity)
            except UnknownEntityError:
                raise fail(f"no entity '{entity}' in profile '{name}'") from None


@new_app.command("copy")
def copy(
    entity: Annotated[str, typer.Option("--entity", "-e", help="Entity logical name")],
    from_profile: Annotated[str, typer.Option("--from-profile", help="Profile to read from")],
    to_profile: Annotated[str, typer.Option("--to-profile", help="Profile to write to")],
    fetchxml: Annotated[
        str | None,
        typer.Option(help="FetchXML to select the records (text, or @file.xml)"),
    ] = None,
    columns: Annotated[
        str | None, typer.Option(help="Comma-separated attributes (default: every writable one)")
    ] = None,
    key: Annotated[
        str | None, typer.Option(help="Match on this alternate key instead of the record id")
    ] = None,
    action: Annotated[str, typer.Option(help="upsert or create")] = "upsert",
    out: Annotated[Path | None, typer.Option("--out", "-o", help="Job file to write")] = None,
    offline: Annotated[
        bool, typer.Option("--offline", help="Don't read metadata (needs --columns)")
    ] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file")] = False,
) -> None:
    """Write a job that copies an entity's records from one environment to another."""
    if action not in ("upsert", "create"):
        raise fail("--action must be upsert or create")
    fx = fetchxml
    if fx and fx.startswith("@"):
        p = Path(fx[1:])
        if not p.exists():
            raise fail(f"{p}: no such file")
        fx = p.read_text(encoding="utf-8")
    if fx:
        try:
            ET.fromstring(fx)
        except ET.ParseError as e:
            raise fail(f"FetchXML does not parse: {e}") from None
    meta = None if offline else arun(_load_meta(from_profile, entity))
    cols = [c.strip() for c in columns.split(",") if c.strip()] if columns else None
    try:
        job, notes = build_copy_job(
            meta,
            entity=entity,
            from_profile=from_profile,
            to_profile=to_profile,
            fetchxml=fx,
            columns=cols,
            key=key,
            action=action,  # type: ignore[arg-type]
        )
    except (ValueError, ET.ParseError) as e:
        raise fail(str(e)) from None
    path = out or Path(f"{job.job}.yaml")
    if path.exists() and not force:
        raise fail(f"{path} exists (pass --force to overwrite)")
    header = (
        f"Copies {entity} from profile '{from_profile}' to '{to_profile}'.\n"
        f"Check it with: d365 validate {path.name}; preview with: d365 run {path.name} --dry-run"
    )
    with history.tracking(path, "cli"):
        path.write_text(dump_job(job, header=header), encoding="utf-8")
    console.print(f"Wrote {path} ({len(job.destinations[0].columns)} columns).")
    for n in notes:
        console.print(f"- {n}", soft_wrap=True)


@app.command("reset-tracking")
def reset_tracking(
    job_file: Annotated[Path, typer.Argument(help="Job YAML file")],
    source: Annotated[
        str | None,
        typer.Option(
            help="Only this change-tracking source or net_changes step (default: all of them)"
        ),
    ] = None,
    profile: ProfileOpt = None,
) -> None:
    """Forget stored change-tracking tokens and net_changes snapshots, so the next run reads
    everything again."""
    from d365tool.cli.jobs import _load, _profile
    from d365tool.jobs.quality import snapshot_scope
    from d365tool.jobs.runner import delta_key
    from d365tool.jobs.transforms import NetChanges
    from d365tool.store import open_store

    job = _load(job_file)
    name, _ = _profile(job, profile)
    names = [n for n, s in job.sources.items() if isinstance(s, DataverseChangesSource)]
    steps = [s for s in job.steps if isinstance(s.transform, NetChanges)]
    if source:
        names = [n for n in names if n == source]
        steps = [s for s in steps if s.name == source]
        if not names and not steps:
            raise fail(f"no change-tracking source or net_changes step '{source}' in {job.job}")
    if not names and not steps:
        raise fail(f"{job.job} has no dataverse_changes sources or net_changes steps")
    with open_store(name) as store:
        for n in names:
            src = job.sources[n]
            src_profile = getattr(src, "profile", None) or name
            store.kv_delete(delta_key(src_profile, job.job, n))
            console.print(f"source {n}: token cleared; the next run reads everything")
        for step in steps:
            store.delete_snapshot(snapshot_scope(job, step))
            console.print(
                f"step {step.name}: snapshot cleared; the next run treats every row as new"
            )
