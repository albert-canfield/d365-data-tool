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
)
from d365tool.oscompat import user_path

app = typer.Typer(no_args_is_help=True)

FolderOpt = Annotated[
    Path, typer.Option("--folder", "-f", help="The jobs folder (default: the current folder)")
]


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
        typer.Option("--file", help="Take only this file (folder-relative; repeatable)"),
    ] = None,
) -> None:
    """Zip the jobs, flows, environment and script files of a folder with a manifest.

    Profiles, data connections and secrets are never included."""
    root = user_path(folder).resolve()
    if not root.is_dir():
        raise fail(f"{root}: no such folder")
    try:
        res = export_bundle(root, version, name=name, only=only)
    except BundleError as e:
        raise fail(str(e)) from None
    target = user_path(out) if out else Path(bundle_name(res.manifest))
    if target.suffix.lower() != ".zip":
        raise fail("The bundle file name must end in .zip")
    target.write_bytes(res.data)
    console.print(f"Wrote {target} ({len(res.manifest['files'])} files, version {version}).")
    for s in res.skipped:
        console.print(f"[yellow]Skipped[/yellow] {escape(s)}", soft_wrap=True)


@app.command("import")
def import_(
    bundle: Annotated[Path, typer.Argument(help="Bundle zip file")],
    folder: FolderOpt = Path("."),
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="List what would change; write nothing")
    ] = False,
) -> None:
    """Unpack a bundle into a jobs folder; files it replaces are kept as versions."""
    path = user_path(bundle)
    if not path.is_file():
        raise fail(f"{path}: no such file")
    root = user_path(folder).resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        res = import_bundle(path.read_bytes(), root, dry_run=dry_run)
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
            console.print(f"  {len(items)} {label}: " + ", ".join(items), soft_wrap=True)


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
