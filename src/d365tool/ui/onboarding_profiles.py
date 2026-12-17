"""Profile and data-connection forms for the Connections page, plus status kept per profile."""

from __future__ import annotations

import getpass
import json
import time
from typing import Any

from d365tool.config import (
    AuthMode,
    ConfigError,
    DataConnection,
    DataConnectionKind,
    Profile,
    ProfileKind,
    secret_ref_for,
    store_secret,
)
from d365tool.store import open_store
from d365tool.ui import pacingform

LAST_TEST_KEY = "ui.last_test"
WRITES_LOG_KEY = "ui.writes_log"
WRITES_LOG_KEEP = 50
SECRET_AUTHS = (AuthMode.SERVICE_PRINCIPAL,)
NEEDS_APP = (
    AuthMode.SERVICE_PRINCIPAL,
    AuthMode.CERTIFICATE,
    AuthMode.WORKLOAD_IDENTITY,
)
AUTH_LABELS = {
    AuthMode.BROWSER: "Microsoft sign-in (browser)",
    AuthMode.DEVICE_CODE: "Microsoft sign-in (code on another device)",
    AuthMode.AZCLI: "Azure CLI sign-in",
    AuthMode.SERVICE_PRINCIPAL: "App registration with a client secret",
    AuthMode.CERTIFICATE: "App registration with a certificate",
    AuthMode.MANAGED_IDENTITY: "Managed identity (Azure-hosted)",
    AuthMode.WORKLOAD_IDENTITY: "Workload identity (federated token)",
}


def _s(form: Any, key: str) -> str | None:
    v = form.get(key)
    v = str(v).strip() if v is not None else ""
    return v or None


def _secret_ref(form: Any, key: str, existing: str | None, default_name: str) -> str | None:
    """A typed `keychain:` reference, else the existing one, else the UI's own reference."""
    typed = _s(form, key)
    if typed:
        if not typed.startswith("keychain:"):
            raise ValueError("A secret reference looks like keychain:service/name.")
        return typed
    return existing or secret_ref_for(default_name)


def profile_from_form(
    form: Any, *, name: str, existing: Profile | None, others: list[str]
) -> tuple[Profile, list[tuple[str, str]]]:
    """The profile the form describes and the secrets (reference, value) to store once it
    validates. Secrets typed into password fields never reach the profile itself."""
    kind = ProfileKind(_s(form, "kind") or "dataverse")
    auth = AuthMode(_s(form, "auth") or "browser")
    data: dict[str, Any] = {"kind": kind, "auth": auth}
    if kind != ProfileKind.BC:
        data["url"] = _s(form, "url") or ""
    for key in ("tenant", "client_id"):
        data[key] = _s(form, key)
    if kind == ProfileKind.BC:
        data["company"] = _s(form, "company")
        data["environment"] = _s(form, "environment")
        data["api"] = _s(form, "api")
    if kind == ProfileKind.FO:
        data["company"] = _s(form, "fo_company")
        data["cross_company"] = bool(form.get("cross_company"))
    if auth in (AuthMode.BROWSER, AuthMode.DEVICE_CODE):
        data["account"] = _s(form, "account")
    if auth == AuthMode.CERTIFICATE:
        data["cert_path"] = _s(form, "cert_path")
    if auth == AuthMode.WORKLOAD_IDENTITY:
        data["federated_token_file"] = _s(form, "federated_token_file")
        data["federated_token_env"] = _s(form, "federated_token_env")
    getlist = getattr(form, "getlist", None)
    members = getlist("multiplex") if getlist else []
    data["multiplex"] = [str(m) for m in members if str(m) in others and str(m) != name]
    days = _s(form, "retention_days")
    try:
        data["retention_days"] = int(days) if days else 90
    except ValueError:
        raise ValueError("Keep run history for: enter a number of days.") from None
    if data["retention_days"] < 1:
        raise ValueError("Keep run history for: at least 1 day.")
    data["pacing"] = pacingform.from_form(form, kind.value)
    data["allow_writes"] = existing.allow_writes if existing else False
    # Run as is set on its own (System Administrators only) and belongs to one environment.
    if (
        existing is not None
        and existing.impersonate is not None
        and kind == ProfileKind.DATAVERSE
        and data.get("url", "").rstrip("/").lower() == existing.url.lower()
    ):
        data["impersonate"] = existing.impersonate

    secrets_out: list[tuple[str, str]] = []
    if auth in NEEDS_APP and not (data["tenant"] and data["client_id"]):
        raise ValueError("This sign-in mode needs the tenant id and the app (client) id.")
    if auth == AuthMode.SERVICE_PRINCIPAL:
        value = str(form.get("client_secret") or "")
        old = existing.secret_ref if existing and existing.auth == auth else None
        ref = _secret_ref(form, "secret_ref", old, f"profile-{name}")
        if value:
            secrets_out.append((ref, value))
        elif not (old or _s(form, "secret_ref")):
            raise ValueError("Enter the client secret (it is saved in the system keychain).")
        data["secret_ref"] = ref
    if auth == AuthMode.CERTIFICATE:
        if not data["cert_path"]:
            raise ValueError("Enter the path of the certificate file (PEM or PFX).")
        value = str(form.get("cert_password") or "")
        old = existing.cert_password_ref if existing else None
        if value:
            ref = old or secret_ref_for(f"profile-{name}-cert")
            secrets_out.append((ref, value))
            data["cert_password_ref"] = ref
        else:
            data["cert_password_ref"] = old
    profile = Profile.model_validate({k: v for k, v in data.items() if v is not None})
    return profile, secrets_out


