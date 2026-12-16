"""`d365 desktop` command: the UI in its own window."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from d365tool.cli._common import ProfileOpt, fail


def desktop(
    jobs: Annotated[
        Path | None,
        typer.Option("--jobs", help="Jobs folder (default: Documents/D365 Data Tool/Jobs)"),
    ] = None,
    profile: ProfileOpt = None,
    smoke_test: Annotated[
        bool,
        typer.Option("--smoke-test", help="Start the server, fetch one page and exit (no window)"),
    ] = False,
) -> None:
    """Open the app in its own window."""
    if smoke_test:
        from d365tool.desktop.app import smoke_test as run_smoke

        raise typer.Exit(run_smoke(jobs))
    try:
        import webview  # noqa: F401
    except ImportError as e:
        raise fail(
            "The desktop window needs pywebview: install with `uv sync --extra desktop` "
            "(or `pip install 'd365-data-tool[desktop]'`)."
        ) from e
    from d365tool.config import ConfigError, resolve_profile_name
    from d365tool.desktop.app import run
    from d365tool.desktop.native import webview2_problem

    problem = webview2_problem()
    if problem:
        raise fail(problem)

    if profile:
        try:
            resolve_profile_name(profile)
        except ConfigError as e:
            raise fail(str(e)) from e
    if jobs is not None:
        jobs.mkdir(parents=True, exist_ok=True)
    run(jobs, profile)
