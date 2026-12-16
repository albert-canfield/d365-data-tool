"""`d365 profile` commands."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.table import Table

from d365tool.cli._common import console, fail
from d365tool.config import (
    AuthMode,
    ConfigError,
    Profile,
    ProfileKind,
    load_profiles,
    profiles_path,
    save_profiles,
)

app = typer.Typer(no_args_is_help=True)


def _load() -> dict[str, Profile]:
    try:
        return load_profiles()
    except ConfigError as e:
        raise fail(str(e)) from e


@app.command("add")
def add(
    name: Annotated[str, typer.Argument(help="Profile name, e.g. dev")],
    url: Annotated[
        str | None,
        typer.Option(
            help="Environment URL: https://org.crm.dynamics.com (Dataverse), "
            "https://contoso.operations.dynamics.com (fo); optional for bc"
        ),
    ] = None,
    kind: Annotated[
        ProfileKind, typer.Option(help="dataverse, fo (Finance & Operations) or bc")
    ] = ProfileKind.DATAVERSE,
    environment: Annotated[
        str | None, typer.Option(help="bc: environment name, e.g. production or sandbox")
    ] = None,
    company: Annotated[
        str | None,
        typer.Option(help="bc: company name or id; fo: dataAreaId for rows that have none"),
    ] = None,
    api: Annotated[
        str | None, typer.Option(help="bc: custom API route publisher/group/version")
    ] = None,
    cross_company: Annotated[
        bool, typer.Option(help="fo: read and write across companies (cross-company=true)")
    ] = False,
    auth: Annotated[AuthMode, typer.Option(help="Sign-in mode")] = AuthMode.AZCLI,
    tenant: Annotated[str | None, typer.Option(help="Tenant id")] = None,
    client_id: Annotated[str | None, typer.Option(help="App (client) id")] = None,
    secret_ref: Annotated[
        str | None, typer.Option(help="keychain:<service>/<name> for service-principal")
    ] = None,
    store_secret: Annotated[
        bool,
        typer.Option(
            "--store-secret", help="Prompt for a client secret and keep it in the keyring"
        ),
    ] = False,
    allow_writes: Annotated[bool, typer.Option(help="Allow write operations")] = False,
    cert_path: Annotated[
        str | None, typer.Option(help="PEM/PFX file (service-principal-cert)")
    ] = None,
    cert_password_ref: Annotated[
        str | None, typer.Option(help="keychain:<service>/<name> for the PFX password")
    ] = None,
    federated_token_file: Annotated[
        str | None, typer.Option(help="Federated token file (workload-identity)")
    ] = None,
    multiplex: Annotated[
        list[str] | None, typer.Option(help="Other profile to share traffic with (repeatable)")
    ] = None,
    retention_days: Annotated[int, typer.Option(help="Keep run logs this many days")] = 90,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing profile")] = False,
) -> None:
    """Add a connection profile."""
    profiles = _load()
    if name in profiles and not force:
        raise fail(f"Profile '{name}' exists; use --force to overwrite.")
    if store_secret:
        from d365tool.config import store_secret as save_secret

        secret = typer.prompt("Client secret", hide_input=True)
        secret_ref = secret_ref or f"keychain:d365tool/{name}"
        try:
            save_secret(secret_ref, secret)
        except ConfigError as e:
            raise fail(str(e)) from e
    if url is None and kind != ProfileKind.BC:
        raise fail("--url is required (except for bc profiles)")
    try:
        profiles[name] = Profile(
            url=url or "",
            kind=kind,
            environment=environment,
            company=company,
            api=api,
            cross_company=cross_company,
            auth=auth,
            tenant=tenant,
            client_id=client_id,
            secret_ref=secret_ref,
            allow_writes=allow_writes,
            cert_path=cert_path,
            cert_password_ref=cert_password_ref,
            federated_token_file=federated_token_file,
            multiplex=multiplex or [],
            retention_days=retention_days,
        )
    except ValueError as e:
        raise fail(str(e)) from e
    save_profiles(profiles)
    console.print(f"Saved profile [bold]{name}[/bold] to {profiles_path()}")


@app.command("list")
def list_() -> None:
    """List profiles."""
    profiles = _load()
    if not profiles:
        console.print("No profiles. Add one with `d365 profile add`.")
        return
    table = Table("Name", "Kind", "URL", "Auth", "Writes")
    for n, p in profiles.items():
        url = p.url
        if p.kind == ProfileKind.BC:
            url = f"{p.url} ({p.tenant}/{p.environment}{'/' + p.company if p.company else ''})"
        table.add_row(n, p.kind.value, url, p.auth.value, "yes" if p.allow_writes else "no")
    console.print(table)


@app.command("show")
def show(name: str) -> None:
    """Show one profile."""
    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    table = Table("Field", "Value", show_header=False)
    for k, v in profiles[name].model_dump(mode="json").items():
        table.add_row(k, "" if v is None else str(v))
    console.print(table)


@app.command("set")
def set_(
    name: str,
    allow_writes: Annotated[
        bool | None,
        typer.Option("--allow-writes/--read-only", help="Turn writes on or off"),
    ] = None,
    url: Annotated[str | None, typer.Option(help="Environment URL")] = None,
) -> None:
    """Change settings on an existing profile."""
    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    changes = {k: v for k, v in {"allow_writes": allow_writes, "url": url}.items() if v is not None}
    if not changes:
        raise fail("Nothing to change; pass --allow-writes, --read-only or --url.")
    try:
        profiles[name] = Profile.model_validate(profiles[name].model_dump() | changes)
    except ValueError as e:
        raise fail(str(e)) from e
    save_profiles(profiles)
    writes = "on" if profiles[name].allow_writes else "off"
    console.print(f"Updated profile [bold]{name}[/bold] (writes {writes}).")


@app.command("remove")
def remove(name: str) -> None:
    """Remove a profile (the keyring secret, if any, is left alone)."""
    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    del profiles[name]
    save_profiles(profiles)
    console.print(f"Removed profile {name}.")
