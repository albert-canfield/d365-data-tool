"""Checks for a Business Central profile: sign-in, environment, company, API routes and web
services, each with the fix when it fails (`d365 bc doctor`)."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from d365tool.config import AuthMode, ConfigError, Profile
from d365tool.connectors.bc.client import DEFAULT_API, BCClient, environment_root
from d365tool.connectors.bc.errors import ENVIRONMENT_FIX, NOT_FOUND_FIX, S2S_DOC, SIGN_IN_FIX
from d365tool.connectors.odata import ODataError

BC_RESOURCE = "https://api.businesscentral.dynamics.com"
# Admin center API; the latest version when this was written.
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/administration-center-api_environments
ADMIN_API_VERSION = "v2.29"
# Application permissions for APIs and web services (S2S); delegated sign-ins carry scopes.
# https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/administration/automation-apis-using-s2s-authentication
APP_ROLES = ("API.ReadWrite.All",)


@dataclass
class Check:
    status: str  # ok, warn, fail, skip
    title: str
    detail: str = ""
    fix: str = ""


def jwt_claims(token: str) -> dict[str, Any]:
    """The claims of an access token (not verified; for diagnosis only)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except (IndexError, ValueError):
        return {}


def _msg(e: ODataError, n: int = 300) -> str:
    return f"HTTP {e.status}: {e.message.split(' Fix: ')[0][:n]}"


def admin_environment_url(profile: Profile) -> str:
    env = quote(profile.environment or "", safe="")
    return (
        f"{profile.url.rstrip('/')}/admin/{ADMIN_API_VERSION}/applications/BusinessCentral/"
        f"environments/{env}"
    )


async def run_checks(
    profile: Profile, client: BCClient | None = None, *, service: str | None = None
) -> list[Check]:
    """Run every check in order; later checks are skipped when an earlier one makes them
    pointless."""
    out: list[Check] = []
    own = client is None
    client = client or BCClient(profile)
    try:
        await _run(profile, client, out, service)
    finally:
        if own:
            await client.aclose()
    return out


async def _run(profile: Profile, client: BCClient, out: list[Check], service: str | None) -> None:
    sp = profile.auth in (AuthMode.SERVICE_PRINCIPAL, AuthMode.CERTIFICATE)
    out.append(
        Check(
            "ok",
            "profile",
            f"tenant {profile.tenant}, environment {profile.environment}, company "
            f"{profile.company or '(not set)'}, api {profile.api or DEFAULT_API}, "
            f"auth {profile.auth.value}",
        )
    )

    # 1. Token
    try:
        token = await client._tokens.get_token()
    except Exception as e:  # sign-in errors come from several libraries
        out.append(
            Check(
                "fail",
                "sign-in",
                str(e)[:300],
                "Check the profile's auth settings (`d365 auth login`); for a service "
                f"principal: tenant, client_id and the secret / certificate. See {S2S_DOC}",
            )
        )
        return
    claims = jwt_claims(token)
    aud = str(claims.get("aud", ""))
    if claims and aud.rstrip("/") != BC_RESOURCE:
        out.append(
            Check(
                "fail",
                "token audience",
                f"the token is for {aud or 'an unknown audience'}",
                f"Request tokens with the scope {BC_RESOURCE}/.default.",
            )
        )
    elif claims:
        roles = claims.get("roles") or []
        scp = str(claims.get("scp") or "")
        if roles or (sp and not scp):
            missing = [r for r in APP_ROLES if r not in roles]
            out.append(
                Check(
                    "warn" if missing else "ok",
                    "token permissions",
                    f"application roles: {', '.join(roles) or 'none'}",
                    "Add the application permission API.ReadWrite.All (Dynamics 365 Business "
                    f"Central) to the app registration and grant admin consent. See {S2S_DOC}"
                    if missing
                    else "",
                )
            )
        else:
            out.append(Check("ok", "token permissions", f"delegated scopes: {scp or 'none'}"))
    else:
        out.append(Check("ok", "sign-in", "token acquired"))

    # 2. Environment (admin center API; optional: needs admin rights)
    try:
        env = await client.get(admin_environment_url(profile))
        row = env["value"][0] if isinstance(env.get("value"), list) and env["value"] else env
        status = str(row.get("status", ""))
        version = (row.get("versionDetails") or {}).get("version") or row.get(
            "applicationVersion", ""
        )
        good = status.lower() in ("", "active")
        out.append(
            Check(
                "ok" if good else "fail",
                "environment",
                f"{row.get('name', profile.environment)}: {row.get('type', '')} {status} "
                f"{version}".strip(),
                "" if good else ENVIRONMENT_FIX,
            )
        )
    except ODataError as e:
        if e.status == 404:
            out.append(Check("fail", "environment", _msg(e), ENVIRONMENT_FIX))
        else:
            out.append(
                Check(
                    "warn",
                    "environment (admin center API)",
                    f"HTTP {e.status}: not readable with this identity (needs admin rights); "
                    "continuing with the data API",
                )
            )

    # 3. Companies through the base URL
    try:
        companies = await client.companies()
    except ODataError as e:
        fix = SIGN_IN_FIX if e.status in (401, 403) else ENVIRONMENT_FIX
        out.append(Check("fail", "companies", _msg(e), fix))
        return
    names = ", ".join(str(c.get("name")) for c in companies) or "none"
    out.append(Check("ok", "companies", f"{len(companies)}: {names}"))
    try:
        comp = await client.company()
    except ConfigError as e:
        out.append(
            Check("fail", "company", str(e), "Set `company` on the profile to one of these.")
        )
        return
    out.append(Check("ok", "company", f"{comp.get('name')} ({comp.get('id')})"))

    # 4. A read
    if profile.api:
        out.append(Check("skip", "read customers", "custom API route; see the next check"))
    else:
        try:
            data = await client.get(await client.entity_path("customers"), {"$top": "1"})
            out.append(Check("ok", "read customers", f"{len(data.get('value', []))} row(s)"))
        except ODataError as e:
            out.append(Check("fail", "read customers", _msg(e)))

    # 5. API route(s)
    root = environment_root(profile)
    routes = [f"api/{DEFAULT_API}/"]
    if profile.api:
        routes.append(f"api/{profile.api.strip('/')}/")
    for r in routes:
        try:
            doc = await client.get(root + r + f"companies({await client.company_id()})")
            out.append(Check("ok", f"route {r}", "available" if doc is not None else ""))
        except ODataError as e:
            out.append(
                Check(
                    "fail" if r != routes[0] or not profile.api else "warn",
                    f"route {r}",
                    _msg(e, 200),
                    NOT_FOUND_FIX,
                )
            )

    # 6. Web services
    ws = client.web_services()
    try:
        names_ws = await ws.services()
        out.append(Check("ok", "web services (ODataV4)", f"{len(names_ws)} published service(s)"))
    except ODataError as e:
        out.append(Check("warn", "web services (ODataV4)", _msg(e, 200)))
        return
    if service:
        try:
            data = await ws.get(await ws.entity_path(service), {"$top": "1"})
            got = len(data.get("value", []))
            out.append(Check("ok", f"web service {service}", f"{got} row(s)"))
        except ODataError as e:
            out.append(
                Check(
                    "fail",
                    f"web service {service}",
                    _msg(e, 200),
                    "Publish it on the Web Services page (service name is case-sensitive).",
                )
            )
