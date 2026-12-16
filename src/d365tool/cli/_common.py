"""Helpers shared by CLI commands."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, TypeVar

import typer
from rich.console import Console
from rich.markup import escape

from d365tool.auth import build_token_provider
from d365tool.client import DataverseClient, DataverseError
from d365tool.config import ConfigError, Profile, get_profile
from d365tool.store import notices
from d365tool.store.errors import StoreError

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
    """Run a coroutine, turning Dataverse/config/store errors into clean CLI failures."""
    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except DataverseError as e:
        raise fail(str(e)) from e
    except (ConfigError, StoreError) as e:
        raise fail(str(e)) from e
    except Exception as e:
        if type(e).__module__.startswith("azure"):
            raise fail(f"Sign-in failed: {e}") from e
        raise


def print_notice(n: notices.Notice) -> None:
    err_console.print(f"[yellow]Warning:[/yellow] {escape(n.text)}", soft_wrap=True)


def run_app(app: Callable[..., Any], **kwargs: Any) -> None:
    """Run the CLI app; a data-file problem (saved by a newer version, busy, disk full,
    read-only) ends it with a one-line error and exit code 1 instead of a traceback, and
    store notices are printed as warnings."""
    notices.subscribe(print_notice)
    try:
        app(**kwargs)
    except StoreError as e:
        err_console.print(f"[red]Error:[/red] {escape(str(e))}", soft_wrap=True)
        raise SystemExit(1) from None
    finally:
        notices.unsubscribe(print_notice)