def save_secrets(pairs: list[tuple[str, str]]) -> None:
    for ref, value in pairs:
        store_secret(ref, value)


def profile_form_values(p: Profile) -> dict[str, Any]:
    """Form values for editing (never a secret: only whether one is stored)."""
    return {
        "kind": p.kind.value,
        "auth": p.auth.value,
        "url": "" if p.kind == ProfileKind.BC else p.url,
        "tenant": p.tenant or "",
        "client_id": p.client_id or "",
        "company": p.company or "",
        "environment": p.environment or "",
        "api": p.api or "",
        "cross_company": p.cross_company,
        "account": p.account or "",
        "cert_path": p.cert_path or "",
        "federated_token_file": p.federated_token_file or "",
        "federated_token_env": p.federated_token_env or "",
        "multiplex": list(p.multiplex),
        "retention_days": p.retention_days,
        "secret_stored": bool(p.secret_ref),
        "cert_password_stored": bool(p.cert_password_ref),
        **pacingform.form_values(p.pacing),
    }


def data_connection_from_form(
    form: Any, *, name: str, existing: DataConnection | None
) -> tuple[DataConnection, list[tuple[str, str]]]:
    kind = DataConnectionKind(_s(form, "kind") or "sqlserver")
    data: dict[str, Any] = {"kind": kind, "description": _s(form, "description")}
    secrets_out: list[tuple[str, str]] = []
    value = str(form.get("secret") or "")
    old = existing.password if existing else None
    if kind == DataConnectionKind.SQLSERVER:
        data["connection"] = _s(form, "connection")
        data["auth"] = _s(form, "sql_auth") or "connection_string"
        timeout = _s(form, "timeout")
        try:
            data["timeout"] = int(timeout) if timeout else 30
        except ValueError:
            raise ValueError("Timeout must be a number of seconds.") from None
        needs_secret = data["auth"] == "sql"
    else:
        data["base_url"] = _s(form, "base_url")
        data["auth"] = _s(form, "http_auth") or "none"
        data["test_url"] = _s(form, "test_url")
        data["headers"] = parse_headers(str(form.get("headers") or ""))
        needs_secret = data["auth"] in ("bearer", "basic")
    if needs_secret:
        data["user"] = _s(form, "user")
        ref = old or secret_ref_for(f"conn-{name}")
        if value:
            secrets_out.append((ref, value))
        elif not old:
            raise ValueError("Enter the password or token (it is saved in the system keychain).")
        data["password"] = ref
    conn = DataConnection.model_validate({k: v for k, v in data.items() if v is not None})
    return conn, secrets_out


def parse_headers(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep or not key.strip():
            raise ValueError(f"Headers: write one 'Name: value' per line ('{line.strip()}').")
        if any(w in key.lower() for w in ("authorization", "key", "token", "secret")):
            v = value.strip()
            if v and "${keychain:" not in v and not v.startswith("keychain:"):
                raise ValueError(
                    f"Header '{key.strip()}' looks secret: use the password field or a "
                    "${keychain:service/name} reference."
                )
        out[key.strip()] = value.strip()
    return out


def data_connection_form_values(c: DataConnection) -> dict[str, Any]:
    return {
        "kind": c.kind.value,
        "description": c.description or "",
        "connection": c.connection or "",
        "sql_auth": c.auth if c.kind == DataConnectionKind.SQLSERVER else "connection_string",
        "http_auth": c.auth if c.kind == DataConnectionKind.HTTP else "none",
        "user": c.user or "",
        "timeout": c.timeout,
        "base_url": c.base_url or "",
        "test_url": c.test_url or "",
        "headers": "\n".join(f"{k}: {v}" for k, v in c.headers.items()),
        "secret_stored": bool(c.password),
    }


# status kept in each profile's store


def _kv_json(name: str, key: str) -> Any:
    try:
        with open_store(name) as store:
            raw = store.kv_get(key)
    except Exception:
        return None
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def last_test(name: str) -> dict[str, Any] | None:
    return _kv_json(name, LAST_TEST_KEY)


def record_test(name: str, ok: bool, message: str) -> None:
    with open_store(name) as store:
        store.kv_set(LAST_TEST_KEY, json.dumps({"ok": ok, "at": time.time(), "message": message}))


def writes_log(name: str) -> list[dict[str, Any]]:
    return _kv_json(name, WRITES_LOG_KEY) or []


def record_writes(name: str, on: bool, account: str | None = None) -> None:
    """Who switched writes on or off, and when."""
    try:
        who = getpass.getuser()
    except Exception:
        who = "unknown"
    if account:
        who = f"{who} ({account})"
    with open_store(name) as store:
        raw = store.kv_get(WRITES_LOG_KEY)
        log = json.loads(raw) if raw else []
        log.append({"on": on, "at": time.time(), "by": who})
        store.kv_set(WRITES_LOG_KEY, json.dumps(log[-WRITES_LOG_KEEP:]))


def unique_name(base: str, taken: set[str] | list[str]) -> str:
    import re

    slug = re.sub(r"[^a-z0-9._-]+", "-", base.lower()).strip("-._")[:56] or "env"
    if slug not in taken:
        return slug
    n = 2
    while f"{slug}-{n}" in taken:
        n += 1
    return f"{slug}-{n}"


def check_deletable(name: str, profiles: dict[str, Profile]) -> None:
    users = [n for n, p in profiles.items() if name in p.multiplex]
    if users:
        raise ConfigError(
            f"'{name}' is shared by {', '.join(users)} (multiplex); remove it there first."
        )
