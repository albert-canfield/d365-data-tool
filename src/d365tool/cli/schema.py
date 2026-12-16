"""`d365 schema`: JSON Schema of the job, flow, checks and connections files."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from d365tool.oscompat import user_path
from d365tool.schema_export import KINDS, UnknownSchema, schema_text

SchemaKind = Annotated[str, typer.Argument(help=f"One of: {', '.join(KINDS)}.")]
Out = Annotated[
    Path | None, typer.Option("--out", "-o", help="Write the schema to this file instead.")
]


def schema(kind: SchemaKind, out: Out = None) -> None:
    """Print the JSON Schema of a job, flow, checks or connections file.

    Point an editor at it with a first line like
    `# yaml-language-server: $schema=schemas/job.schema.json`.
    """
    try:
        text = schema_text(kind.strip().lower())
    except UnknownSchema as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from None
    if out is None:
        typer.echo(text, nl=False)
        return
    target = user_path(str(out))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    typer.echo(f"Wrote {target}", err=True)
