"""Connection profiles and local paths."""

from __future__ import annotations

import os
import re
import sys
import uuid
from enum import StrEnum
from pathlib import Path
from typing import Any

import platformdirs
import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from d365tool.oscompat import atomic_write_text, safe_name


class AuthMode(StrEnum):
    AZCLI = "azcli"
    BROWSER = "browser"
    DEVICE_CODE = "device-code"
    SERVICE_PRINCIPAL = "service-principal"
    MANAGED_IDENTITY = "managed-identity"
    CERTIFICATE = "service-principal-cert"
    WORKLOAD_IDENTITY = "workload-identity"


class ProfileKind(StrEnum):
    DATAVERSE = "dataverse"
    FO = "fo"
    BC = "bc"


BC_API_HOST = "https://api.businesscentral.dynamics.com"
KIND_LABELS = {
    ProfileKind.DATAVERSE: "Dataverse",
    ProfileKind.FO: "Finance & Operations",
    ProfileKind.BC: "Business Central",
}


class ConfigError(Exception):
    pass


class RunAs(BaseModel):
    """The system user a Dataverse connection acts on behalf of (set by a System
    Administrator). `name` and `object_id` are cached when it is set."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = None
    # Microsoft Entra object id (sent as CallerObjectId); without it MSCRMCallerID is used.
    object_id: str | None = None
    application_user: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_id(cls, data: object) -> object:
        return {"id": data} if isinstance(data, str) else data

    @field_validator("id", "object_id")
    @classmethod
    def _guid(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            return str(uuid.UUID(str(v).strip().strip("{}")))
        except ValueError:
            raise ValueError(f"impersonate: {v!r} is not a GUID") from None

    @property
    def label(self) -> str:
        return self.name or self.id


# Same values as write.spec MAX_CONCURRENCY / MAX_BATCH_SIZE (not imported: import cycle).
PACING_MAX_PARALLEL = 52
PACING_MAX_BATCH = 1000
PACING_MAX_RETRIES = 50


class Pacing(BaseModel):
    """Throttling and retries for one connection. Every field is optional; empty means the
    built-in default. A job's own explicit settings (a destination's batch size or
    concurrency, a source's concurrency, the job's `resilience:`) win over these.
    Which fields a connection kind uses: `PACING_FIELDS`."""

    model_config = ConfigDict(extra="forbid")

    max_parallel: int | None = Field(
        None,
        ge=1,
        le=PACING_MAX_PARALLEL,
        description="Most requests at once: the ceiling of automatic parallelism, or the "
        "fixed number when adaptive is off.",
    )
    adaptive: bool | None = Field(
        None, description="Adapt parallelism to throttling (default: on)."
    )
    batch_size: int | None = Field(
        None, ge=1, le=PACING_MAX_BATCH, description="Default rows per write batch."
    )
    requests_per_minute: int | None = Field(
        None, ge=1, description="Hard cap on requests sent per minute, for the whole client."
    )
    max_retries: int | None = Field(
        None,
        ge=0,
        le=PACING_MAX_RETRIES,
        description="Retries of a request after a 5xx, 408, timeout or dropped connection.",
    )
    max_throttle_retries: int | None = Field(
        None,
        ge=0,
        le=PACING_MAX_RETRIES,
        description="Retries of a request the service throttled (429).",
    )
    max_backoff: float | None = Field(
        None, gt=0, le=300, description="Longest wait (seconds) between two retries."
    )
    outage_wait: float | None = Field(
        None,
        ge=0,
        le=86400,
        description="Seconds to keep retrying a page or batch while the service is "
        "unreachable (0: stop at once).",
    )

    def is_empty(self) -> bool:
        return not self.model_dump(exclude_none=True)


def _no_empty_pacing(v: Pacing | None) -> Pacing | None:
    return None if v is None or v.is_empty() else v


_RETRIES = ("max_retries", "max_throttle_retries", "max_backoff", "outage_wait")
# The pacing fields each kind of connection uses (profiles: dataverse, fo, bc; data
# connections: the rest). File stores and mail servers have none.
PACING_FIELDS: dict[str, tuple[str, ...]] = {
    "dataverse": ("max_parallel", "adaptive", "batch_size", "requests_per_minute", *_RETRIES),
    "fo": ("batch_size", "requests_per_minute", *_RETRIES),
    "bc": ("batch_size", "requests_per_minute", *_RETRIES),
    "http": ("requests_per_minute", *_RETRIES),
    "oauth": ("requests_per_minute", *_RETRIES),
    "sqlserver": ("batch_size",),
    "postgres": ("batch_size",),
    "mysql": ("batch_size",),
    "oracle": ("batch_size",),
}


def _check_pacing(v: Pacing | None, kind: str) -> None:
    if v is None:
        return
    allowed = PACING_FIELDS.get(kind, ())
    extra = [k for k in v.model_dump(exclude_none=True) if k not in allowed]
    if extra:
        what = ", ".join(f"pacing.{k}" for k in extra)
        raise ValueError(f"{what} doesn't apply to a {kind} connection")


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # dataverse (default), fo (Finance & Operations OData) or bc (Business Central API).
    kind: ProfileKind = ProfileKind.DATAVERSE
    url: str
    auth: AuthMode = AuthMode.AZCLI
    tenant: str | None = None
    client_id: str | None = None
    secret_ref: str | None = None
    allow_writes: bool = False
    # Certificate auth: path to a PEM or PFX file; password (PFX) from a keyring reference.
    cert_path: str | None = None
    cert_password_ref: str | None = None
    # Workload identity / federated credential: file holding the federated token (e.g. the
    # Kubernetes projected token), or an env var name that holds the token itself.
    federated_token_file: str | None = None
    federated_token_env: str | None = None
    # Other profiles whose identities share this profile's traffic round-robin.
    multiplex: list[str] = []
    retention_days: int = 90
    # Business Central: environment name (production, sandbox, ...) and company (name or id).
    # Finance & Operations: `company` is the dataAreaId used when a written row has none.
    environment: str | None = None
    company: str | None = None
    # Business Central custom API route `publisher/group/version` (default: the standard v2.0).
    api: str | None = None
    # Finance & Operations: add cross-company=true to every request (all companies).
    cross_company: bool = False
    # Browser / device-code sign-in: the account (user name) whose saved sign-in to reuse.
    account: str | None = None
    # Dataverse: every request acts on behalf of this system user ("Run as").
    impersonate: RunAs | None = None
    # Throttling and retries for every request to this environment.
    pacing: Pacing | None = None
    # Set for profiles built from environment variables; never written to profiles.yaml.
    from_env: bool = Field(default=False, exclude=True)
    client_secret: SecretStr | None = Field(default=None, exclude=True, repr=False)

    @model_validator(mode="before")
    @classmethod
    def _bc_default_url(cls, data: object) -> object:
        if isinstance(data, dict) and str(data.get("kind", "")) == "bc" and not data.get("url"):
            return {**data, "url": BC_API_HOST}
        return data

    @field_validator("pacing")
    @classmethod
    def _pacing(cls, v: Pacing | None) -> Pacing | None:
        return _no_empty_pacing(v)

    @field_validator("url")
    @classmethod
    def _clean_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("https://", "http://")):
            raise ValueError("url must start with https://")
        return v

    @model_validator(mode="after")
    def _kind_fields(self) -> Profile:
        if self.kind == ProfileKind.BC:
            if not (self.tenant and self.environment):
                raise ValueError("a bc profile needs tenant and environment")
            if self.api is not None and self.api.strip("/").count("/") != 2:
                raise ValueError("api must look like publisher/group/version")
        elif self.environment or self.api:
            raise ValueError("environment and api apply to bc profiles only")
        if self.cross_company and self.kind != ProfileKind.FO:
            raise ValueError("cross_company applies to fo profiles only")
        if self.impersonate is not None and self.kind != ProfileKind.DATAVERSE:
            raise ValueError("impersonate applies to dataverse profiles only")
        _check_pacing(self.pacing, self.kind.value)
        return self

    @property
    def kind_label(self) -> str:
        return KIND_LABELS[self.kind]


class ProfilesFile(BaseModel):
    profiles: dict[str, Profile] = {}


def home_dir() -> Path:
    env = os.environ.get("D365TOOL_HOME")
    return Path(env).expanduser() if env else Path.home() / ".d365tool"


def profiles_path() -> Path:
    return home_dir() / "profiles.yaml"


def data_dir() -> Path:
    if os.environ.get("D365TOOL_HOME"):
        path = home_dir() / "data"
    else:
        path = Path(platformdirs.user_data_dir("d365tool", appauthor=False))
    path.mkdir(parents=True, exist_ok=True)
    return path


def store_path(profile_name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", profile_name)
    if sys.platform == "win32":
        # Device names (CON, NUL, COM1...) are not usable as file names there.
        safe = safe_name(safe, default="profile", max_len=100)
    return data_dir() / f"{safe}.sqlite"


_ENV_PREFIX = "D365TOOL_PROFILE_"
_ENV_FIELDS = {
    "KIND": "kind",
    "ENVIRONMENT": "environment",
    "CROSS_COMPANY": "cross_company",
    "COMPANY": "company",
    "URL": "url",
    "AUTH": "auth",
    "CLIENT_ID": "client_id",
    "TENANT": "tenant",
    "CLIENT_SECRET": "client_secret",
    "CERT_PATH": "cert_path",
    "FEDERATED_TOKEN_FILE": "federated_token_file",
    "FEDERATED_TOKEN_ENV": "federated_token_env",
    "CERT_PASSWORD_REF": "cert_password_ref",
    "ALLOW_WRITES": "allow_writes",
    "RETENTION_DAYS": "retention_days",
    "MULTIPLEX": "multiplex",
    "IMPERSONATE": "impersonate",
}


def env_profiles(environ: dict[str, str] | None = None) -> dict[str, Profile]:
    """Profiles defined by `D365TOOL_PROFILE_<NAME>_<FIELD>` variables (names are lower-cased).

    Secrets taken from the environment stay in memory and are never saved.
    """
    environ = dict(os.environ) if environ is None else environ
    grouped: dict[str, dict[str, object]] = {}
    for key, value in environ.items():
        if not key.startswith(_ENV_PREFIX):
            continue
        rest = key[len(_ENV_PREFIX) :]
        for suffix, field in _ENV_FIELDS.items():
            if rest.endswith("_" + suffix) and len(rest) > len(suffix) + 1:
                name = rest[: -len(suffix) - 1].lower().replace("_", "-")
                v: object = value
                if field in ("allow_writes", "cross_company"):
                    v = value.strip().lower() in ("1", "true", "yes")
                elif field == "multiplex":
                    v = [x.strip() for x in value.split(",") if x.strip()]
                grouped.setdefault(name, {})[field] = v
                break
    out: dict[str, Profile] = {}
    for name, fields in grouped.items():
        if "url" not in fields and fields.get("kind") != "bc":
            continue
        try:
            out[name] = Profile.model_validate({**fields, "from_env": True})
        except ValueError as e:
            raise ConfigError(f"environment profile '{name}': {e}") from e
    return out


def load_profiles(path: Path | None = None, *, include_env: bool = True) -> dict[str, Profile]:
    explicit = path is not None
    path = path or profiles_path()
    profiles: dict[str, Profile] = {}
    if path.exists():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            profiles = ProfilesFile.model_validate(raw).profiles
        except (yaml.YAMLError, ValueError) as e:
            raise ConfigError(f"{path}: {e}") from e
    if include_env and not explicit:
        profiles = {**profiles, **env_profiles()}
    return profiles


def save_profiles(profiles: dict[str, Profile], path: Path | None = None) -> None:
    path = path or profiles_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"profiles": {n: _dump(p) for n, p in profiles.items() if not p.from_env}}
    atomic_write_text(path, yaml.safe_dump(data, sort_keys=False))


# Fields added after the first release; left out of profiles.yaml while at their default.
_QUIET_DEFAULTS: dict[str, object] = {"kind": "dataverse", "cross_company": False}


def _dump(p: Profile) -> dict[str, object]:
    d = p.model_dump(mode="json", exclude_none=True)
    for k, v in _QUIET_DEFAULTS.items():
        if d.get(k) == v:
            d.pop(k)
    return d


def resolve_profile_name(name: str | None, profiles: dict[str, Profile] | None = None) -> str:
    profiles = load_profiles() if profiles is None else profiles
    if name:
        if name not in profiles:
            raise ConfigError(f"No profile named '{name}'. Run `d365 profile list`.")
        return name
    if "default" in profiles:
        return "default"
    if len(profiles) == 1:
        return next(iter(profiles))
    if not profiles:
        raise ConfigError("No profiles yet. Add one with `d365 profile add`.")
    raise ConfigError("Several profiles exist; pass --profile NAME.")


def get_profile(name: str | None = None) -> tuple[str, Profile]:
    profiles = load_profiles()
    resolved = resolve_profile_name(name, profiles)
    return resolved, profiles[resolved]


def is_secret_ref(ref: str | None) -> bool:
    """A keyring reference (`keychain:<service>/<name>`) or an environment variable
    reference (`env:NAME`); never the secret itself."""
    return bool(ref) and str(ref).startswith(("keychain:", "env:"))


def resolve_secret(ref: str) -> str:
    """Resolve `keychain:<service>/<name>` through the OS keyring, or `env:NAME` from the
    environment."""
    scheme, _, rest = ref.partition(":")
    if scheme == "env" and rest:
        value = os.environ.get(rest)
        if value is None:
            raise ConfigError(f"environment variable '{rest}' is not set (for '{ref}')")
        return value
    if scheme != "keychain" or "/" not in rest:
        raise ConfigError(f"Unsupported secret_ref '{ref}'; expected keychain:<service>/<name>")
    service, _, account = rest.partition("/")
    secret = _get_keyring(service, account)
    if secret is None:
        raise ConfigError(f"No secret found in keyring for '{ref}'")
    return secret


KEYRING_SERVICE = "d365tool"


def secret_ref_for(name: str) -> str:
    """The keyring reference the UI uses for a secret it stores on the user's behalf."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return f"keychain:{KEYRING_SERVICE}/{safe}"


