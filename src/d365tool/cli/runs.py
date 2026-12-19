"""`d365 runs` command."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import click
import typer
from rich.table import Table
from typer.core import TyperGroup

from d365tool.cli._common import ProfileOpt, console, fail, load_profile
from d365tool.cli.revert import revert as _revert_cmd
from d365tool.jobs import journal
from d365tool.jobs.control import STALE_S, StoreRunControl, mark_interrupted, read_events
from d365tool.jobs.execution import RunState
from d365tool.oscompat import remove_tree
from d365tool.store import Store, open_store


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def _duration(r: dict[str, Any]) -> str:
    if not r.get("finished_at"):
        return ""
    return f"{r['finished_at'] - r['started_at']:.1f}s"


def runs(
    run_id: Annotated[int | None, typer.Argument(help="Show one run")] = None,
    profile: ProfileOpt = None,
    limit: Annotated[int, typer.Option(help="How many runs to list")] = 20,
    show_trace: Annotated[
        bool,
        typer.Option(
            "--trace",
            help="With a job or flow run: where it is or stopped (progress.json) and its "
            "latest journal events (events.jsonl)",
        ),
    ] = False,
    errors: Annotated[
        bool, typer.Option("--errors", help="With --trace: only errors, retries and warnings")
    ] = False,
    last: Annotated[int, typer.Option("--last", help="With --trace: events to show")] = 30,
) -> None:
    """Show run history, or one run's summary and log folder."""
    name, _ = load_profile(profile)
    with open_store(name) as store:
        mark_interrupted(store)
        left = store.open_logic_toggles()
        if left:
            console.print(
                f"[yellow]{len(left)} plug-in step(s), workflow(s) or audit setting(s) were left "
                f"switched off by a load[/yellow]; see d365 runs restore-logic --profile {name}",
                soft_wrap=True,
            )
        if run_id is None:
            rows = store.list_runs(limit)
            if not rows:
                console.print(f"No runs yet in profile '{name}'.")
                return
            t = Table(title=f"Runs ({name})")
            for c in ("Id", "Kind", "Target", "Status", "Started", "Duration"):
                t.add_column(c)
            for c in ("Read", "Written", "Failed"):
                t.add_column(c, justify="right")
            for r in rows:
                t.add_row(
                    str(r["id"]),
                    r["kind"],
                    r["target"] or "",
                    r["status"],
                    _when(r["started_at"]),
                    _duration(r),
                    str(r["rows_read"]),
                    str(r["rows_written"]),
                    str(r["rows_failed"]),
                )
            console.print(t)
            return
        r = store.get_run(run_id)
        if r is None:
            raise fail(f"No run {run_id} in profile '{name}'.")
        wr = store.get_write_run(run_id)
        ctl = store.control_get(run_id)
    t = Table(title=f"Run {run_id}", show_header=False)
    t.add_column(style="bold")
    t.add_column()
    t.add_row("Kind", r["kind"])
    t.add_row("Target", r["target"] or "")
    t.add_row("Status", r["status"])
    from d365tool.revert.status import mark

    m = mark(r)
    if m and m.get("reverted_by") is not None:
        t.add_row("Revert", f"reverted by run {m['reverted_by']}")
    elif m:
        what = "dry run of the revert of" if m.get("dry_run") else "reverts"
        t.add_row("Revert", f"{what} run {m['reverts']}")
    t.add_row("Started", _when(r["started_at"]))
    t.add_row("Finished", _when(r["finished_at"]))
    t.add_row("Duration", _duration(r))
    t.add_row("Rows read", str(r["rows_read"]))
    t.add_row("Written", str(r["rows_written"]))
    t.add_row("Failed", str(r["rows_failed"]))
    if wr:
        t.add_row("Action", wr["action"])
        t.add_row("Plan", wr["plan_id"])
        if wr["summary_json"]:
            s = json.loads(wr["summary_json"])
            for k, v in sorted(s.get("counts", {}).items()):
                t.add_row(f"  {k}", str(v))
            if s.get("throttled_requests"):
                t.add_row("Throttled", f"{s['throttled_requests']} ({s['throttle_wait_s']:.1f}s)")
            t.add_row("Requests", str(s.get("requests", "")))
    elif r["detail"]:
        t.add_row("Detail", r["detail"])
    if ctl:
        t.add_row("State", ctl["state"])
    console.print(t)
    if r["kind"] == "job" and r["status"] in ("stopped", "interrupted", "failed", "paused"):
        console.print(f"Resume with: d365 run <job file> --resume {run_id} --profile {name}")
    if r["kind"] == "flow" and r["status"] in ("stopped", "interrupted", "failed", "paused"):
        console.print(f"Resume with: d365 flow run <flow file> --resume {run_id} --profile {name}")
    if wr:
        console.print(f"Logs: {wr['log_dir']}", soft_wrap=True)
    if wr and r["status"] in ("failed", "interrupted", "running"):
        console.print(f"Resume with: d365 load --resume {run_id} --profile {name}")
    if show_trace:
        _print_trace(r, ctl, errors, last)


