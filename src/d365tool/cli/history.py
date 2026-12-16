"""`d365 job|flow history / diff / restore / tag`: saved versions of job and flow files."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from d365tool.cli._common import console, fail
from d365tool.jobs import history

FileArg = Annotated[Path, typer.Argument(help="Job or flow YAML file")]


def _file(path: Path) -> Path:
    if not path.is_file():
        raise fail(f"{path}: no such file")
    return path


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def history_cmd(
    file: FileArg,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Show the newest N versions")] = 30,
) -> None:
    """List the saved versions of a file, newest first."""
    fh = history.FileHistory(_file(file))
    versions = fh.versions()
    if not versions:
        console.print(f"{file.name} has no saved versions yet (one is kept at each save).")
        return
    cur = fh.current_hash()
    t = Table("Version", "Saved", "Source", "Size", "Tag", "Note", box=None, pad_edge=False)
    for v in versions[-max(1, limit) :][::-1]:
        label = v.label + (" (current)" if v.hash == cur else "")
        t.add_row(
            label,
            _when(v.time),
            v.source_label,
            f"{v.size:,} B",
            escape(v.tag or ""),
            escape(v.note or ""),
        )
    console.print(t)
    if cur is not None and versions[-1].hash != cur:
        console.print("The file has changed since the newest version (edited outside the app).")
    if len(versions) > limit:
        console.print(f"{len(versions) - limit} older version(s) not shown (--limit).")


def diff_cmd(
    file: FileArg,
    a: Annotated[
        str | None, typer.Argument(help="Version (3, v3, a tag or 'previous'); default previous")
    ] = None,
    b: Annotated[
        str | None, typer.Argument(help="Version to compare with; default: the file")
    ] = None,
) -> None:
    """Show a unified diff between two versions (default: the previous one and the file)."""
    try:
        text = history.unified(_file(file), a, b)
    except history.HistoryError as e:
        raise fail(str(e)) from None
    if not text:
        console.print("No differences.")
        return
    for line in text.splitlines():
        style = (
            "green"
            if line.startswith("+") and not line.startswith("+++")
            else "red"
            if line.startswith("-") and not line.startswith("---")
            else "cyan"
            if line.startswith("@@")
            else None
        )
        console.print(line, style=style, markup=False, highlight=False, soft_wrap=True)


def restore_cmd(
    file: FileArg,
    version: Annotated[str, typer.Argument(help="Version to restore: 3, v3 or a tag")],
) -> None:
    """Write a saved version back to the file (the restore is itself kept as a version)."""
    try:
        v = history.restore(_file(file), version)
    except history.HistoryError as e:
        raise fail(str(e)) from None
    console.print(f"Restored {file.name} ({escape(v.note or '')}); saved as {v.label}.")


def tag_cmd(
    file: FileArg,
    version: Annotated[str, typer.Argument(help="Version to tag: 3, v3, latest")],
    name: Annotated[str, typer.Argument(help="Tag name, e.g. release-1.2 ('' removes it)")],
    note: Annotated[str | None, typer.Option("--note", help="A note kept with the version")] = None,
) -> None:
    """Name a version; tagged versions are never pruned."""
    try:
        v = history.FileHistory(_file(file)).tag(version, name, note)
    except history.HistoryError as e:
        raise fail(str(e)) from None
    if v.tag:
        console.print(f"Tagged {v.label} of {file.name} as '{escape(v.tag)}'.")
    else:
        console.print(f"Removed the tag of {v.label}.")


def keep_cmd(
    count: Annotated[
        int | None, typer.Argument(help="Versions to keep per file (tags are always kept)")
    ] = None,
) -> None:
    """Show or set how many versions are kept per file (default 100)."""
    s = history.load_settings()
    if count is None:
        console.print(f"Keeping the last {s.keep} versions per file (tagged versions always).")
        return
    if count < 1:
        raise fail("Keep at least 1 version.")
    s.keep = count
    history.save_settings(s)
    console.print(f"Keeping the last {history.load_settings().keep} versions per file.")


def attach(app: typer.Typer, kind: str) -> None:
    """Add the history commands to the `job` or `flow` group."""
    app.command("history", help=f"List the saved versions of a {kind} file.")(history_cmd)
    app.command("diff", help=f"Diff two versions of a {kind} file.")(diff_cmd)
    app.command("restore", help=f"Restore a saved version of a {kind} file.")(restore_cmd)
    app.command("tag", help=f"Tag a version of a {kind} file (never pruned).")(tag_cmd)
    app.command("history-keep", help="Show or set how many versions are kept per file.")(keep_cmd)
