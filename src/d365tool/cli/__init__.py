"""`d365` command-line entry point.

Each command group lives in its own module and registers a Typer sub-app here,
so features can be built independently.
"""

from __future__ import annotations

import typer

from d365tool import __version__
from d365tool.cli import (
    auth,
    bc,
    bundle,
    datacon,
    desktop,
    doctor,
    export,
    flows,
    history,
    importcmd,
    init,
    jobnew,
    jobs,
    load,
    mcp,
    meta,
    profile,
    profiles,
    projectcmd,
    query,
    runall,
    runs,
    schedule,
    schema,
    script,
    solutions,
    ssiscmd,
    ui,
)

app = typer.Typer(
    name="d365",
    help="Data tool for Dynamics 365 CE / Dataverse.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

app.add_typer(profiles.app, name="profile", help="Manage connection profiles.")
app.add_typer(auth.app, name="auth", help="Sign in and test connections.")
app.add_typer(bc.app, name="bc", help="Check Business Central profiles; web services.")
app.add_typer(datacon.app, name="connection", help="List and test named data connections.")
app.add_typer(schedule.app, name="schedule", help="Schedule job runs with the OS scheduler.")
app.add_typer(
    flows.app,
    name="flow",
    help="Run and check control flows; their versions (history, diff, restore).",
)
app.add_typer(importcmd.app, name="import", help="Import SSIS projects as YAML jobs.")
app.add_typer(ssiscmd.app, name="ssis", help="Export YAML jobs as SSIS packages and projects.")
app.add_typer(
    projectcmd.app,
    name="project",
    help="Project folders: list, add, remove, show, reimport, check.",
)
app.add_typer(
    solutions.app,
    name="solution",
    help="Solutions: list, compare, components, export, stage, import, publish.",
)
app.add_typer(script.app, name="script", help="C# / VB.NET scripts: compile, convert, compare.")
app.add_typer(
    jobnew.app,
    name="job",
    help="Create job files from templates; reset change tracking; file versions.",
)
history.attach(jobnew.app, "job")
history.attach(flows.app, "flow")
app.add_typer(
    bundle.app, name="bundle", help="Export and import versioned bundles of a jobs folder."
)
app.command("meta", help="Show an entity's fields, keys and relationships.")(meta.meta)
app.command("export", help="Read one entity to a CSV file.")(export.export)
app.command("query", help="Run SQL against Dataverse (or --explain it).")(query.query)
app.command("doctor", help="Check the local store and the connection.")(doctor.doctor)
app.command("load", help="Create / update / upsert / delete records from a file.")(load.load)
app.add_typer(runs.app, name="runs", help="Show run history; `runs prune` deletes old runs.")
app.command("run", help="Run a YAML job (--dry-run to plan only).")(jobs.run)
app.command("validate", help="Check a YAML job against live metadata (read-only).")(jobs.validate)
app.command("run-all", help="Run several jobs in dependency order.")(runall.run_all)
app.command("schema", help="Print the JSON Schema of a job, flow, checks or connections file.")(
    schema.schema
)
app.command(
    "data-profile",
    help="Profile a data file or staged table: column statistics, keys, dependencies.",
)(profile.data_profile)
app.command("init", help="Create a starter jobs folder (jobs, environments, examples).")(init.init)
app.command("mcp", help="Start the MCP server.")(mcp.mcp)
app.command("ui", help="Start the local web UI and open the browser.")(ui.ui)
app.command("desktop", help="Open the app in its own window.")(desktop.desktop)


@app.command("version")
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


def main() -> None:
    from d365tool.cli._common import run_app
    from d365tool.oscompat import ensure_utf8_stdio

    ensure_utf8_stdio()
    run_app(app)
