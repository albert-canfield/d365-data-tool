"""Credentials per auth mode, exposed as an async token provider."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from d365tool.config import (
    BC_API_HOST,
    AuthMode,
    ConfigError,
    Profile,
    ProfileKind,
    home_dir,
    resolve_secret,
)

CACHE_NAME = "d365tool"
# Public (well-known, non-secret) client id of the Azure CLI first-party app, used when
# the profile has no client_id for interactive modes.
DEFAULT_PUBLIC_CLIENT_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"

# Dataverse Global Discovery Service per cloud, see
# https://learn.microsoft.com/power-apps/developer/data-platform/discovery-service
CLOUDS: dict[str, dict[str, str]] = {
    "public": {
        "label": "Commercial",
        "discovery": "https://globaldisco.crm.dynamics.com",
        "authority": "login.microsoftonline.com",
    },
    "gcc": {
        "label": "US Government (GCC)",
        "discovery": "https://globaldisco.crm9.dynamics.com",
        "authority": "login.microsoftonline.com",
    },
    "usgov": {
        "label": "US Government (GCC High)",
        "discovery": "https://globaldisco.crm.microsoftdynamics.us",
        "authority": "login.microsoftonline.us",
    },
    "dod": {
        "label": "US Government (DoD)",
        "discovery": "https://globaldisco.crm.appsplatform.us",
        "authority": "login.microsoftonline.us",
    },
    "china": {
        "label": "China (21Vianet)",
        "discovery": "https://globaldisco.crm.dynamics.cn",
        "authority": "login.chinacloudapi.cn",
    },
}


def cloud_for_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith(".appsplatform.us"):
        return "dod"
    if host.endswith(".us"):
        return "usgov"
    if host.endswith(".cn"):
        return "china"
    if ".crm9." in f".{host}":
        return "gcc"
    return "public"


def discovery_scope(cloud: str) -> str:
    return f"{CLOUDS[cloud]['discovery']}/.default"


def accounts_dir() -> Path:
    return home_dir() / "accounts"


def _record_file(client_id: str, username: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._@-]", "_", f"{client_id}__{username}".lower())
    return accounts_dir() / f"{safe}.json"


def save_auth_record(record: Any) -> Path:
    """Remember who signed in (no tokens: those live in the encrypted token cache), so the
    CLI, the UI and scheduled runs reuse the sign-in silently."""
    path = _record_file(record.client_id, record.username)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.serialize(), encoding="utf-8")
    return path


def _read_record(path: Path) -> Any | None:
    from azure.identity import AuthenticationRecord

    try:
        return AuthenticationRecord.deserialize(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_auth_record(client_id: str, username: str | None = None) -> Any | None:
    """The saved sign-in for this app id (and user, when given; else the most recent one)."""
    if username:
        path = _record_file(client_id, username)
        return _read_record(path) if path.is_file() else None
    d = accounts_dir()
    if not d.is_dir():
        return None
    files = sorted(
        (f for f in d.glob("*.json") if f.name.lower().startswith(client_id.lower() + "__")),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    return next((r for r in map(_read_record, files) if r is not None), None)


def list_accounts() -> list[dict[str, str]]:
    d = accounts_dir()
    out: list[dict[str, str]] = []
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append(
            {
                "username": str(data.get("username", "")),
                "client_id": str(data.get("clientId", "")),
                "tenant_id": str(data.get("tenantId", "")),
                "authority": str(data.get("authority", "")),
            }
        )
    return out


def forget_account(client_id: str, username: str) -> None:
    _record_file(client_id, username).unlink(missing_ok=True)


PromptCallback = Callable[[str, str, Any], None]


def interactive_credential(
    mode: AuthMode | str,
    *,
    client_id: str | None = None,
    tenant: str | None = None,
    authority: str | None = None,
    record: Any | None = None,
    prompt_callback: PromptCallback | None = None,
    silent_only: bool = False,
    login_hint: str | None = None,
) -> Any:
    """A browser or device-code credential on the shared persistent token cache.

    `silent_only` never opens a browser or asks for a code: it raises when the cached
    sign-in can't be used (for web requests and scheduled runs).
    """
    from azure import identity

    kwargs: dict[str, Any] = {"client_id": client_id or DEFAULT_PUBLIC_CLIENT_ID}
    if tenant:
        kwargs["tenant_id"] = tenant
    if authority and authority != CLOUDS["public"]["authority"]:
        kwargs["authority"] = authority
    if record is not None:
        kwargs["authentication_record"] = record
    if silent_only:
        kwargs["disable_automatic_authentication"] = True
    kwargs.update(_cache_options())
    if AuthMode(mode) == AuthMode.DEVICE_CODE:
        if prompt_callback is not None:
            kwargs["prompt_callback"] = prompt_callback
        return identity.DeviceCodeCredential(**kwargs)
    # The browser offers this account instead of whichever one it remembers.
    if login_hint:
        kwargs["login_hint"] = login_hint
    return identity.InteractiveBrowserCredential(**kwargs)


def sign_in(
    mode: AuthMode | str,
    *,
    client_id: str | None = None,
    tenant: str | None = None,
    cloud: str = "public",
    scopes: list[str] | None = None,
    prompt_callback: PromptCallback | None = None,
) -> Any:
    """Run the interactive sign-in (blocks until the user finishes) and save the record."""
    cred = interactive_credential(
        mode,
        client_id=client_id,
        tenant=tenant,
        authority=CLOUDS[cloud]["authority"],
        prompt_callback=prompt_callback,
    )
    record = cred.authenticate(scopes=scopes or [discovery_scope(cloud)])
    save_auth_record(record)
    return record


def scope_for(profile: Profile) -> str:
    # Business Central has one resource for every tenant; Dataverse and F&O use the
    # environment URL.
    if profile.kind == ProfileKind.BC:
        return f"{BC_API_HOST}/.default"
    return f"{profile.url}/.default"


def _cache_options() -> dict[str, Any]:
    """Persistent token cache where the platform supports it (msal-extensions)."""
    try:
        from azure.identity import TokenCachePersistenceOptions

        return {
            "cache_persistence_options": TokenCachePersistenceOptions(
                name=CACHE_NAME, allow_unencrypted_storage=False
            )
        }
    except Exception:  # pragma: no cover - platform dependent
        return {}


def build_credential(profile: Profile) -> Any:
    """Build a sync azure-identity credential for the profile's auth mode."""
    from azure import identity

    tenant = profile.tenant
    match profile.auth:
        case AuthMode.AZCLI:
            kwargs: dict[str, Any] = {"tenant_id": tenant} if tenant else {}
            return identity.AzureCliCredential(**kwargs)
        case AuthMode.BROWSER | AuthMode.DEVICE_CODE:
            client_id = profile.client_id or DEFAULT_PUBLIC_CLIENT_ID
            return interactive_credential(
                profile.auth,
                client_id=client_id,
                tenant=tenant,
                authority=CLOUDS[cloud_for_url(profile.url)]["authority"],
                record=load_auth_record(client_id, profile.account),
                login_hint=profile.account,
            )
        case AuthMode.SERVICE_PRINCIPAL:
            if not (tenant and profile.client_id and (profile.secret_ref or profile.client_secret)):
                raise ConfigError("service-principal needs tenant, client_id and secret_ref")
            secret = (
                profile.client_secret.get_secret_value()
                if profile.client_secret
                else resolve_secret(profile.secret_ref or "")
            )
            return identity.ClientSecretCredential(
                tenant_id=tenant, client_id=profile.client_id, client_secret=secret
            )
        case AuthMode.CERTIFICATE:
            if not (tenant and profile.client_id and profile.cert_path):
                raise ConfigError("service-principal-cert needs tenant, client_id and cert_path")
            password = (
                resolve_secret(profile.cert_password_ref) if profile.cert_password_ref else None
            )
            return identity.CertificateCredential(
                tenant_id=tenant,
                client_id=profile.client_id,
                certificate_path=str(Path(profile.cert_path).expanduser()),
                password=password,
            )
        case AuthMode.WORKLOAD_IDENTITY:
            if not (tenant and profile.client_id):
                raise ConfigError("workload-identity needs tenant and client_id")
            if profile.federated_token_file or not profile.federated_token_env:
                # WorkloadIdentityCredential falls back to AZURE_FEDERATED_TOKEN_FILE.
                return identity.WorkloadIdentityCredential(
                    tenant_id=tenant,
                    client_id=profile.client_id,
                    **(
                        {"token_file_path": profile.federated_token_file}
                        if profile.federated_token_file
                        else {}
                    ),
                )
            env_name = profile.federated_token_env

            def assertion() -> str:
                token = os.environ.get(env_name, "")
                if not token:
                    raise ConfigError(f"environment variable {env_name} is empty")
                return token

            return identity.ClientAssertionCredential(
                tenant_id=tenant, client_id=profile.client_id, func=assertion
            )
        case AuthMode.MANAGED_IDENTITY:
            return identity.ManagedIdentityCredential(
                **({"client_id": profile.client_id} if profile.client_id else {})
            )
    raise ConfigError(f"Unknown auth mode {profile.auth}")  # pragma: no cover