def _split_ref(ref: str) -> tuple[str, str]:
    scheme, _, rest = ref.partition(":")
    if scheme != "keychain" or "/" not in rest:
        raise ConfigError(f"Unsupported secret_ref '{ref}'; expected keychain:<service>/<name>")
    service, _, account = rest.partition("/")
    return service, account


# Windows Credential Manager holds at most 2560 bytes (1280 UTF-16 characters) per secret;
# longer values (certificates, long tokens) are split over numbered entries there.
WIN_SECRET_MAX_BYTES = 2560
CHUNK_CHARS = 600
_CHUNKED = "d365tool-chunked:"


def _chunk_account(account: str, i: int) -> str:
    return f"{account}#{i}"


def _get_keyring(service: str, account: str) -> str | None:
    import keyring

    value = keyring.get_password(service, account)
    if value is None or not value.startswith(_CHUNKED):
        return value
    try:
        count = int(value.removeprefix(_CHUNKED))
    except ValueError:
        return value
    parts = [keyring.get_password(service, _chunk_account(account, i)) for i in range(count)]
    if any(p is None for p in parts):
        raise ConfigError(f"keyring entry {service}/{account} is incomplete; store it again")
    return "".join(p for p in parts if p is not None)


def _delete_chunks(service: str, account: str) -> None:
    import keyring
    from keyring.errors import PasswordDeleteError

    value = keyring.get_password(service, account)
    if not value or not value.startswith(_CHUNKED):
        return
    try:
        count = int(value.removeprefix(_CHUNKED))
    except ValueError:
        return
    for i in range(count):
        try:
            keyring.delete_password(service, _chunk_account(account, i))
        except PasswordDeleteError:
            pass


