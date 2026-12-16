"""Business Central error answers turned into actionable messages.

Error body: `{"error": {"code": "...", "message": "..."}}`; code families BadRequest_*,
Authentication_*, Authorization_*, Internal_*, Application_*.
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/dynamics-error-codes
HTTP status codes and what to do about them:
https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/webservices/web-service-troubleshooting
"""

from __future__ import annotations

S2S_DOC = (
    "https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/"
    "administration/automation-apis-using-s2s-authentication"
)
LIMITS_DOC = (
    "https://learn.microsoft.com/en-us/dynamics365/business-central/dev-itpro/"
    "administration/operational-limits-online"
)

SIGN_IN_FIX = (
    "Business Central refused the token. For a service principal: give the app registration "
    "the 'Dynamics 365 Business Central' application permission API.ReadWrite.All with admin "
    "consent, then in Business Central open 'Microsoft Entra Applications', add a card with "
    "the app's Client ID, set State to Enabled and assign permission sets (SUPER can't be "
    "assigned to apps). For a user: the user must exist in this environment with a license. "
    "The token scope must be https://api.businesscentral.dynamics.com/.default. "
    f"See {S2S_DOC}"
)
PERMISSION_FIX = (
    "The identity signed in but lacks permission for this object. Assign the needed "
    "permission sets to the user, or on the 'Microsoft Entra application' card for a service "
    "principal."
)
ETAG_FIX = (
    "The record changed since it was read (its ETag no longer matches). Read it again and "
    "retry with the new @odata.etag, or set if_match: any to overwrite regardless."
)
NOT_FOUND_FIX = (
    "Check the entity set name (case-sensitive), the `api` route publisher/group/version "
    "(the extension providing a custom API must be installed), or that a web service is "
    "Published on the Web Services page."
)
ENVIRONMENT_FIX = (
    "Check the profile's tenant and environment name (run `d365 bc doctor`); the environment "
    "may also be suspended, being updated or deleted (see the admin center)."
)
COMPANY_FIX = "Check the profile's company (name or id); `d365 bc doctor` lists the companies."
THROTTLE_FIX = (
    "Business Central throttled the requests (per-user limits: 6,000 requests per 5 minutes, "
    "5 processed at a time, 100 connections). Lower the batch size or concurrency, or spread "
    f"the load over several identities (profile multiplex). See {LIMITS_DOC}"
)
TIMEOUT_FIX = (
    "The request ran longer than the service allows (8 minutes for OData requests, 10 at the "
    "gateway). Read in smaller pages (filter on lastModifiedDateTime, fewer $expand) or send "
    f"smaller batches. See {LIMITS_DOC}"
)
TOO_LARGE_FIX = (
    "The request or page is too large (at most 20,000 entities per page and 350 MB per body). "
    f"Lower the page size or batch size. See {LIMITS_DOC}"
)

_BY_CODE = {
    "Request_EntityChanged": ETAG_FIX,
    "BadRequest_InvalidToken": (
        "The If-Match header is missing or isn't the record's current @odata.etag."
    ),
    "BadRequest_ResourceNotFound": NOT_FOUND_FIX,
    "BadRequest_MethodNotImplemented": (
        "The entity doesn't support this bound action (see `d365 bc actions`), or $orderby "
        "doesn't match the default order of an API query."
    ),
    "BadRequest_MethodNotAllowed": "This entity set doesn't allow that operation.",
    "Internal_CompanyNotFound": COMPANY_FIX,
    "Internal_TenantUnavailable": ENVIRONMENT_FIX,
    "Internal_RecordNotFound": "The record doesn't exist (deleted, or the key is wrong).",
    "Internal_EntityWithSameKeyExists": "A record with the same key already exists.",
    "Authentication_InvalidCredentials": SIGN_IN_FIX,
}


def fix_for(status: int, code: str | None, message: str) -> str | None:
    """What to do about an error, or None when the message says it all."""
    code = code or ""
    if code in _BY_CODE:
        return _BY_CODE[code]
    low = message.lower()
    if "environment" in low and any(
        w in low for w in ("not found", "does not exist", "doesn't exist", "suspended")
    ):
        return ENVIRONMENT_FIX
    if "company" in low and ("not found" in low or "does not exist" in low):
        return COMPANY_FIX
    if code.startswith("Authorization_") or status == 403:
        return PERMISSION_FIX
    if code.startswith("Authentication_") or status == 401:
        return SIGN_IN_FIX
    if status in (409, 412):
        return ETAG_FIX
    if status == 404:
        return NOT_FOUND_FIX
    if status == 429:
        return THROTTLE_FIX
    if status in (408, 504):
        return TIMEOUT_FIX
    if status == 413:
        return TOO_LARGE_FIX
    return None


def with_fix(status: int, code: str | None, message: str) -> str:
    fix = fix_for(status, code, message)
    return f"{message} Fix: {fix}" if fix and fix not in message else message