def _run_folder(r: dict[str, Any], ctl: dict[str, Any] | None) -> Path | None:
    detail: dict[str, Any] = {}
    for raw in (ctl["detail"] if ctl else None, r.get("detail")):
        try:
            got = json.loads(raw or "{}")
        except ValueError:
            continue
        if isinstance(got, dict):
            detail.update(got)
    return Path(detail["log_dir"]) if detail.get("log_dir") else None


def _print_trace(
    r: dict[str, Any], ctl: dict[str, Any] | None, errors_only: bool, last: int
) -> None:
    folder = _run_folder(r, ctl)
    if folder is None or not folder.is_dir():
        console.print("This run has no run folder with a trace.")
        return
    prog = journal.read_progress(folder)
    if prog:
        t = Table(title="Where it is", show_header=False)
        t.add_column(style="bold")
        t.add_column()
        cp = prog.get("last_checkpoint") or {}
        t.add_row("Status", str(prog.get("status") or ""))
        t.add_row("Updated", str(prog.get("updated_at") or ""))
        t.add_row("Node", str(prog.get("current_node") or ""))
        if prog.get("stage"):
            t.add_row("Stage", str(prog["stage"]))
        if cp:
            extra = ", ".join(f"{k} {v}" for k, v in cp.items() if k not in ("key", "ts"))
            t.add_row("Last checkpoint", f"{cp.get('key')} ({extra})" if extra else cp["key"])
        tasks = prog.get("tasks")
        if tasks:
            t.add_row(
                "Tasks",
                f"{tasks.get('done', 0)} of {tasks.get('total', 0)} done, "
                f"{tasks.get('failed', 0)} failed, {tasks.get('skipped', 0)} skipped, "
                f"{tasks.get('pending', 0)} not started",
            )
            if tasks.get("running"):
                t.add_row("Running", ", ".join(tasks["running"]))
        else:
            for k in ("read", "written", "failed"):
                t.add_row(f"Rows {k}", f"{prog.get('rows_' + k, 0):,}")
            t.add_row("Retries", str(prog.get("retries", 0)))
        err = prog.get("last_error")
        if err:
            what = err.get("where") or err.get("what") or ""
            t.add_row("Last error", f"{what}: {err.get('message', '')}".strip(": "))
            if err.get("request_id"):
                t.add_row("Request id", str(err["request_id"]))
        for w in prog.get("waiting_on") or []:
            t.add_row("Waiting on", f"{w.get('what')} ({w.get('for_s')}s)")
        console.print(t)
    events, total = journal.read_events(folder, last=last, errors_only=errors_only)
    what = "errors, retries and warnings" if errors_only else "events"
    console.print(f"{total} {what} in {folder / journal.EVENTS}; the last {len(events)}:")
    for e in events:
        _print_journal_line(e)


def _print_journal_line(e: dict[str, Any]) -> None:
    parts = [str(e.get("ts", ""))[11:23], str(e.get("kind", ""))]
    if e.get("node"):
        parts.append(str(e["node"]))
    if e.get("rows") is not None:
        parts.append(f"{e['rows']}" + (f"/{e['total']}" if e.get("total") else "") + " rows")
    for k in ("key", "what", "batch", "attempt", "status", "code", "delay_s"):
        if e.get(k) is not None:
            parts.append(f"{k}={e[k]}")
    if e.get("message"):
        parts.append(str(e["message"]))
    if e.get("request_id"):
        parts.append(f"request id {e['request_id']}")
    console.print("  ".join(parts), markup=False, highlight=False, soft_wrap=True)
    if e.get("traceback"):
        console.print(str(e["traceback"]), markup=False, highlight=False, style="dim")


