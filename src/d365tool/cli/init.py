"""`d365 init`: a starter project folder for jobs and flows."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from d365tool.examples import HERE as EXAMPLES_DIR
from d365tool.examples import examples
from d365tool.jobs import history
from d365tool.oscompat import user_path
from d365tool.schema_export import schema_text

GITIGNORE = """\
# Run logs, staging data and output
logs/
out/
staging/
.drafts/
*.sqlite
*.sqlite-wal
*.sqlite-shm
*.bak

# Secrets stay in the OS keyring; never commit files that might hold them
.env
*.secret
secrets/
"""

ENVIRONMENT = """\
# Values for the dev environment: `d365 flow run <file> --env dev` reads this file.
# Secrets never go here; refer to the OS keyring with keychain:<service>/<name>.
profile: dev
params:
  notify: ops@contoso.example
"""

README = """\
# Jobs project

Jobs and flows for Dynamics 365 / Dataverse, run with the `d365` command.

## Layout

```
jobs/             your jobs (a YAML file with a top-level `job:`) and flows (`flow:`)
environments/     one file per environment with flow param values (dev.yaml)
examples/         small, valid examples; copy one into jobs/ and change it
schemas/          JSON Schema of job and flow files, for editor completion
```

A **job** reads sources, shapes the rows with SQL steps and writes destinations. A **flow**
runs tasks in order: jobs, file actions, loops, branches, mail. Relative paths inside a file
(CSV files, jobs called by a flow) are relative to that file. Keep one job per file and name
the file after the job.

## Check, dry run, run

Always in this order:

```sh
d365 validate jobs/my-job.yaml            # structure and, with a profile, entities and columns
d365 run jobs/my-job.yaml --dry-run       # reads sources, plans every write, changes nothing
d365 run jobs/my-job.yaml                 # the real run
d365 flow run jobs/my-flow.yaml --env dev # a flow, with params from environments/dev.yaml
```

Read the dry-run report (counts, reconciliation, rejected rows) before the real run. Logs
land in `logs/` and are not committed.

## Editor support

Start a job file with this line to get completion and checking in editors that use the YAML
language server (the path is relative to the file):

```yaml
# yaml-language-server: $schema=../schemas/job.schema.json
```

and a flow file with `../schemas/flow.schema.json`. Regenerate the schemas after updating
the tool:

```sh
d365 schema job --out schemas/job.schema.json
d365 schema flow --out schemas/flow.schema.json
```

## MCP clients

`d365 mcp` serves one MCP server for every environment opened in the app (Integrations >
MCP). Switch on the Jobs authoring group there to let a client create and edit files in
`jobs/`; keep writes to Dataverse behind approval. The same order applies: validate, dry
run, run.

## Secrets

Connection secrets live in the OS keyring (`keychain:<service>/<name>`), never in these
files. `.gitignore` keeps logs, staging data and secret-like files out of version control.
"""


def _job_header(kind: str) -> str:
    return f"# yaml-language-server: $schema=../schemas/{kind}.schema.json\n"


def _write(root: Path, rel: str, text: str, force: bool, done: list[str], kept: list[str]) -> None:
    path = root / rel
    if path.exists() and not force:
        kept.append(rel)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with history.tracking(path, "cli"):
        path.write_text(text, encoding="utf-8", newline="\n")
    done.append(rel)


def create_project(root: Path, *, force: bool = False) -> tuple[list[str], list[str]]:
    """Create the starter layout under `root`. Returns (files written, files left alone)."""
    done: list[str] = []
    kept: list[str] = []
    root.mkdir(parents=True, exist_ok=True)
    (root / "jobs").mkdir(exist_ok=True)
    _write(root, "jobs/.gitkeep", "", force, done, kept)
    _write(root, "environments/dev.yaml", ENVIRONMENT, force, done, kept)
    for ex in examples():
        _write(root, f"examples/{ex.name}.yaml", _job_header(ex.kind) + ex.text, force, done, kept)
    for csv in sorted((EXAMPLES_DIR / "data").glob("*.csv")):
        _write(
            root, f"examples/data/{csv.name}", csv.read_text(encoding="utf-8"), force, done, kept
        )
    for kind in ("job", "flow"):
        _write(root, f"schemas/{kind}.schema.json", schema_text(kind), force, done, kept)
    _write(root, ".gitignore", GITIGNORE, force, done, kept)
    _write(root, "README.md", README, force, done, kept)
    return done, kept


def init(
    directory: Annotated[Path, typer.Argument(help="Folder to create or fill.")] = Path("."),
    force: Annotated[bool, typer.Option("--force", help="Overwrite files that exist.")] = False,
) -> None:
    """Create a starter jobs folder: jobs/, environments/dev.yaml, examples/, schemas/,
    .gitignore and a README with the conventions."""
    root = user_path(str(directory)).resolve()
    done, kept = create_project(root, force=force)
    typer.echo(f"Project folder: {root}")
    for rel in done:
        typer.echo(f"  created {rel}")
    for rel in kept:
        typer.echo(f"  kept    {rel} (exists; --force overwrites)")
    typer.echo("Next: copy an example into jobs/, then `d365 validate`, `d365 run --dry-run`.")