class TokenProvider:
    """Async bearer-token provider; runs the sync credential in a worker thread."""

    def __init__(self, profile: Profile, credential: Any | None = None):
        self._scope = scope_for(profile)
        self._profile = profile
        self._credential = credential
        self._token: str | None = None
        self._expires_on = 0.0
        self._lock = asyncio.Lock()

    async def get_token(self) -> str:
        async with self._lock:
            if self._token and self._expires_on - time.time() > 120:
                return self._token
            if self._credential is None:
                self._credential = build_credential(self._profile)
            tok = await asyncio.to_thread(self._credential.get_token, self._scope)
            self._token, self._expires_on = tok.token, float(tok.expires_on)
            return self._token

    def invalidate(self) -> None:
        self._token = None

    async def close(self) -> None:
        close = getattr(self._credential, "close", None)
        if close:
            await asyncio.to_thread(close)


class TokenPool:
    """Round-robins token requests across several identities.

    Dataverse service-protection limits apply per user, so spreading requests over several
    application users multiplies throughput. Drop-in for `TokenProvider` in `DataverseClient`.
    """

    def __init__(self, providers: list[Any]):
        if not providers:
            raise ConfigError("a token pool needs at least one identity")
        self._providers = providers
        self._cycle = itertools.cycle(range(len(providers)))
        self._last = 0

    def __len__(self) -> int:
        return len(self._providers)

    async def get_token(self) -> str:
        self._last = next(self._cycle)
        return await self._providers[self._last].get_token()

    def invalidate(self) -> None:
        # Called after a 401: only the identity that issued the rejected token is reset.
        self._providers[self._last].invalidate()

    async def close(self) -> None:
        for p in self._providers:
            await p.close()


def build_token_provider(
    profile: Profile, profiles: dict[str, Profile] | None = None
) -> TokenProvider | TokenPool:
    """A provider for the profile, or a pool when `multiplex` lists other profiles.

    Each listed profile supplies an identity (its own auth mode and credentials); all of
    them request tokens for this profile's environment URL.
    """
    if not profile.multiplex:
        return TokenProvider(profile)
    if profiles is None:
        from d365tool.config import load_profiles

        profiles = load_profiles()
    members = [profile.model_copy(update={"multiplex": []})]
    for name in profile.multiplex:
        if name not in profiles:
            raise ConfigError(f"multiplex: no profile named '{name}'")
        members.append(
            profiles[name].model_copy(
                update={"url": profile.url, "kind": profile.kind, "multiplex": []}
            )
        )
    return TokenPool([TokenProvider(m) for m in members])
