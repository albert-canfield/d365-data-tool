"""Data connection forms: the fields each kind shows, reading them back, and list summaries."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from d365tool.config import (
    DATA_CONNECTION_AUTH,
    DATABASE_KINDS,
    DEFAULT_PORTS,
    STORAGE_KINDS,
    DataConnection,
    DataConnectionKind,
    home_dir,
    is_secret_ref,
    secret_ref_for,
)
from d365tool.ui import pacingform

# (kind, label, icon, one-line description) by group, in menu order
KIND_GROUPS: list[tuple[str, list[tuple[str, str, str, str]]]] = [
    (
        "Files & storage",
        [
            ("sftp", "SFTP", "server-folder", "Files on an SSH server"),
            ("ftp", "FTP / FTPS", "server-folder", "Files on an FTP server"),
            ("azure_blob", "Azure Blob Storage", "cloud", "A storage account container"),
            ("adls", "Azure Data Lake (Gen2)", "cloud", "A hierarchical file system"),
            ("s3", "Amazon S3", "cloud", "A bucket on S3 or an S3-compatible store"),
            ("sharepoint", "SharePoint library", "folder", "Documents on a SharePoint site"),
        ],
    ),
    (
        "Databases",
        [
            ("sqlserver", "SQL Server / Azure SQL", "database", "ODBC connection string"),
            ("postgres", "PostgreSQL", "database", "Host, database and login"),
            ("mysql", "MySQL / MariaDB", "database", "Host, database and login"),
            ("oracle", "Oracle", "database", "Host, service name and login"),
        ],
    ),
    (
        "Web & email",
        [
            ("http", "Web API (HTTP)", "globe", "A JSON API with a base URL"),
            ("oauth", "OAuth token", "key", "Client credentials or a refresh token"),
            ("smtp", "Email (SMTP)", "mail", "Send mail through a server"),
        ],
    ),
]
KINDS = {k: (label, icon, desc) for _, items in KIND_GROUPS for k, label, icon, desc in items}

AUTH_LABELS: dict[str, dict[str, str]] = {
    "sqlserver": {
        "connection_string": "As written in the connection string",
        "sql": "SQL login (user and password)",
        "entra": "Microsoft Entra (an environment's sign-in)",
    },
    "http": {
        "none": "None, or in the headers",
        "bearer": "Bearer token",
        "basic": "User and password (basic)",
        "api_key_basic": "API key as the user name (basic, no password)",
    },
    "oauth": {
        "client_credentials": "Client credentials (client id and secret)",
        "refresh_token": "Refresh token",
    },
    "sftp": {"password": "Password", "key": "Private key file", "agent": "SSH agent"},
    "ftp": {"password": "User and password", "anonymous": "Anonymous"},
    "azure_blob": {
        "entra": "Microsoft Entra (an environment's sign-in)",
        "connection_string": "Storage connection string",
        "account_key": "Account key",
        "sas": "SAS token",
    },
    "s3": {
        "default": "Default AWS credentials (environment, instance role)",
        "keys": "Access key and secret",
        "profile": "Named AWS profile",
    },
    "sharepoint": {"entra": "Microsoft Entra (an environment's sign-in)"},
    "smtp": {"password": "User and password", "none": "No sign-in"},
    "postgres": {"password": "User and password"},
}
AUTH_LABELS["adls"] = AUTH_LABELS["azure_blob"]
AUTH_LABELS["mysql"] = AUTH_LABELS["oracle"] = AUTH_LABELS["postgres"]

# secret attribute -> (form field, keychain name suffix)
SECRETS = {"password": ("secret", ""), "passphrase": ("passphrase", "-passphrase"),
           "refresh_token": ("refresh", "-refresh")}  # fmt: skip


@dataclass
class F:
    key: str  # model attribute
    label: str
    kind: str = "text"  # text, int, secret, select, area, profile, hostkey, authfixed
    help: str = ""
    placeholder: str = ""
    required: bool = False
    when: tuple[str, ...] = ()  # auth values that show the field
    choices: tuple[tuple[str, str], ...] = ()
    wide: bool = False


@dataclass
class Section:
    title: str
    desc: str = ""
    fields: list[F] = field(default_factory=list)
    advanced: bool = False


def auth_field(kind: str) -> str:
    return {"sqlserver": "sql_auth", "http": "http_auth"}.get(kind, "auth")


def _auth(kind: str, help: str = "") -> F:
    labels = AUTH_LABELS[kind]
    if len(labels) == 1:
        return F("auth", "Sign-in", "authfixed", help, choices=tuple(labels.items()))
    return F("auth", "Method", "select", help, choices=tuple(labels.items()))


def _port(kind: str) -> F:
    return F("port", "Port", "int", placeholder=str(DEFAULT_PORTS.get(kind, "")))


def _base_folder() -> F:
    return F("path", "Base folder", help="Relative job paths start here.", placeholder="/")


TIMEOUT = F("timeout", "Timeout (seconds)", "int", placeholder="30")
PROFILE = F(
    "profile",
    "Environment whose sign-in to use",
    "profile",
    "Empty: the job's own environment.",
    when=("entra",),
)


def sections(kind: str) -> list[Section]:
    """The form for a kind, in Connection / Sign-in / Advanced sections."""
    if kind == "sqlserver":
        return [
            Section("Connection", "An ODBC connection string.", [
                F("connection", "Connection string", "area", "Don't type passwords into the "
                  "string: use Sign-in below, or a ${keychain:service/name} reference.",
                  "Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso.database.windows."
                  "net;Database=sales;Encrypt=yes", required=True, wide=True),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "User", when=("sql",)),
                F("password", "Password", "secret", when=("sql",)), PROFILE,
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "http":
        return [
            Section("Connection", "Requests go to paths under the base URL.", [
                F("base_url", "Base URL", placeholder="https://api.contoso.com/v1", required=True),
                F("test_url", "Test URL", help="Optional; relative to the base.",
                  placeholder="status"),
                F("headers", "Headers", "area", "One Name: value per line; put secrets in a "
                  "${keychain:service/name} reference.", "x-api-key: ${keychain:d365tool/api}",
                  wide=True),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "User", when=("basic",)),
                F("password", "Token, password or API key", "secret",
                  when=("bearer", "basic", "api_key_basic")),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "oauth":
        return [
            Section("Connection", "Where tokens come from.", [
                F("token_url", "Token URL", placeholder="https://login.contoso.com/oauth/token",
                  required=True, wide=True),
                F("client_id", "Client id", required=True),
                F("scope", "Scope", help="Space-separated.", placeholder="api://contoso/.default"),
            ]),
            Section("Sign-in", "", [
                _auth(kind),
                F("password", "Client secret", "secret",
                  help="Optional with a refresh token when the server doesn't ask for it."),
                F("refresh_token", "Refresh token", "secret", when=("refresh_token",)),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind in DATABASE_KINDS:
        db_label = "Service name" if kind == "oracle" else "Database"
        dsn_help = {
            "postgres": "Instead of host and database, e.g. host=db port=5432 dbname=sales "
            "sslmode=require. Use sslmode=require (or verify-full) for SSL.",
            "oracle": "An Easy Connect string or TNS alias instead of host and service name; "
            "use tcps:// for TLS.",
            "mysql": "Not used for MySQL; SSL follows the server's settings.",
        }[kind]
        return [
            Section("Connection", "", [
                F("host", "Host", placeholder="db.contoso.com", required=True), _port(kind),
                F("database", db_label, placeholder="sales" if kind != "oracle" else "ORCLPDB1"),
            ]),
            Section("Sign-in", "", [
                F("user", "User", required=True), F("password", "Password", "secret"),
            ]),
            Section("Advanced", "Connection string, SSL and time-outs.", [
                F("connection", "DSN / connection string", "area", dsn_help, wide=True),
                TIMEOUT,
            ], advanced=True),
        ]  # fmt: skip
    if kind == "sftp":
        return [
            Section("Connection", "", [
                F("host", "Host", placeholder="sftp.contoso.com", required=True), _port(kind),
                _base_folder(),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "User", required=True),
                F("password", "Password", "secret", when=("password",)),
                F("key_file", "Private key file", placeholder="~/.ssh/id_ed25519", when=("key",)),
                F("passphrase", "Key passphrase", "secret", "Only if the key has one.",
                  when=("key",)),
            ]),
            Section("Host key", "How the server's identity is checked.", [
                F("insecure_host_key", "Host key check", "hostkey"),
                F("known_hosts", "known_hosts file", help="Empty: your ~/.ssh/known_hosts.",
                  placeholder="~/.ssh/known_hosts"),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "ftp":
        return [
            Section("Connection", "", [
                F("host", "Host", placeholder="ftp.contoso.com", required=True), _port(kind),
                F("tls", "Encryption", "select", choices=(
                    ("", "None (plain FTP)"), ("explicit", "FTPS (explicit TLS)"))),
                _base_folder(),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "User", when=("password",)),
                F("password", "Password", "secret", when=("password",)),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind in ("azure_blob", "adls"):
        cont = "File system" if kind == "adls" else "Container"
        return [
            Section("Connection", "", [
                F("account", "Storage account", placeholder="contosodata",
                  when=("entra", "account_key", "sas")),
                F("container", cont, placeholder="exports"), _base_folder(),
            ]),
            Section("Sign-in", "", [
                _auth(kind), PROFILE,
                F("password", "Account key", "secret", when=("account_key",)),
                F("password", "SAS token", "secret", when=("sas",)),
                F("password", "Storage connection string", "secret",
                  when=("connection_string",)),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "s3":
        return [
            Section("Connection", "", [
                F("container", "Bucket", placeholder="contoso-exports", required=True),
                F("region", "Region", placeholder="eu-west-1"),
                F("endpoint_url", "Endpoint URL", help="Only for S3-compatible stores.",
                  placeholder="https://s3.contoso.com"),
                _base_folder(),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "Access key id", when=("keys",)),
                F("password", "Secret access key", "secret", when=("keys",)),
                F("aws_profile", "AWS profile", placeholder="default", when=("profile",)),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "sharepoint":
        return [
            Section("Connection", "", [
                F("site", "Site", placeholder="contoso.sharepoint.com/sites/Finance",
                  required=True, wide=True),
                F("library", "Library", help="Empty: the site's default document library.",
                  placeholder="Documents"),
                _base_folder(),
            ]),
            Section("Sign-in", "", [_auth(kind), PROFILE]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    if kind == "smtp":
        return [
            Section("Connection", "", [
                F("host", "Host", placeholder="smtp.office365.com", required=True), _port(kind),
                F("tls", "Encryption", "select", choices=(
                    ("", "STARTTLS (recommended)"), ("ssl", "SSL/TLS from the start"),
                    ("none", "None (unencrypted)"))),
                F("from_address", "From address", placeholder="reports@contoso.com"),
            ]),
            Section("Sign-in", "", [
                _auth(kind), F("user", "User", when=("password",)),
                F("password", "Password", "secret", when=("password",)),
            ]),
            Section("Advanced", "", [TIMEOUT], advanced=True),
        ]  # fmt: skip
    raise ValueError(f"unknown connection type '{kind}'")


def all_fields(kind: str) -> list[F]:
    return [f for s in sections(kind) for f in s.fields]


def _s(form: Any, key: str) -> str | None:
    v = form.get(key)
    v = str(v).strip() if v is not None else ""
    return v or None


def from_form(
    form: Any, *, name: str, existing: DataConnection | None
) -> tuple[DataConnection, list[tuple[str, str]]]:
    """The connection the form describes, and (keychain reference, secret) pairs to save."""
    kind = _s(form, "kind") or "sqlserver"
    if kind not in KINDS:
        raise ValueError(f"Unknown connection type '{kind}'.")
    auths = DATA_CONNECTION_AUTH[kind]
    auth = _s(form, auth_field(kind)) or auths[0]
    if auth not in auths:
        raise ValueError(f"Unknown sign-in method '{auth}'.")
    data: dict[str, Any] = {"kind": kind, "auth": auth, "description": _s(form, "description")}
    out: list[tuple[str, str]] = []
    done: set[str] = set()
    for f in all_fields(kind):
        if f.key in done or (f.when and auth not in f.when):
            continue
        done.add(f.key)
        if f.kind in ("authfixed",) or f.key == "auth":
            continue
        if f.kind == "secret":
            data[f.key] = _secret(form, f, name, kind, existing, out)
        elif f.kind == "int":
            v = _s(form, f.key)
            try:
                data[f.key] = int(v) if v else None
            except ValueError:
                raise ValueError(f"{f.label} must be a whole number.") from None
        elif f.kind == "hostkey":
            data["insecure_host_key"] = form.get("host_key") == "insecure"
        elif f.key == "headers":
            from d365tool.ui.onboarding_profiles import parse_headers

            data["headers"] = parse_headers(str(form.get("headers") or ""))
        else:
            data[f.key] = _s(form, f.key)
    data["pacing"] = pacingform.from_form(form, kind)
    # The writes switch is changed on its own, with a confirmation, never by this form.
    data["allow_writes"] = bool(existing and existing.allow_writes)
    data = {k: v for k, v in data.items() if v is not None and v != {}}
    return DataConnection.model_validate(data), out


def _secret(
    form: Any,
    f: F,
    name: str,
    kind: str,
    existing: DataConnection | None,
    out: list[tuple[str, str]],
) -> str | None:
    field_name, suffix = SECRETS[f.key]
    old = getattr(existing, f.key, None) if existing and existing.kind.value == kind else None
    typed_ref = _s(form, field_name + "_ref")
    value = str(form.get(field_name) or "")
    if typed_ref:
        if not is_secret_ref(typed_ref):
            raise ValueError(
                f"{f.label}: a reference looks like keychain:service/name or env:NAME."
            )
        if value:
            # A value typed next to a keychain reference is saved there, never dropped.
            if not typed_ref.startswith("keychain:"):
                raise ValueError(
                    f"{f.label}: {typed_ref} is read from the environment; clear the reference "
                    "to keep the typed value in the keychain."
                )
            out.append((typed_ref, value))
        return typed_ref
    if value:
        mine = secret_ref_for(f"conn-{name}{suffix}")
        ref = old if old and old.startswith("keychain:") and old == mine else mine
        out.append((ref, value))
        return ref
    return old


def form_values(c: DataConnection) -> dict[str, Any]:
    kind = c.kind.value
    v: dict[str, Any] = {"kind": kind, "description": c.description or ""}
    v[auth_field(kind)] = c.auth
    for f in all_fields(kind):
        if f.kind == "secret":
            ref = getattr(c, f.key)
            v[SECRETS[f.key][0] + "_stored"] = bool(ref)
            if ref and not ref.startswith("keychain:d365tool/conn-"):
                v[SECRETS[f.key][0] + "_ref"] = ref
        elif f.kind == "hostkey":
            v["host_key"] = "insecure" if c.insecure_host_key else ""
        elif f.key == "headers":
            v["headers"] = "\n".join(f"{k}: {x}" for k, x in c.headers.items())
        elif f.key not in ("auth",):
            val = getattr(c, f.key, None)
            v[f.key] = "" if val is None or (f.key == "timeout" and val == 30) else val
    v.update(pacingform.form_values(c.pacing))
    return v


def summary(c: DataConnection) -> str:
    """Where a connection points, for the list (no secrets)."""
    k = c.kind.value
    if k == "sqlserver":
        from d365tool.connectors.secrets import redact

        return redact(c.connection or "")
    if k in ("http",):
        return c.base_url or ""
    if k == "oauth":
        return c.token_url or ""
    if k in ("azure_blob", "adls"):
        where = f"{c.account or '(connection string)'}/{c.container or ''}"
    elif k == "s3":
        where = f"s3://{c.container or ''}" + (f" ({c.region})" if c.region else "")
    elif k == "sharepoint":
        where = (c.site or "") + (f" / {c.library}" if c.library else "")
    else:
        port = c.port_or_default()
        where = f"{c.user + '@' if c.user and k != 'smtp' else ''}{c.host or ''}"
        where += f":{port}" if port else ""
        if c.database:
            where += f"/{c.database}"
    if c.path and k in STORAGE_KINDS:
        where += f" · {c.path}"
    return where


def kinds_for(field: str, model_type: str | None) -> tuple[str, ...]:
    """Connection kinds a job field can use."""
    if field in ("connection", "to_connection") and model_type in (
        None, "csv", "xlsx", "parquet", "json", "xml", "post",
    ):  # fmt: skip
        return tuple(sorted(STORAGE_KINDS))
    if model_type == "sqlserver":
        return ("sqlserver",)
    if model_type in DATABASE_KINDS:
        return (model_type,)
    if model_type == "http":
        return ("http", "oauth")
    if model_type == "email":
        return ("smtp",)
    return tuple(k.value for k in DataConnectionKind)


# last test results, kept with the UI state


def _state_path() -> Any:
    return home_dir() / "ui-tests.json"


def last_tests() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_test(name: str, ok: bool, message: str) -> None:
    data = last_tests()
    data[name] = {"ok": ok, "at": time.time(), "message": message[:300]}
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def forget_test(name: str) -> None:
    data = last_tests()
    if data.pop(name, None) is not None:
        _state_path().write_text(json.dumps(data), encoding="utf-8")
