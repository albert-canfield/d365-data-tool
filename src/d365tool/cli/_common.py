"""Helpers shared by CLI commands."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Annotated, TypeVar

import typer
from rich.console import Console
from rich.markup import escape

from d365tool.auth import build_token_provider
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import ConfigError, Profile, get_profile

T = TypeVar("T")
console = Console()
err_console = Console(stderr=True)

ProfileOpt = Annotated[
    str | None,
    typer.Option("--profile", "-p", help="Profile name (default: 'default' or the only one)."),
]


def fail(message: str, code: int = 1) -> typer.Exit:
    err_console.print(f"[red]Error:[/red] {escape(message)}")
    return typer.Exit(code)


def load_profile(name: str | None) -> tuple[str, Profile]:
    try:
        return get_profile(name)
    except ConfigError as e:
        raise fail(str(e)) from e


def make_client(profile: Profile) -> DataverseClient:
    return DataverseClient(profile, token_provider=build_token_provider(profile))


def run[T](coro: Awaitable[T]) -> T:
    """Run a coroutine, turning Dataverse/config errors into clean CLI failures."""
    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except DataverseError as e:
        raise fail(str(e)) from e
    except ConfigError as e:
        raise fail(str(e)) from e
    except Exception as e:
        if type(e).__module__.startswith("azure"):
            raise fail(f"Sign-in failed: {e}") from e
        raise