def store_secret(ref: str, value: str) -> None:
    """Save a secret in the OS keyring under a `keychain:<service>/<name>` reference."""
    import keyring

    service, account = _split_ref(ref)
    _delete_chunks(service, account)
    if sys.platform == "win32" and len(value.encode("utf-16-le")) > WIN_SECRET_MAX_BYTES:
        parts = [value[i : i + CHUNK_CHARS] for i in range(0, len(value), CHUNK_CHARS)]
        for i, part in enumerate(parts):
            keyring.set_password(service, _chunk_account(account, i), part)
        keyring.set_password(service, account, f"{_CHUNKED}{len(parts)}")
        return
    keyring.set_password(service, account, value)


def delete_secret(ref: str) -> None:
    import keyring
    from keyring.errors import PasswordDeleteError

    service, account = _split_ref(ref)
    _delete_chunks(service, account)
    try:
        keyring.delete_password(service, account)
    except PasswordDeleteError:
        pass


class DataConnectionKind(StrEnum):
    SQLSERVER = "sqlserver"
    HTTP = "http"
    OAUTH = "oauth"
    POSTGRES = "postgres"
    MYSQL = "mysql"
    ORACLE = "oracle"
    SFTP = "sftp"
    FTP = "ftp"
    AZURE_BLOB = "azure_blob"
    ADLS = "adls"
    S3 = "s3"
    SHAREPOINT = "sharepoint"
    SMTP = "smtp"


