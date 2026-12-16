"""`d365 bundle export / import`: versioned zips of a jobs folder."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from d365tool.cli._common import console, fail
from d365tool.jobs.bundle import (
    MANIFEST,
    BundleError,
    bundle_name,
    export_bundle,
    import_bundle,
    parse_size,
    size_text,
)
from d365tool.oscompat import user_path

app = typer.Typer(no_args_is_help=True)

FolderOpt = Annotated[
    Path, typer.Option("--folder", "-f", help="The jobs folder (default: the current folder)")
]


ROLE_LABELS = {
    "job": ("job", "jobs"),
    "flow": ("flow", "flows"),
    "env": ("environment file", "environment files"),
    "script": ("script", "scripts"),
    "config": ("other YAML file", "other YAML files"),
    "data": ("data file", "data files"),
    "doc": ("doc", "docs"),
}


def _roles(files: list[dict]) -> str:
    counts: dict[str, int] = {}
    for f in files:
        role = str(f.get("role") or "config")
        counts[role] = counts.get(role, 0) + 1
    parts = []
    for role, (one, many) in ROLE_LABELS.items():
        if counts.get(role):
            parts.append(f"{counts[role]} {one if counts[role] == 1 else many}")
    return ", ".join(parts)


@app.command("export")
def export(
    version: Annotated[str, typer.Option("--version", "-v", help="Bundle version, e.g. 1.4.0")],
    folder: FolderOpt = Path("."),
    out: Annotated[
        Path | None, typer.Option("--out", "-o", help="Zip file (default: <name>-<version>.zip)")
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Bundle name")] = None,
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--file",
            help="Take only this file, of any type (folder-relative; repeatable)",
        ),
    ] = None,
    data: Annotated[
        list[str] | None,
        typer.Option(
            "--data",
            help="Also take data files and docs matching this path or glob, relative to the "
            'folder (repeatable), e.g. --data "*.csv" --data README.md',
        ),
    ] = None,
    max_file_size: Annotated[
        str,
        typer.Option("--max-file-size", help="Leave out files larger than this (MB, or e.g. 1GB)"),
    ] = "100",
) -> None:
    """Zip the jobs, flows, environment and script files of a folder with a manifest,
    plus any data files and docs named with --data.

    Profiles, data connections and secrets are never included, nor are hidden files,
    .d365-history/, logs/, .drafts/, databases, keys and programs."""
    root = user_path(folder).resolve()
    if not root.is_dir():
        raise fail(f"{root}: no such folder")
    try:
        limit = parse_size(max_file_size)
        res = export_bundle(root, version, name=name, only=only, data=data, max_file_bytes=limit)
    except BundleError as e:
        msg = str(e)
        if "size limit" in msg:
            msg += " Raise the limit with --max-file-size."
        raise fail(msg) from None
    target = user_path(out) if out else Path(bundle_name(res.manifest))
    if target.suffix.lower() != ".zip":
        raise fail("The bundle file name must end in .zip")
    target.write_bytes(res.data)
    files = res.manifest["files"]
    console.print(
        f"Wrote {escape(str(target))} ({size_text(len(res.data))}; {len(files)} files: "
        f"{_roles(files)}; version {escape(version)}).",
        soft_wrap=True,
    )
    for s in res.skipped:
        console.print(f"[yellow]Skipped[/yellow] {escape(s)}", soft_wrap=True)


@app.command("import")
def import_(
    bundle: Annotated[Path, typer.Argument(help="Bundle zip file")],
    folder: FolderOpt = Path("."),
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="List what would change; write nothing")
    ] = False,
    overwrite_data: Annotated[
        bool,
        typer.Option(
            "--overwrite-data",
            help="Replace data files and docs that already exist with other content "
            "(default: keep them)",
        ),
    ] = False,
) -> None:
    """Unpack a bundle into a jobs folder. Job, flow, environment and script files it
    replaces are kept as versions; existing data files that differ are kept unless
    --overwrite-data."""
    path = user_path(bundle)
    if not path.is_file():
        raise fail(f"{path}: no such file")
    root = user_path(folder).resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        res = import_bundle(path.read_bytes(), root, dry_run=dry_run, overwrite_data=overwrite_data)
    except BundleError as e:
        raise fail(str(e)) from None
    m = res.manifest
    head = "Would import" if dry_run else "Imported"
    console.print(f"{head} {escape(str(m.get('name')))} {escape(str(m.get('version')))}:")
    for label, items in (
        ("new", res.created),
        ("replaced (previous kept as a version)", res.replaced),
        ("unchanged", res.unchanged),
    ):
        if items:
            console.print(f"  {len(items)} {label}: " + escape(", ".join(items)), soft_wrap=True)
    data_rows = (
        ("new", res.data_created),
        ("replaced", res.data_replaced),
        ("unchanged", res.data_unchanged),
        ("kept: they differ (pass --overwrite-data to replace them)", res.data_kept),
    )
    if any(items for _, items in data_rows):
        console.print("Data files and docs:")
        for label, items in data_rows:
            if items:
                console.print(
                    f"  {len(items)} {label}: " + escape(", ".join(items)), soft_wrap=True
                )


@app.command("show")
def show(bundle: Annotated[Path, typer.Argument(help="Bundle zip file")]) -> None:
    """Print a bundle's manifest."""
    path = user_path(bundle)
    try:
        with zipfile.ZipFile(path) as zf:
            data = json.loads(zf.read(MANIFEST).decode("utf-8"))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        raise fail(f"{path}: not a bundle ({e})") from None
    console.print_json(json.dumps(data))
