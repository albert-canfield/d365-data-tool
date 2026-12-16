"""`d365 ui` command: start the local web UI."""

from __future__ import annotations

import threading
import webbrowser
from pathlib import Path
from typing import Annotated

import typer

from d365tool.cli._common import ProfileOpt, err_console, fail

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def ui(
    host: Annotated[
        str, typer.Option(help="Interface to bind (keep it on localhost)")
    ] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port")] = 8765,
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Don't open the browser")
    ] = False,
    profile: ProfileOpt = None,
    jobs: Annotated[
        Path, typer.Option("--jobs", help="Folder of YAML jobs the designer works in")
    ] = Path("jobs"),
) -> None:
    """Start the local web UI and open the browser."""
    import uvicorn

    from d365tool.config import ConfigError, resolve_profile_name
    from d365tool.ui.app import create_app

    if profile:
        try:
            resolve_profile_name(profile)
        except ConfigError as e:
            raise fail(str(e)) from e
    if host not in LOOPBACK:
        err_console.print(
            f"[yellow]Warning:[/yellow] binding to {host} exposes the UI (and your sign-in) "
            "to the network."
        )
    app = create_app(default_profile=profile, allowed_hosts=[host], jobs_dir=jobs)
    shown = "localhost" if host in LOOPBACK else host
    url = f"http://{shown}:{port}/"
    typer.echo(f"D365 Data Tools UI at {url} (Ctrl+C to stop)")
    if not no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
