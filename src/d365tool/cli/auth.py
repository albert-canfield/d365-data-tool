"""`d365 auth` commands."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from d365tool import auth
from d365tool.cli._common import ProfileOpt, console, fail, load_profile, make_client, run
from d365tool.client import DataverseError

app = typer.Typer(no_args_is_help=True)


async def _test(profile: Any) -> dict[str, str | None]:
    async with make_client(profile) as client:
        who = await client.whoami(act_as=False)
        uid = who["UserId"]
        info: dict[str, str | None] = {
            "user_id": uid,
            "business_unit_id": who.get("BusinessUnitId"),
            "organization_id": who.get("OrganizationId"),
            "fullname": None,
            "business_unit": None,
            "organization": None,
        }
        try:
            u = await client.get(
                f"systemusers({uid})", {"$select": "fullname,internalemailaddress"}
            )
            info["fullname"] = u.get("fullname")
            bu = await client.get(f"businessunits({info['business_unit_id']})", {"$select": "name"})
            info["business_unit"] = bu.get("name")
            org = await client.get(f"organizations({info['organization_id']})", {"$select": "name"})
            info["organization"] = org.get("name")
        except DataverseError:
            pass  # lookups are cosmetic; WhoAmI already proved the connection
        if profile.impersonate is not None:
            # WhoAmI always answers for the signed-in user, so probe with a read that
            # Dataverse refuses when the caller can't act for the Run as user.
            ra = profile.impersonate
            await client.get(f"systemusers({ra.id})", {"$select": "systemuserid"})
            info["acting_as"] = f"{ra.label} ({ra.id})"
        return info


@app.command("test")
def test(profile: ProfileOpt = None) -> None:
    """Call WhoAmI and print the user, business unit and organisation."""
    name, prof = load_profile(profile)
    info = run(_test(prof))
    table = Table("Field", "Value", show_header=False)
    table.add_row("Profile", name)
    table.add_row("URL", prof.url)
    table.add_row("User", f"{info['fullname'] or '?'} ({info['user_id']})")
    if info.get("acting_as"):
        table.add_row("Acting as", info["acting_as"] or "")
    table.add_row("Business unit", f"{info['business_unit'] or '?'} ({info['business_unit_id']})")
    table.add_row("Organisation", f"{info['organization'] or '?'} ({info['organization_id']})")
    console.print(table)


@app.command("login")
def login(
    profile: ProfileOpt = None,
    code: Annotated[
        bool, typer.Option("--code", help="Sign in with a code instead of opening a browser.")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Sign in even if the saved sign-in still works.")
    ] = False,
) -> None:
    """Sign in again with the profile's own settings (its account, tenant and cloud)."""
    from d365tool.ui.onboarding import describe_auth_error

    name, prof = load_profile(profile)
    if prof.auth not in auth.INTERACTIVE_MODES:
        raise fail(auth.no_sign_in_reason(prof))
    if not force:
        state = auth.signin_state(prof)
        if state.state == "ok":
            console.print(f"{escape(name)}: {escape(state.message)} Nothing to do.")
            return
    who = f" as {prof.account}" if prof.account else ""
    console.print(f"Signing in to {escape(name)}{escape(who)}…")

    def prompt(uri: str, user_code: str, expires_on: Any) -> None:
        console.print(f"Open {escape(uri)} and enter the code [bold]{escape(user_code)}[/bold]")

    try:
        record = auth.sign_in_profile(
            prof, mode="device-code" if code else None, prompt_callback=prompt
        )
    except Exception as e:  # noqa: BLE001 - shown as a clean error
        raise fail(describe_auth_error(e, prof.account)) from None
    acts = f"; requests act as {prof.impersonate.label} (Run as)" if prof.impersonate else ""
    console.print(f"[green]Signed in as {escape(record.username)}{escape(acts)}.[/green]")
