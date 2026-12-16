"""`d365 auth` commands."""

from __future__ import annotations

from typing import Any

import typer
from rich.table import Table

from d365tool.cli._common import ProfileOpt, console, load_profile, make_client, run
from d365tool.client import DataverseError

app = typer.Typer(no_args_is_help=True)


async def _test(profile: Any) -> dict[str, str | None]:
    async with make_client(profile) as client:
        who = await client.whoami()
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
    table.add_row("Business unit", f"{info['business_unit'] or '?'} ({info['business_unit_id']})")
    table.add_row("Organisation", f"{info['organization'] or '?'} ({info['organization_id']})")
    console.print(table)