class _RunsGroup(TyperGroup):
    """`d365 runs [ID]` keeps working; `d365 runs prune` is an extra subcommand."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if not args or (args[0] not in self.commands and args[0] not in ("--help", "-h")):
            args = ["show", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(cls=_RunsGroup, add_completion=False, no_args_is_help=False)
app.command("show", help="Show run history, or one run's summary.")(runs)
app.command("revert")(_revert_cmd)


def run_folders(store: Store, row: dict[str, Any]) -> list[Path]:
    paths: list[str] = []
    wr = store.get_write_run(row["id"])
    if wr:
        paths.append(wr["log_dir"])
    try:
        d = json.loads(row["detail"] or "{}")
        if isinstance(d, dict) and d.get("log_dir"):
            paths.append(d["log_dir"])
    except ValueError:
        pass
    return [Path(p) for p in dict.fromkeys(paths)]


def prune_store(store: Store, cutoff: float, dry_run: bool) -> tuple[int, int]:
    """Delete finished runs started before `cutoff`, with their log folders. Returns
    (runs, folders)."""
    old = [
        dict(r)
        for r in store.conn.execute(
            "SELECT * FROM runs WHERE started_at < ? AND status NOT IN ('running', 'paused')",
            (cutoff,),
        )
    ]
    folders = 0
    kept = 0
    for r in old:
        locked = False
        for f in run_folders(store, r):
            if f.is_dir():
                if dry_run or remove_tree(f):
                    folders += 1
                else:
                    locked = True
        if locked:
            # A file in the folder is still open (Windows); keep the record so a later
            # prune tries again.
            kept += 1
            continue
        if not dry_run:
            with store.tx() as c:
                for table in (
                    "write_ops",
                    "write_checkpoints",
                    "write_runs",
                    "run_control",
                    "run_checkpoints",
                    "run_events",
                ):
                    c.execute(f"DELETE FROM {table} WHERE run_id=?", (r["id"],))
                c.execute("DELETE FROM runs WHERE id=?", (r["id"],))
    return len(old) - kept, folders


@app.command("prune")
def prune(
    profile: ProfileOpt = None,
    older_than: Annotated[
        int | None, typer.Option(help="Days to keep (default: the profile's retention_days)")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be deleted")] = False,
) -> None:
    """Delete old run records and their log folders."""
    name, prof = load_profile(profile)
    days = older_than if older_than is not None else prof.retention_days
    if days < 0:
        raise fail("--older-than must be zero or more")
    cutoff = time.time() - days * 86400
    with open_store(name) as store:
        n, folders = prune_store(store, cutoff, dry_run)
    verb = "Would delete" if dry_run else "Deleted"
    console.print(f"{verb} {n} run(s) older than {days} days and {folders} log folder(s) ({name}).")


def _command(run_id: int, profile: str | None, cmd: str) -> None:
    name, _ = load_profile(profile)
    with open_store(name) as store:
        mark_interrupted(store)
        try:
            ctl = StoreRunControl.attach(store, run_id)
        except KeyError:
            raise fail(f"Run {run_id} in profile '{name}' can't be controlled.") from None
        before = ctl.state
        ctl.command(cmd)  # type: ignore[arg-type]
        after = ctl.state
    if after == before:
        raise fail(f"Run {run_id} is {before.value}; '{cmd}' does nothing now.")
    console.print(f"Run {run_id}: {before.value} -> {after.value}")


@app.command("pause")
def pause(
    run_id: Annotated[int, typer.Argument(help="Run to pause")], profile: ProfileOpt = None
) -> None:
    """Pause a running job at its next unit of work (page, step, batch)."""
    _command(run_id, profile, "pause")


@app.command("resume")
def resume(
    run_id: Annotated[int, typer.Argument(help="Paused run to continue")],
    profile: ProfileOpt = None,
) -> None:
    """Continue a paused run (a stopped or interrupted one: d365 run JOB --resume ID)."""
    _command(run_id, profile, "resume")


@app.command("stop")
def stop(
    run_id: Annotated[int, typer.Argument(help="Run to stop")], profile: ProfileOpt = None
) -> None:
    """Stop a run after the work in flight; it keeps its checkpoints and can be resumed."""
    _command(run_id, profile, "stop")


def _print_event(eid: int, e: Any) -> None:
    parts = [datetime.fromtimestamp(e.ts).strftime("%H:%M:%S"), e.kind]
    if e.node:
        parts.append(e.node)
    if e.rows is not None:
        parts.append(f"{e.rows}" + (f"/{e.total}" if e.total else "") + " rows")
    if e.message:
        parts.append(e.message)
    console.print("  ".join(parts), markup=False, highlight=False, soft_wrap=True)


@app.command("status")
def status(
    run_id: Annotated[int, typer.Argument(help="Run to show")],
    profile: ProfileOpt = None,
    follow: Annotated[
        bool, typer.Option("--follow", "-f", help="Keep printing events until the run ends")
    ] = False,
    last: Annotated[int, typer.Option(help="Events to show")] = 20,
) -> None:
    """A run's state, heartbeat and latest events."""
    name, _ = load_profile(profile)
    with open_store(name) as store:
        mark_interrupted(store)
        ctl = store.control_get(run_id)
        run = store.get_run(run_id)
        if run is None:
            raise fail(f"No run {run_id} in profile '{name}'.")
        state = ctl["state"] if ctl else run["status"]
        hb = ""
        if ctl and ctl["heartbeat"]:
            age = time.time() - ctl["heartbeat"]
            hb = f", heartbeat {age:.0f}s ago" + (" (stale)" if age > STALE_S else "")
        console.print(
            f"Run {run_id} ({run['kind']} {run['target'] or ''}): {state}{hb}", soft_wrap=True
        )
        events = read_events(store, run_id, 0, 100000)
        since = 0
        for eid, e in events[-last:] if last else []:
            _print_event(eid, e)
        if events:
            since = events[-1][0]
        if not follow:
            return
        final = {s.value for s in RunState} - {
            "queued",
            "running",
            "pausing",
            "paused",
            "stopping",
        }
        try:
            while True:
                for eid, e in read_events(store, run_id, since):
                    _print_event(eid, e)
                    since = eid
                mark_interrupted(store)
                row = store.control_get(run_id)
                if row is None or row["state"] in final:
                    console.print(f"Run {run_id}: {row['state'] if row else 'unknown'}")
                    return
                time.sleep(0.5)
        except KeyboardInterrupt:
            return


