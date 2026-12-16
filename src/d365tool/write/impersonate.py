"""Write as another user (impersonation).

https://learn.microsoft.com/power-apps/developer/data-platform/impersonate-another-user:
the `CallerObjectId` header (preferred) takes the user's Microsoft Entra object id
(`systemuser.azureactivedirectoryobjectid`); the legacy `MSCRMCallerID` header takes the
`systemuserid`. The signed-in user needs the prvActOnBehalfOfAnotherUser privilege
(Delegate role); what is written is limited to what both users may do.

`options.impersonate` is a systemuserid, or `domainname:`, `email:` or `fullname:` followed by
the value; it is resolved once per plan.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel

PRIVILEGE = "prvActOnBehalfOfAnotherUser"
_BY = {
    "id": "systemuserid",
    "systemuserid": "systemuserid",
    "domainname": "domainname",
    "email": "internalemailaddress",
    "internalemailaddress": "internalemailaddress",
    "fullname": "fullname",
}
_SELECT = (
    "systemuserid,fullname,domainname,internalemailaddress,azureactivedirectoryobjectid,isdisabled"
)


class ImpersonationError(ValueError):
    pass


class Caller(BaseModel):
    """The resolved user writes are sent on behalf of."""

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


def parse_caller(text: str) -> tuple[str, str]:
    """(systemuser attribute, value) for an `impersonate` setting."""
    s = text.strip()
    try:
        return "systemuserid", str(uuid.UUID(s.strip("{}")))
    except ValueError:
        pass
    kind, sep, value = s.partition(":")
    attr = _BY.get(kind.strip().lower()) if sep else None
    if attr is None or not value.strip():
        raise ImpersonationError(
            f"impersonate: {text!r} is not a systemuser id or domainname:, email: or fullname: "
            "followed by a value"
        )
    if attr == "systemuserid":
        try:
            return attr, str(uuid.UUID(value.strip().strip("{}")))
        except ValueError:
            raise ImpersonationError(f"impersonate: {value!r} is not a GUID") from None
    return attr, value.strip()


QueryFn = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]
GetFn = Callable[[str], Awaitable[dict[str, Any]]]


async def resolve_caller(text: str, query: QueryFn) -> Caller:
    attr, value = parse_caller(text)
    lit = value if attr == "systemuserid" else "'" + value.replace("'", "''") + "'"
    rows = await query("systemusers", {"$select": _SELECT, "$filter": f"{attr} eq {lit}"})
    if not rows:
        raise ImpersonationError(f"impersonate: no user with {attr} = {value}")
    if len(rows) > 1:
        raise ImpersonationError(
            f"impersonate: {len(rows)} users have {attr} = {value}; use the systemuser id"
        )
    u = rows[0]
    if u.get("isdisabled"):
        raise ImpersonationError(f"impersonate: user {u.get('fullname') or value} is disabled")
    oid = u.get("azureactivedirectoryobjectid")
    return Caller(
        systemuserid=str(u["systemuserid"]).lower(),
        fullname=u.get("fullname"),
        domainname=u.get("domainname"),
        object_id=str(oid).lower() if oid else None,
    )


async def has_privilege(get: GetFn, user_id: str) -> bool:
    """Whether `user_id` holds prvActOnBehalfOfAnotherUser (through roles or teams)."""
    # https://learn.microsoft.com/power-apps/developer/data-platform/webapi/reference/retrieveuserprivilegebyprivilegename
    data = await get(
        f"systemusers({user_id})/Microsoft.Dynamics.CRM.RetrieveUserPrivilegeByPrivilegeName"
        f"(PrivilegeName='{PRIVILEGE}')"
    )
    return bool(data.get("RolePrivileges"))


def explain_403(message: str, caller: Caller | None) -> str:
    """A clearer message for an access error while impersonating."""
    if caller is None:
        return message
    if PRIVILEGE.lower() in message.lower():
        return (
            f"the signed-in user lacks {PRIVILEGE} (the Delegate role) needed to write as "
            f"{caller.label}: {message}"
        )
    return f"while writing as {caller.label}: {message}"
