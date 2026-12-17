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
    RunAs,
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
    run_as = any(p.impersonate for p in profiles.values())
    table = Table("Name", "Kind", "URL", "Auth", "Writes", *(["Runs as"] if run_as else []))
    for n, p in profiles.items():
        url = p.url
        if p.kind == ProfileKind.BC:
            url = f"{p.url} ({p.tenant}/{p.environment}{'/' + p.company if p.company else ''})"
        row = [n, p.kind.value, url, p.auth.value, "yes" if p.allow_writes else "no"]
        if run_as:
            row.append(p.impersonate.label if p.impersonate else "")
        table.add_row(*row)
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
    impersonate: Annotated[
        str | None,
        typer.Option(
            help="Run as: act on behalf of this system user (a systemuserid, or email:, "
            "domainname: or fullname: and a value). System Administrators only."
        ),
    ] = None,
    no_impersonate: Annotated[
        bool, typer.Option("--no-impersonate", help="Run as the signed-in user again")
    ] = False,
    max_parallel: Annotated[
        int | None,
        typer.Option(help="Pacing: most requests at once (ceiling of auto, or fixed with --fixed)"),
    ] = None,
    adaptive: Annotated[
        bool | None,
        typer.Option(
            "--adaptive/--fixed",
            help="Pacing: adapt parallelism to throttling, or always use --max-parallel",
        ),
    ] = None,
    batch_size: Annotated[
        int | None, typer.Option(help="Pacing: default rows per write batch (1-1000)")
    ] = None,
    requests_per_minute: Annotated[
        int | None, typer.Option(help="Pacing: send at most this many requests a minute")
    ] = None,
    max_retries: Annotated[
        int | None, typer.Option(help="Pacing: retries after a 5xx, timeout or lost connection")
    ] = None,
    max_throttle_retries: Annotated[
        int | None, typer.Option(help="Pacing: retries after a 429 (throttled)")
    ] = None,
    max_backoff: Annotated[
        float | None, typer.Option(help="Pacing: longest wait between two retries (seconds)")
    ] = None,
    outage_wait: Annotated[
        float | None,
        typer.Option(help="Pacing: seconds to wait out an outage before stopping (0: fail fast)"),
    ] = None,
    clear_pacing: Annotated[
        bool, typer.Option("--clear-pacing", help="Back to the default throttling and retries")
    ] = False,
) -> None:
    """Change settings on an existing profile."""
    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    if impersonate and no_impersonate:
        raise fail("Pass --impersonate or --no-impersonate, not both.")
    changes = {k: v for k, v in {"allow_writes": allow_writes, "url": url}.items() if v is not None}
    if url is not None and url.rstrip("/").lower() != profiles[name].url.lower():
        changes["impersonate"] = None
    pacing = {
        k: v
        for k, v in {
            "max_parallel": max_parallel,
            "adaptive": adaptive,
            "batch_size": batch_size,
            "requests_per_minute": requests_per_minute,
            "max_retries": max_retries,
            "max_throttle_retries": max_throttle_retries,
            "max_backoff": max_backoff,
            "outage_wait": outage_wait,
        }.items()
        if v is not None
    }
    if clear_pacing or pacing:
        old = profiles[name].pacing
        base = {} if clear_pacing or old is None else old.model_dump(exclude_none=True)
        changes["pacing"] = {**base, **pacing} or None
    run_as_change = impersonate is not None or no_impersonate
    if not changes and not run_as_change:
        raise fail(
            "Nothing to change; pass --allow-writes, --read-only, --url, --impersonate, "
            "--no-impersonate or a pacing option (see --help)."
        )
    try:
        new = Profile.model_validate(profiles[name].model_dump() | changes)
    except ValueError as e:
        raise fail(str(e)) from e
    if run_as_change:
        new = new.model_copy(update={"impersonate": _run_as_change(name, new, impersonate)})
    profiles[name] = new
    save_profiles(profiles)
    writes = "on" if new.allow_writes else "off"
    runs_as = f", runs as {new.impersonate.label}" if new.impersonate else ""
    console.print(f"Updated profile [bold]{name}[/bold] (writes {writes}{runs_as}).")
    if "pacing" in changes:
        paced = new.pacing.model_dump(exclude_none=True) if new.pacing else {}
        shown = ", ".join(f"{k}={v}" for k, v in paced.items()) or "defaults"
        console.print(f"Pacing: {shown}")


def _run_as_change(name: str, prof: Profile, text: str | None) -> RunAs | None:
    """Check the signed-in user is a System Administrator, then find the user (None to
    clear)."""
    from d365tool import runas
    from d365tool.cli._common import make_client, run

    if prof.kind != ProfileKind.DATAVERSE:
        raise fail("Run as (--impersonate) applies to Dataverse profiles only.")
    if prof.from_env:
        raise fail("This profile comes from environment variables; set it there.")

    async def go() -> tuple[runas.SignedIn, RunAs | None]:
        async with make_client(runas.plain_profile(prof)) as client:
            me = await runas.require_admin(client)
            return me, (await runas.find_user(client, text) if text else None)

    try:
        me, user = run(go())
    except runas.RunAsError as e:
        raise fail(str(e)) from None
    runas.record_change(name, user, me)
    return user


@app.command("users")
def users(
    name: Annotated[str, typer.Argument(help="Dataverse profile")],
    search: Annotated[
        str | None, typer.Option(help="Part of the name, domain name or email")
    ] = None,
    top: Annotated[int, typer.Option(help="At most this many users", min=1, max=500)] = 50,
) -> None:
    """List enabled system users (for --impersonate); application users are marked."""
    from d365tool import runas
    from d365tool.cli._common import make_client, run

    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    prof = profiles[name]
    if prof.kind != ProfileKind.DATAVERSE:
        raise fail("Listing users applies to Dataverse profiles only.")

    async def go() -> list[dict]:
        async with make_client(runas.plain_profile(prof)) as client:
            return await runas.search_users(client, search or "", top)

    rows = run(go())
    if not rows:
        console.print("No enabled users match.")
        return
    table = Table("Name", "Sign-in name", "Type", "systemuserid")
    current = prof.impersonate.id if prof.impersonate else None
    for u in rows:
        kind = "application user" if u["app"] else "user"
        mark = " (runs as)" if u["id"] == current else ""
        table.add_row(u["name"] + mark, u["login"], kind, u["id"])
    console.print(table)
    if len(rows) >= top:
        console.print(f"The first {top} by name; narrow it with --search.")


@app.command("remove")
def remove(name: str) -> None:
    """Remove a profile (the keyring secret, if any, is left alone)."""
    profiles = _load()
    if name not in profiles:
        raise fail(f"No profile named '{name}'.")
    del profiles[name]
    save_profiles(profiles)
    console.print(f"Removed profile {name}.")