@app.command("restore-logic")
def restore_logic(
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="List what is switched off; change nothing")
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Also switch back on items whose load may still be running"),
    ] = False,
) -> None:
    """Switch back on plug-in steps, workflows and auditing that a load left switched off."""
    from d365tool.cli._common import make_client, run
    from d365tool.write.logic import restore_open

    name, prof = load_profile(profile)
    with open_store(name) as store:
        rows = store.open_logic_toggles()
        if not rows:
            console.print(f"Nothing is left switched off ({name}).")
            return
        if not dry_run and not prof.allow_writes:
            raise fail(
                f"Profile '{name}' is read-only; set `allow_writes: true` to switch back on."
            )

        async def go() -> Any:
            if dry_run:
                return await restore_open(None, store, force=force, dry_run=True)
            async with make_client(prof) as client:
                return await restore_open(client, store, force=force)

        res = run(go())
    t = Table(title=f"Left switched off by loads ({name})")
    for c in ("Item", "Switched off by", "Since", "Last error"):
        t.add_column(c)
    for r in rows:
        label = (
            f"auditing on {r['entity']}"
            if r["kind"] == "auditing"
            else (f"{r['kind'].replace('_', ' ')} '{r['name']}' ({r['entity']})")
        )
        t.add_row(label, r["owner"], _when(r["disabled_at"]), r["error"] or "")
    console.print(t)
    verb = "Would switch back on" if dry_run else "Switched back on"
    for x in res.restored:
        console.print(f"{verb}: {x}", soft_wrap=True)
    for x in res.held:
        console.print(
            f"[yellow]Left alone[/yellow] (its load may still be running; --force): {x}",
            soft_wrap=True,
        )
    if res.failed:
        for x in res.failed:
            console.print(f"[red]Failed:[/red] {x}", soft_wrap=True)
        raise typer.Exit(1)
