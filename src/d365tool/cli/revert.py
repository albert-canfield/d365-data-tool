"""`d365 runs revert RUN_ID`: undo a real run (a dry run of the revert first, then the
revert for real once confirmed)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

import typer
from rich.markup import escape

from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client

SHOWN = 10


def _when(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return ""


def print_summary(rep: dict[str, Any]) -> None:
    """What a revert dry run planned: per table and environment, files, skipped, sent."""
    what = f"run {rep['reverts']} ({rep['reverted_kind']} {rep.get('name') or ''})".strip()
    console.print(
        f"[bold]Dry run of the revert of {escape(what)}[/bold] (revert run {rep['run_id']}): "
        "nothing was written.",
        soft_wrap=True,
    )
    for e in rep.get("errors") or []:
        console.print(f"[red]Error:[/red] {escape(e)}", soft_wrap=True)
    for w in rep.get("warnings") or []:
        console.print(f"[yellow]Warning:[/yellow] {escape(w)}", soft_wrap=True)
    for line in rep.get("lines") or []:
        skipped = f"; {line['skipped']} left alone" if line["skipped"] else ""
        console.print(
            f"  {escape(line['table'])} ({escape(line['label'])}, run {line['source_run']}): "
            f"{line['what']}{skipped} - on {escape(line['profile'])} {escape(line['url'])}",
            soft_wrap=True,
        )
    t = rep.get("totals") or {}
    if t.get("files_restore") or t.get("files_remove") or t.get("files_skipped"):
        console.print(
            f"  files: restore {t.get('files_restore', 0)}, remove {t.get('files_remove', 0)}"
            + (f", {t['files_skipped']} left alone" if t.get("files_skipped") else "")
        )
        for f in rep.get("files") or []:
            verb = "restore" if f["op"] == "restore" else "remove"
            console.print(f"    {verb} {escape(f['path'])}", soft_wrap=True)
    skipped = rep.get("skipped") or []
    if skipped:
        console.print(f"[yellow]Left alone ({len(skipped)}):[/yellow]")
        for x in skipped[:SHOWN]:
            rid = x.get("key") or x.get("record_id")
            console.print(
                f"    {escape(x['entity'])} {escape(str(rid))}: {escape(x['why'])}", soft_wrap=True
            )
        if len(skipped) > SHOWN:
            console.print(f"    ... and {len(skipped) - SHOWN} more (see the workbook)")
    for f in rep.get("files_skipped") or []:
        console.print(f"    file {escape(f['path'])}: {escape(f['why'])}", soft_wrap=True)
    sent = rep.get("sent") or []
    if sent:
        console.print(
            f"[yellow]Sent - can't be recalled; tell the recipient ({len(sent)}):[/yellow]"
        )
        for s in sent[:SHOWN]:
            console.print(
                f"    {escape(s.get('kind') or '')} {escape(s.get('target') or '')}: "
                f"{escape(s.get('what') or '')} at {_when(s.get('at'))}",
                soft_wrap=True,
            )
    if rep.get("review_file"):
        console.print(f"Review workbook: {rep['review_file']}", soft_wrap=True)


def print_result(rep: dict[str, Any]) -> None:
    r = rep.get("results") or {}
    console.print(
        f"Revert run {rep['run_id']} of run {rep['reverts']}: {rep['status']}; restored "
        f"{r.get('restored', 0)}, deleted {r.get('deleted', 0)}, recreated "
        f"{r.get('recreated', 0)}, files {r.get('files_done', 0)}"
        + (
            f"; changed since the run (not written) {r['changed_since_run']}"
            if r.get("changed_since_run")
            else ""
        )
        + (f"; failed {r['failed']}" if r.get("failed") else "")
        + (f"; not sent {r['not_sent']}" if r.get("not_sent") else ""),
        soft_wrap=True,
    )
    for e in rep.get("errors") or []:
        console.print(f"[red]Error:[/red] {escape(e)}", soft_wrap=True)
    if rep.get("review_file"):
        console.print(f"Review workbook: {rep['review_file']}", soft_wrap=True)


def revert(
    run_id: Annotated[int, typer.Argument(help="Run to revert (a job, flow or revert run)")],
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Only plan the revert and write its review workbook"),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation")] = False,
) -> None:
    """Undo a real run: write back the values its records had before, delete the records it
    created, recreate the ones it deleted (same id), restore the local files it replaced.
    Records changed since the run are left alone and listed. A dry run of the revert comes
    first; the revert is written only once confirmed."""
    from d365tool.cli._common import run
    from d365tool.revert.service import (
        Connections,
        RevertRefused,
        check_writes,
        plan_of,
        revert_dry_run,
        revert_for_real,
    )
    from d365tool.store import open_store

    name, _ = load_profile(profile)

    def connections() -> Connections:
        return Connections(client_factory=lambda p: make_client(p))

    with open_store(name) as store:
        conns = connections()

        async def dry() -> dict[str, Any]:
            try:
                return await revert_dry_run(store, name, run_id, conns=conns)
            finally:
                await conns.aclose()

        try:
            rep = run(dry())
        except RevertRefused as e:
            raise fail(f"Refused: {e}") from None
        print_summary(rep)
        if rep["status"] != "planned":
            raise typer.Exit(1)
        if dry_run:
            if rep.get("has_work"):
                console.print(f"To write it: d365 runs revert {run_id} --profile {name}")
            return
        if not rep.get("has_work"):
            raise fail("Nothing to revert: every record and file is left alone.")
        try:
            check_writes(plan_of(store, run_id, int(rep["run_id"]))[1], conns)
        except RevertRefused as e:
            raise fail(f"Refused: {e}") from None
        if not yes:
            envs = ", ".join(f"{p} ({u})" for p, u in rep.get("environments") or [])
            typer.confirm(f"Revert run {run_id} for real on {envs}?", abort=True)
        conns = connections()

        async def real() -> dict[str, Any]:
            try:
                return await revert_for_real(
                    store,
                    name,
                    run_id,
                    conns=conns,
                    confirmed=True,
                    plan_run=int(rep["run_id"]),
                    on_event=None,
                )
            finally:
                await conns.aclose()

        try:
            done = run(real())
        except RevertRefused as e:
            raise fail(f"Refused: {e}") from None
    print_result(done)
    raise typer.Exit(0 if done["status"] == "ok" else 1)
