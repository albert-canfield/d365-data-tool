"""`d365 doctor` command."""

from __future__ import annotations

import shutil
import subprocess
from typing import Annotated

import typer

from d365tool.cli._common import ProfileOpt, console, make_client, run
from d365tool.config import (
    AuthMode,
    ConfigError,
    load_profiles,
    profiles_path,
    resolve_profile_name,
    store_path,
)
from d365tool.store import SCHEMA_VERSION, open_store


def _ok(msg: str) -> None:
    console.print(f"[green]ok[/green]    {msg}")


def _bad(msg: str) -> None:
    console.print(f"[red]FAIL[/red]  {msg}")


def _warn(msg: str) -> None:
    console.print(f"[yellow]warn[/yellow]  {msg}")


def doctor(
    profile: ProfileOpt = None,
    rebuild_cache: Annotated[
        bool,
        typer.Option("--rebuild-cache", help="Drop cached metadata (it is re-fetched on demand)"),
    ] = False,
    online: Annotated[bool, typer.Option("--online", help="Also call WhoAmI")] = False,
) -> None:
    """Check the local store, profiles, az CLI and (optionally) the connection."""
    failed = False
    try:
        profiles = load_profiles()
        _ok(f"profiles file {profiles_path()} ({len(profiles)} profile(s))")
    except ConfigError as e:
        _bad(f"profiles file invalid: {e}")
        raise typer.Exit(1) from None

    try:
        name = resolve_profile_name(profile, profiles)
    except ConfigError as e:
        _warn(str(e))
        raise typer.Exit(1 if profile else 0) from None
    prof = profiles[name]

    path = store_path(name)
    try:
        with open_store(name) as store:
            result = store.integrity_check()
            (_ok if result == "ok" else _bad)(f"store {path}: integrity {result}")
            failed |= result != "ok"
            _ok(
                f"schema version {store.schema_version()} (latest {SCHEMA_VERSION}), "
                f"journal {store.journal_mode()}"
            )
            if rebuild_cache:
                store.clear_caches()
                _ok("metadata cache cleared")
    except Exception as e:
        _bad(f"store {path}: {e}")
        failed = True

    if prof.auth == AuthMode.AZCLI:
        az = shutil.which("az")
        if not az:
            _bad("az CLI not found on PATH")
            failed = True
        else:
            _ok(f"az CLI at {az}")
            try:
                proc = subprocess.run(
                    [az, "account", "show", "--query", "user.name", "-o", "tsv"],
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                if proc.returncode == 0:
                    _ok(f"az signed in as {proc.stdout.strip()}")
                else:
                    _bad("az CLI not signed in (run `az login`)")
                    failed = True
            except (subprocess.TimeoutExpired, OSError) as e:
                _bad(f"az CLI check failed: {e}")
                failed = True

    if online:

        async def whoami() -> dict:
            async with make_client(prof) as c:
                return await c.whoami()

        who = run(whoami())
        _ok(f"WhoAmI: user {who.get('UserId')}")
    raise typer.Exit(1 if failed else 0)
