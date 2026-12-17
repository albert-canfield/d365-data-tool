"""Run as another user: a Dataverse connection whose requests act on behalf of another
system user (often an application user), set per profile by a System Administrator.

https://learn.microsoft.com/power-apps/developer/data-platform/impersonate-another-user:
`CallerObjectId` takes the user's Microsoft Entra object id, the legacy `MSCRMCallerID` the
systemuserid. The signed-in user needs prvActOnBehalfOfAnotherUser (System Administrator
or Delegate role); what a request may do is limited to what both users may do.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from d365tool.config import AuthMode, Profile, RunAs

if TYPE_CHECKING:
    from d365tool.client import DataverseClient

PRIVILEGE = "prvActOnBehalfOfAnotherUser"
SYSADMIN_TEMPLATE_ID = "627090ff-40a3-4053-8790-584edc5be201"
SYSADMIN_NAME = "System Administrator"
SEARCH_TOP = 50
CALLER_HEADERS = ("callerobjectid", "mscrmcallerid")
NOT_ALLOWED = (
    "your user can't act on behalf of others: needs the System Administrator or Delegate role"
)
USER_SELECT = (
    "systemuserid,fullname,domainname,internalemailaddress,azureactivedirectoryobjectid,"
    "isdisabled,applicationid,accessmode"
)
# accessmode: 3 support user, 5 delegated admin (Microsoft staff); never offered.
_HIDDEN_ACCESS = (3, 5)
_ROLE_SELECT = "name,_roletemplateid_value"
CHANGE_LOG_KEY = "runas.log"
CHANGE_LOG_KEEP = 50


class RunAsError(ValueError):
    pass


class Caller(BaseModel):
    """The resolved user requests are sent on behalf of."""

    systemuserid: str
    fullname: str | None = None
    domainname: str | None = None
    object_id: str | None = None

    def headers(self) -> dict[str, str]:
        if self.object_id:
            return {"CallerObjectId": self.object_id}
        return {"MSCRMCallerID": self.systemuserid}

    @property
    def label(self) -> str:
        who = self.fullname or self.domainname or self.systemuserid
        via = "CallerObjectId" if self.object_id else "MSCRMCallerID"
        return f"{who} ({self.systemuserid}, {via})"


class SignedIn(BaseModel):
    """The signed-in user (never the one acted as) and whether they may set Run as."""

    user_id: str
    fullname: str | None = None
    admin: bool = False
    # How the role is held: "role" or "team <name>".
    via: str | None = None

    @property
    def lock_reason(self) -> str:
        who = self.fullname or self.user_id
        return (
            f"Only a System Administrator on this environment can change Run as. You're "
            f"signed in as {who}, who has no System Administrator role (directly or through "
            "a team)."
        )


def has_caller_header(headers: dict[str, str] | None) -> bool:
    return any(k.lower() in CALLER_HEADERS for k in headers or {})


def caller_of(run_as: RunAs, object_id: str | None) -> Caller:
    return Caller(systemuserid=run_as.id, fullname=run_as.name, object_id=object_id)


def plain_profile(profile: Profile) -> Profile:
    """The profile without Run as: requests as the signed-in user."""
    return profile.model_copy(update={"impersonate": None})


def signed_in_label(profile: Profile) -> str:
    """Who signs in for `profile`, from its settings (no request)."""
    if profile.account:
        return profile.account
    if profile.auth in (
        AuthMode.SERVICE_PRINCIPAL,
        AuthMode.CERTIFICATE,
        AuthMode.WORKLOAD_IDENTITY,
    ):
        return f"app {profile.client_id}"
    if profile.auth == AuthMode.AZCLI:
        return "the Azure CLI account"
    if profile.auth == AuthMode.MANAGED_IDENTITY:
        return "the managed identity" + (f" {profile.client_id}" if profile.client_id else "")
    return "the most recent Microsoft sign-in"


def acting_as(profile: Profile) -> dict[str, str] | None:
    """`{"id", "name"}` of the user a profile acts as, for run reports and history."""
    ra = profile.impersonate
    if ra is None:
        return None
    return {"id": ra.id, "name": ra.label}


def identity_line(profile: Profile) -> str | None:
    """`signed in as X; acting as Y (id)` for a run log, or None without Run as."""
    ra = profile.impersonate
    if ra is None:
        return None
    return f"signed in as {signed_in_label(profile)}; acting as {ra.label} ({ra.id})"


def explain(status: int, code: str | None, message: str, caller: Caller) -> str | None:
    """A clearer message for an error from a request sent on behalf of `caller`."""
    low = message.lower()
    who = caller.fullname or caller.systemuserid
    if PRIVILEGE.lower() in low:
        return f"{NOT_ALLOWED} (it lacks {PRIVILEGE}); acting as {caller.label}: {message}"
    # Only a message about the Run as user itself (by id), not e.g. a disabled record owner.
    about = any(x and x.lower() in low for x in (caller.systemuserid, caller.object_id))
    if about and "disabled" in low:
        return (
            f"the user this connection acts as ({who}) is disabled; enable it or change "
            f"Run as on the Environments page: {message}"
        )
    if about and ("does not exist" in low or "could not find" in low or "not found" in low):
        return (
            f"the user this connection acts as ({who}) no longer exists; change or clear "
            f"Run as on the Environments page: {message}"
        )
    if status in (401, 403) or code == "0x80040220":
        return f"while acting as {caller.label}: {message}"
    return None


def _is_admin_role(r: dict[str, Any]) -> bool:
    tid = str(r.get("_roletemplateid_value") or "").lower()
    return tid == SYSADMIN_TEMPLATE_ID or r.get("name") == SYSADMIN_NAME


async def _values(client: DataverseClient, path: str, params: dict[str, Any]) -> list[dict]:
    out: list[dict[str, Any]] = []
    async for page in client.iter_pages(path, params):
        out.extend(page)
    return out


async def signed_in(client: DataverseClient) -> SignedIn:
    """The signed-in user and whether they hold System Administrator on the environment,
    directly or through a team. `client` must not act as anyone (see `plain_profile`)."""
    me = await client.whoami()
    uid = str(me.get("UserId") or "").lower()
    if not uid:
        raise RunAsError("WhoAmI returned no user id")
    user = await client.get(f"systemusers({uid})", {"$select": "fullname"})
    out = SignedIn(user_id=uid, fullname=user.get("fullname"))
    roles = await _values(
        client, f"systemusers({uid})/systemuserroles_association", {"$select": _ROLE_SELECT}
    )
    if any(_is_admin_role(r) for r in roles):
        return out.model_copy(update={"admin": True, "via": "role"})
    teams = await _values(
        client, f"systemusers({uid})/teammembership_association", {"$select": "teamid,name"}
    )
    for t in teams:
        troles = await _values(
            client, f"teams({t['teamid']})/teamroles_association", {"$select": _ROLE_SELECT}
        )
        if any(_is_admin_role(r) for r in troles):
            return out.model_copy(update={"admin": True, "via": f"team {t.get('name') or ''}"})
    return out


async def require_admin(client: DataverseClient) -> SignedIn:
    me = await signed_in(client)
    if not me.admin:
        raise RunAsError(me.lock_reason)
    return me


def user_row(u: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(u.get("systemuserid") or "").lower(),
        "name": u.get("fullname") or "",
        "login": u.get("domainname") or u.get("internalemailaddress") or "",
        "email": u.get("internalemailaddress") or "",
        "object_id": str(u.get("azureactivedirectoryobjectid") or "").lower() or None,
        "app": bool(u.get("applicationid")) or u.get("accessmode") == 4,
        "disabled": bool(u.get("isdisabled")),
    }


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


async def search_users(
    client: DataverseClient, text: str = "", top: int = SEARCH_TOP
) -> list[dict[str, Any]]:
    """Enabled system users whose name, domain name or email contains `text` (at most
    `top`, by name)."""
    filt = "isdisabled eq false" + "".join(f" and accessmode ne {m}" for m in _HIDDEN_ACCESS)
    text = text.strip()
    if text:
        q = _lit(text)
        filt += (
            f" and (contains(fullname,{q}) or contains(domainname,{q})"
            f" or contains(internalemailaddress,{q}))"
        )
    data = await client.get(
        "systemusers",
        {"$select": USER_SELECT, "$filter": filt, "$orderby": "fullname", "$top": str(top)},
    )
    return [user_row(u) for u in data.get("value", [])[:top]]


async def find_user(client: DataverseClient, text: str) -> RunAs:
    """The enabled system user `text` names (a systemuserid, or `domainname:`, `email:` or
    `fullname:` and a value)."""
    from d365tool.write.impersonate import ImpersonationError, parse_caller

    try:
        attr, value = parse_caller(text)
    except ImpersonationError as e:
        raise RunAsError(str(e)) from None
    lit = value if attr == "systemuserid" else _lit(value)
    data = await client.get("systemusers", {"$select": USER_SELECT, "$filter": f"{attr} eq {lit}"})
    rows = data.get("value", [])
    if not rows:
        raise RunAsError(f"no user with {attr} = {value} in this environment")
    if len(rows) > 1:
        raise RunAsError(f"{len(rows)} users have {attr} = {value}; use the systemuser id")
    u = user_row(rows[0])
    if u["disabled"]:
        raise RunAsError(f"user {u['name'] or value} is disabled; pick an enabled user")
    return RunAs(
        id=u["id"],
        name=u["name"] or None,
        object_id=u["object_id"],
        application_user=True if u["app"] else None,
    )


def record_change(profile_name: str, run_as: RunAs | None, me: SignedIn) -> None:
    """Who set or cleared Run as on a profile, and when (kept in the profile's store)."""
    from d365tool.store import open_store

    entry = {
        "at": time.time(),
        "by": me.fullname or me.user_id,
        "by_id": me.user_id,
        "to": run_as.label if run_as else None,
        "to_id": run_as.id if run_as else None,
    }
    with open_store(profile_name) as store:
        raw = store.kv_get(CHANGE_LOG_KEY)
        log = json.loads(raw) if raw else []
        log.append(entry)
        store.kv_set(CHANGE_LOG_KEY, json.dumps(log[-CHANGE_LOG_KEEP:]))


def change_log(profile_name: str) -> list[dict[str, Any]]:
    from d365tool.store import open_store

    try:
        with open_store(profile_name) as store:
            raw = store.kv_get(CHANGE_LOG_KEY)
        return list(json.loads(raw)) if raw else []
    except Exception:
        return []