STORAGE_KINDS = frozenset({"sftp", "ftp", "azure_blob", "adls", "s3", "sharepoint"})
DATABASE_KINDS = frozenset({"postgres", "mysql", "oracle"})
# Allowed `auth` values per kind; the first is the default.
DATA_CONNECTION_AUTH: dict[str, tuple[str, ...]] = {
    "sqlserver": ("connection_string", "sql", "entra"),
    "http": ("none", "bearer", "basic", "api_key_basic", "connection_string"),
    "oauth": ("client_credentials", "refresh_token"),
    "postgres": ("password",),
    "mysql": ("password",),
    "oracle": ("password",),
    "sftp": ("password", "key", "agent"),
    "ftp": ("password", "anonymous"),
    "azure_blob": ("entra", "connection_string", "account_key", "sas"),
    "adls": ("entra", "connection_string", "account_key", "sas"),
    "s3": ("default", "keys", "profile"),
    "sharepoint": ("entra",),
    "smtp": ("password", "none"),
}
DEFAULT_PORTS = {
    "postgres": 5432,
    "mysql": 3306,
    "oracle": 1521,
    "sftp": 22,
    "ftp": 21,
    "smtp": 587,
}


class DataConnection(BaseModel):
    """A named connection that jobs reference with `connection: <name>`: a database, a web
    API, a file store (SFTP, FTP, Azure Blob / ADLS, S3, SharePoint) or a mail server.

    Secrets are references only: `keychain:<service>/<name>` or `env:NAME` (or
    `${keychain:...}` inside a connection string or header value). `password` holds the
    kind's secret: a password, account key, SAS token, storage connection string, S3 secret
    key or OAuth client secret. In connections.yaml `type:` may be written for `kind:`.
    """

    model_config = ConfigDict(extra="forbid")

    kind: DataConnectionKind
    description: str | None = None
    # sqlserver: ODBC string; postgres / oracle: optional DSN instead of host / database
    connection: str | None = None
    auth: str = "connection_string"
    user: str | None = None
    password: str | None = None
    timeout: int = 30
    # http / oauth
    base_url: str | None = None
    headers: dict[str, str] = {}
    test_url: str | None = None
    token_url: str | None = Field(None, description="OAuth token endpoint.")
    client_id: str | None = Field(None, description="OAuth client id.")
    scope: str | None = Field(None, description="OAuth scope(s), space-separated.")
    refresh_token: str | None = Field(
        None, description="Secret reference to an OAuth refresh token (auth: refresh_token)."
    )
    # databases, sftp, ftp, smtp
    host: str | None = None
    port: int | None = None
    database: str | None = Field(
        None, description="Database name (postgres, mysql) or service name (oracle)."
    )
    # file stores
    path: str | None = Field(
        None, description="Folder that relative job paths start from (file stores)."
    )
    key_file: str | None = Field(None, description="SFTP private key file (auth: key).")
    passphrase: str | None = Field(None, description="Secret reference for the key passphrase.")
    known_hosts: str | None = Field(
        None, description="SFTP known_hosts file; default: the user's ~/.ssh/known_hosts."
    )
    insecure_host_key: bool = Field(
        False, description="SFTP: accept any host key (unsafe; for test servers only)."
    )
    tls: str | None = Field(
        None,
        description="ftp: 'explicit' for FTPS; smtp: starttls (default), ssl or none.",
    )
    account: str | None = Field(None, description="Azure storage account name.")
    container: str | None = Field(
        None, description="Azure Blob container or ADLS file system; S3 bucket."
    )
    region: str | None = Field(None, description="S3 region.")
    endpoint_url: str | None = Field(None, description="S3-compatible endpoint URL.")
    aws_profile: str | None = Field(None, description="Named AWS profile (s3, auth: profile).")
    site: str | None = Field(
        None, description="SharePoint site, e.g. contoso.sharepoint.com/sites/Finance."
    )
    library: str | None = Field(None, description="SharePoint document library (drive) name.")
    profile: str | None = Field(
        None,
        description="d365 profile whose Microsoft Entra sign-in to use (auth: entra, "
        "sharepoint); default: the job's profile.",
    )
    from_address: str | None = Field(None, description="Sender address (smtp).")
    pacing: Pacing | None = Field(
        None, description="Throttling and retries (the fields the kind uses: PACING_FIELDS)."
    )
    allow_writes: bool = Field(
        False,
        description="Jobs and flows may send or change data through it (off: reads only). "
        "Left out of connections.yaml while off.",
    )

    @field_validator("pacing")
    @classmethod
    def _pacing(cls, v: Pacing | None) -> Pacing | None:
        return _no_empty_pacing(v)

    @model_validator(mode="before")
    @classmethod
    def _type_alias(cls, data: object) -> object:
        if isinstance(data, dict) and "type" in data and "kind" not in data:
            data = {k: v for k, v in data.items() if k != "type"} | {"kind": data["type"]}
        return data

    @model_validator(mode="after")
    def _check(self) -> DataConnection:
        k = self.kind.value
        if k not in ("sqlserver", "http") and self.auth == "connection_string":
            self.auth = DATA_CONNECTION_AUTH[k][0]
        if self.auth not in DATA_CONNECTION_AUTH[k]:
            if k == "http":
                raise ValueError("auth must be none, bearer, basic or api_key_basic")
            allowed = ", ".join(DATA_CONNECTION_AUTH[k])
            raise ValueError(f"auth must be one of {allowed} for a {k} connection")
        if self.kind == DataConnectionKind.SQLSERVER:
            if not self.connection:
                raise ValueError("a sqlserver connection needs a connection string")
            if self.auth == "sql" and not (self.user and self.password):
                raise ValueError("auth: sql needs user and password")
        elif self.kind == DataConnectionKind.HTTP:
            if not self.base_url or not self.base_url.startswith(("https://", "http://")):
                raise ValueError("an http connection needs a base_url starting with https://")
            if self.auth in ("bearer", "basic", "api_key_basic") and not self.password:
                raise ValueError(f"auth: {self.auth} needs a stored secret")
            if self.auth == "basic" and not self.user:
                raise ValueError("auth: basic needs a user")
        else:
            self._check_other(k)
        _check_pacing(self.pacing, k)
        for f in ("password", "passphrase", "refresh_token"):
            v = getattr(self, f)
            if v and not is_secret_ref(v):
                raise ValueError(
                    f"{f} must be a keyring reference (keychain:<service>/<name>) or env:NAME"
                )
        return self

    def _check_other(self, k: str) -> None:
        need: list[str] = []
        if k == "oauth":
            need = ["token_url", "client_id"]
            need.append("password" if self.auth == "client_credentials" else "refresh_token")
        elif k in DATABASE_KINDS:
            if not (self.connection or self.host):
                raise ValueError(f"a {k} connection needs host (or a DSN in `connection`)")
            need = ["user", "password"]
        elif k in ("sftp", "ftp", "smtp"):
            need = ["host"]
            if self.auth == "password":
                need += ["user", "password"]
            elif self.auth == "key":
                need += ["user", "key_file"]
            elif self.auth == "agent":
                need.append("user")
        elif k in ("azure_blob", "adls"):
            if self.auth == "connection_string":
                need = ["password"]
            else:
                need = ["account"] + (["password"] if self.auth in ("account_key", "sas") else [])
        elif k == "s3":
            if self.auth == "keys":
                need = ["user", "password"]
            elif self.auth == "profile":
                need = ["aws_profile"]
        elif k == "sharepoint":
            need = ["site"]
        missing = [f for f in need if not getattr(self, f)]
        if missing:
            raise ValueError(f"a {k} connection (auth: {self.auth}) needs {', '.join(missing)}")
        if k == "oauth" and not str(self.token_url).startswith(("https://", "http://")):
            raise ValueError("token_url must start with https://")

    def port_or_default(self) -> int | None:
        return self.port or DEFAULT_PORTS.get(self.kind.value)


class DataConnectionsFile(BaseModel):
    connections: dict[str, DataConnection] = {}


def data_connections_path() -> Path:
    return home_dir() / "connections.yaml"


def _raw_data_connections(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: {e}") from e
    conns = raw.get("connections") if isinstance(raw, dict) else None
    if conns is None:
        return {}
    if not isinstance(conns, dict):
        raise ConfigError(f"{path}: 'connections' must be a mapping of names to connections")
    return conns


def skipped_data_connections(path: Path | None = None) -> dict[str, str]:
    """Connections in the file this version can't read (for example one made by a newer
    version), with the reason; they are left out of `load_data_connections` and kept as
    they are when the file is saved."""
    path = path or data_connections_path()
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for name, entry in _raw_data_connections(path).items():
        try:
            DataConnection.model_validate(entry)
        except ValueError as e:
            errors = getattr(e, "errors", None)
            out[str(name)] = (errors()[0].get("msg") if callable(errors) else None) or str(e)
    return out


def load_data_connections(path: Path | None = None) -> dict[str, DataConnection]:
    """The readable connections; one this version can't read is skipped
    (`skipped_data_connections`), so the others keep working."""
    path = path or data_connections_path()
    if not path.exists():
        return {}
    out: dict[str, DataConnection] = {}
    for name, entry in _raw_data_connections(path).items():
        try:
            out[str(name)] = DataConnection.model_validate(entry)
        except ValueError:
            continue
    return out


def save_data_connections(conns: dict[str, DataConnection], path: Path | None = None) -> None:
    """Write `conns`; entries this version can't read stay in the file unchanged."""
    path = path or data_connections_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    kept: dict[str, Any] = {}
    if path.exists():
        skipped = skipped_data_connections(path)
        kept = {
            n: e for n, e in _raw_data_connections(path).items() if n in skipped and n not in conns
        }
    data = {
        "connections": {
            n: c.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
            | {"kind": c.kind.value}
            for n, c in conns.items()
        }
        | kept
    }
    atomic_write_text(path, yaml.safe_dump(data, sort_keys=False))


def get_data_connection(name: str) -> DataConnection:
    """The named data connection from connections.yaml (ConfigError when missing)."""
    conns = load_data_connections()
    if name not in conns:
        raise ConfigError(f"No data connection named '{name}' (see the Connections page).")
    return conns[name]


MCP_GROUPS = ("read", "control", "writes", "authoring")
MCP_SERVER_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MCP_HTTP_PORT = 8766
MCP_TOKEN_REF = "keychain:d365tool/mcp-http-token"


class McpGroups(BaseModel):
    """Tool groups an environment exposes to MCP clients (all off by default)."""

    model_config = ConfigDict(extra="forbid")

    read: bool = False
    control: bool = False
    writes: bool = False
    authoring: bool = False


class McpEnvironment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    groups: McpGroups = Field(default_factory=McpGroups)


class McpSettings(BaseModel):
    """MCP access (mcp.yaml). Everything is off until switched on in the app."""

    model_config = ConfigDict(extra="forbid")

    active: bool = False
    environments: dict[str, McpEnvironment] = {}
    # execute_plan waits for an approval in the app instead of writing at once.
    require_approval: bool = False
    plan_ttl_minutes: int = Field(15, ge=1, le=240)
    plan_row_cap: int = Field(1000, ge=1, le=100_000)
    retention_days: int = Field(30, ge=1, le=3650)
    # Key of the server in client configuration snippets.
    server_name: str = "d365"
    # `d365 mcp --transport http` refuses to start while this is off.
    http_access: bool = False

    @field_validator("server_name")
    @classmethod
    def _server_name(cls, v: str) -> str:
        if not MCP_SERVER_NAME_RE.fullmatch(v):
            raise ValueError("Server name may only contain letters, digits, '-' and '_'.")
        return v

    def env(self, name: str) -> McpEnvironment:
        return self.environments.get(name) or McpEnvironment()


def mcp_settings_path() -> Path:
    return home_dir() / "mcp.yaml"


def load_mcp_settings(path: Path | None = None) -> McpSettings:
    path = path or mcp_settings_path()
    if not path.exists():
        return McpSettings()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return McpSettings.model_validate(raw)
    except (yaml.YAMLError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e


def save_mcp_settings(settings: McpSettings, path: Path | None = None) -> None:
    path = path or mcp_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False))
