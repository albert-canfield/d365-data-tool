"""YAML job definition: sources, SQL steps and destinations in one file.

A job reads named `sources`, transforms them with SQL `steps` run in SQLite, and writes
`destinations` (Dataverse entities or files). Sources, steps and named destinations share
one table namespace: a step's SQL can read any of them, and a destination with a `name`
exposes its written rows as a table (input columns plus the `output` columns) and, when
errors are redirected, its failed rows as `<name>_errors` (input columns plus `ErrorCode`,
`ErrorColumn` and `ErrorMessage`). The runner orders work by these references, so
`execution_order()` is the contract it follows.

Step SQL may call the SSIS-compatible helpers in `d365tool.jobs.sqlfuncs` and bind job
`vars` as named parameters (`:name`). A step may instead be a `transform` (compiled to
SQL, see `d365tool.jobs.transforms`) or a Python `script`. Multi-output transforms
(conditional split, lookup) also make `<step>__<output>` tables, which `from:` and
transform inputs may write as `<step>.<output>`.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

import sqlglot
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_validator,
    model_validator,
)
from sqlglot import exp

from d365tool.connectors.bc.jobspec import (
    EXPAND_MODES,
    IF_MATCH,
    ISOLATION,
    BcContent,
    BcInvoke,
    BcLines,
    BcParent,
    ExpandSpec,
)
from d365tool.jobs.guards import Guard, guards_field
from d365tool.jobs.transforms import (
    Name,
    ScriptStep,
    Transform,
    not_bool,
    table_ref,
    transform_inputs,
    transform_outputs,
)
from d365tool.write.spec import (
    MAX_BATCH_SIZE,
    MAX_CONCURRENCY,
    ActionParams,
    Bypass,
    check_action_params,
)

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ERRORS_SUFFIX = "_errors"
ERROR_COLUMNS = ("ErrorCode", "ErrorColumn", "ErrorMessage")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


def _check_name(v: str | None) -> str | None:
    if v is not None and not NAME_RE.match(v):
        raise ValueError(f"'{v}' is not a valid name (letters, digits, underscore)")
    return v


# Sources


ColumnType = Literal["text", "integer", "real", "decimal", "boolean", "date", "datetime"]


_YAML11_BOOLS = {"yes": True, "no": False, "on": True, "off": False}


class BoolWord(str):
    """An unquoted yes / no / on / off in a job file: text where a name is expected, a
    boolean where a value is (as YAML 1.1 read it)."""


def yaml11_bool(v: Any) -> Any:
    """Unquoted yes / no / on / off as booleans in values (vars, constants), as job files
    have always read them; quoted text stays text."""
    if isinstance(v, BoolWord) and v.lower() in _YAML11_BOOLS:
        return _YAML11_BOOLS[v.lower()]
    return v


def _one_location(path: str | None, files: str | None, kind: str) -> None:
    if bool(path) == bool(files):
        raise ValueError(f"a {kind} source needs exactly one of path or files")


Compression = Literal["none", "zip", "gzip"]


def _connection_field() -> Any:
    return Field(
        None,
        description="Named file-store data connection (sftp, ftp, azure_blob, adls, s3, "
        "sharepoint) from connections.yaml; `path` / `files` are then relative to it. A path "
        "may instead be a URL: sftp://, ftp://, ftps://, azure://container/..., "
        "abfss://fs@account.dfs.core.windows.net/..., s3://bucket/..., sharepoint://...",
    )


def _compression_field() -> Any:
    return Field(
        None,
        description="zip or gzip archive (none: plain). Empty: by extension (.zip, .gz).",
    )


def _member_field() -> Any:
    return Field(
        None,
        description="File (or glob) inside a zip archive to read. Empty: the archive's only file.",
    )


CHECK_TYPES = (
    "row_count",
    "not_null",
    "unique",
    "accepted_values",
    "references",
    "expression",
    "sql",
    "freshness",
)
_AGE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")
_AGE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_age(text: str) -> float:
    """Seconds in an age like '30m', '12h', '2d' or '1w'."""
    m = _AGE_RE.match(text or "")
    if not m:
        raise ValueError(f"max_age '{text}' is not like 30m, 12h, 2d or 1w")
    return float(m.group(1)) * _AGE_UNITS[m.group(2)]


class Check(_Model):
    """A data-quality assertion on a table, run as soon as the table is made.

    An `error` check that fails stops the run before any later node, so checks on the
    tables a destination reads always run before it writes (a dry run reports them and
    carries on). A `warn` check only reports. `sample` saves up to that many failing rows
    to `checks/<table>.<check>.csv` in the run folder.

    Types: `row_count` (min / max), `not_null` (columns; empty text counts as null),
    `unique` (columns, together), `accepted_values` (column, values; compared as text),
    `references` (column must exist in `to`: 'table.column'), `expression` (a job-language
    boolean that must hold on every row), `sql` (a query that must return no rows),
    `freshness` (newest value of a date column no older than `max_age`).
    """

    type: Literal[
        "row_count",
        "not_null",
        "unique",
        "accepted_values",
        "references",
        "expression",
        "sql",
        "freshness",
    ]
    name: str | None = Field(None, description="Label in events and the report.")
    severity: Literal["error", "warn"] = "error"
    table: str | None = Field(
        None, description="Job-level checks: the table checked (sql checks may omit it)."
    )
    min: int | None = Field(None, ge=0)
    max: int | None = Field(None, ge=0)
    columns: list[str] = Field(default_factory=list)
    column: str | None = None
    values: list[Any] = Field(default_factory=list)
    to: str | None = Field(None, description="references: 'table.column' that must hold it.")
    expression: str | None = None
    sql: str | None = None
    max_age: str | None = Field(None, description="freshness: 30m, 12h, 2d, 1w.")
    sample: int = Field(0, ge=0, le=100000, description="Failing rows to save.")
    description: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> Check:
        t = self.type
        need: dict[str, Any] = {
            "not_null": self.columns,
            "unique": self.columns,
            "accepted_values": self.column and self.values,
            "references": self.column and self.to,
            "expression": self.expression,
            "sql": self.sql,
            "freshness": self.column and self.max_age,
        }
        if t == "row_count" and self.min is None and self.max is None:
            raise ValueError("a row_count check needs min and/or max")
        if t in need and not need[t]:
            what = {
                "not_null": "columns",
                "unique": "columns",
                "accepted_values": "column and values",
                "references": "column and to",
                "expression": "expression",
                "sql": "sql",
                "freshness": "column and max_age",
            }[t]
            raise ValueError(f"a {t} check needs {what}")
        if t == "references" and self.to and "." not in self.to:
            raise ValueError("references: `to` must be 'table.column'")
        if self.max_age:
            parse_age(self.max_age)
        return self

    @property
    def label(self) -> str:
        if self.name:
            return self.name
        what = self.column or ",".join(self.columns)
        return f"{self.type}({what})" if what else self.type


def _checks_field() -> Any:
    return Field(
        default_factory=list,
        description="Data-quality checks on this table (see Check); error checks stop the run.",
    )


def _expect_unused_field() -> Any:
    return Field(
        False,
        description="Not every row is meant to reach a destination (a lookup or reference "
        "table, e.g. a full product list or a rules file): the run doesn't flag its rows "
        "that reach no output (see the job's `unused_rows`).",
    )


class CsvSource(_Model):
    type: Literal["csv"]
    path: str | None = Field(None, description="The file to read.")
    files: str | None = Field(
        None,
        description="Glob of files to read into one table (e.g. 'in/*.csv'); adds a `_file` "
        "column with each row's file name.",
    )
    description: str | None = None
    delimiter: str = ","
    header: bool = True
    quote: str | None = '"'
    encoding: str = "utf-8"
    skip_rows: int = Field(0, ge=0)
    empty_as_null: bool = False
    # Strip leading and trailing spaces from every value (SSIS "trim padding").
    trim: bool = False
    skip_empty_rows: bool = True
    # Expected column names, for validation and documentation; empty: whatever the file has.
    columns: list[str] = Field(default_factory=list)
    types: dict[str, ColumnType] = Field(
        default_factory=dict,
        description="Column -> type to read it as (text, integer, real, decimal, boolean, "
        "date, datetime); other columns stay text. Empty values become NULL; a value that "
        "doesn't convert fails the source with its row number.",
    )
    infer_types: bool = Field(
        False,
        description="Read columns whose every value is a plain number as numbers. A value "
        "with a leading zero (007) or any other text keeps the column as text.",
    )

    connection: str | None = _connection_field()
    compression: Compression | None = _compression_field()
    member: str | None = _member_field()
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _where(self) -> CsvSource:
        _one_location(self.path, self.files, "csv")
        return self


class XlsxSource(_Model):
    type: Literal["xlsx"]
    path: str | None = Field(None, description="The workbook to read.")
    files: str | None = Field(
        None,
        description="Glob of workbooks to read into one table; adds a `_file` column.",
    )
    description: str | None = None
    sheet: str | int | None = Field(
        None, description="Sheet name, or its position (1 = first). Empty: the first sheet."
    )
    header_row: int = Field(1, ge=1)
    columns: list[str] = Field(default_factory=list)
    types: dict[str, ColumnType] = Field(
        default_factory=dict,
        description="Column -> type to read it as (text, integer, real, decimal, boolean, "
        "date, datetime); other columns stay text. Empty values become NULL; a value that "
        "doesn't convert fails the source with its row number.",
    )
    infer_types: bool = Field(
        False,
        description="Read columns whose every value is a plain number as numbers. A value "
        "with a leading zero (007) or any other text keeps the column as text.",
    )

    connection: str | None = _connection_field()
    compression: Compression | None = _compression_field()
    member: str | None = _member_field()
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _where(self) -> XlsxSource:
        _one_location(self.path, self.files, "xlsx")
        return self


class ParquetSource(_Model):
    """A Parquet file (needs the optional `parquet` extra)."""

    type: Literal["parquet"]
    path: str | None = Field(None, description="The file to read.")
    files: str | None = Field(
        None, description="Glob of files to read into one table; adds a `_file` column."
    )
    description: str | None = None
    columns: list[str] = Field(
        default_factory=list, description="Columns to read; empty: every column."
    )

    connection: str | None = _connection_field()
    compression: Compression | None = _compression_field()
    member: str | None = _member_field()
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _where(self) -> ParquetSource:
        _one_location(self.path, self.files, "parquet")
        return self


class JsonSource(_Model):
    """A JSON document or a JSON Lines file."""

    type: Literal["json"]
    path: str | None = Field(None, description="The file to read.")
    files: str | None = Field(
        None, description="Glob of files to read into one table; adds a `_file` column."
    )
    description: str | None = None
    lines: bool | None = Field(
        None, description="JSON Lines (one object per line). Empty: by extension (.jsonl, .ndjson)."
    )
    records: str | None = Field(
        None,
        description="Dotted path to the list of records, e.g. 'data.items'. Empty: the "
        "document itself (a list, or one object).",
    )
    flatten: bool = Field(True, description="Turn nested objects into columns (a.b -> a_b).")
    separator: str = Field("_", description="Joins nested names when flattening.")
    max_depth: int | None = Field(
        None, ge=0, description="Flatten at most this many levels; deeper values stay JSON."
    )
    encoding: str = "utf-8"
    columns: list[str] = Field(
        default_factory=list, description="Columns to keep; empty: every key seen."
    )

    connection: str | None = _connection_field()
    compression: Compression | None = _compression_field()
    member: str | None = _member_field()
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _where(self) -> JsonSource:
        _one_location(self.path, self.files, "json")
        return self


class XmlSource(_Model):
    """Records from an XML file: each `records` element becomes a row, its attributes and
    child elements' text become columns (nested children joined with `separator`). DTD
    entity declarations are refused."""

    type: Literal["xml"]
    path: str | None = Field(None, description="The file to read.")
    files: str | None = Field(
        None, description="Glob of files to read into one table; adds a `_file` column."
    )
    description: str | None = None
    records: str | None = Field(
        None,
        description="Path to the record elements, e.g. 'Orders/Order' or './/Order' "
        "(prefixes from `namespaces`). Empty: the root's children.",
    )
    namespaces: dict[str, str] = Field(
        default_factory=dict,
        description="Prefix -> namespace URI for `records`, e.g. {c: 'urn:contoso:orders'}.",
    )
    separator: str = Field("_", description="Joins nested element names (Address_City).")
    encoding: str | None = Field(None, description="Override the document's own encoding.")
    columns: list[str] = Field(
        default_factory=list, description="Columns to keep; empty: every one seen."
    )
    connection: str | None = _connection_field()
    compression: Compression | None = _compression_field()
    member: str | None = _member_field()
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _where(self) -> XmlSource:
        _one_location(self.path, self.files, "xml")
        return self


class HttpAuth(_Model):
    """How an HTTP source or destination authenticates (beyond static headers).
    OAuth tokens are fetched once per run and reused until they expire."""

    type: Literal["oauth_client_credentials", "oauth_refresh", "api_key", "basic", "bearer"] = (
        Field(description="oauth_client_credentials, oauth_refresh, api_key, basic or bearer.")
    )
    token_url: str | None = Field(None, description="OAuth token endpoint (oauth_*).")
    client_id: str | None = Field(None, description="OAuth client id (oauth_*).")
    secret_ref: str | None = Field(
        None,
        description="Secret reference (keychain:<service>/<name> or env:NAME): the client "
        "secret (oauth_*), API key, password (basic) or token (bearer).",
    )
    refresh_token_ref: str | None = Field(
        None, description="Secret reference to the refresh token (oauth_refresh)."
    )
    scope: str | None = Field(None, description="OAuth scope(s), space-separated.")
    params: dict[str, str] = Field(
        default_factory=dict, description="Extra token request fields, e.g. {audience: ...}."
    )
    client_auth: Literal["body", "basic"] = Field(
        "body", description="Send the client credentials in the form body or as basic auth."
    )
    header: str = Field("X-API-Key", description="Header that carries the API key (api_key).")
    query: str | None = Field(
        None, description="Send the API key as this query parameter instead of a header."
    )
    user: str | None = Field(None, description="User name (basic).")

    @model_validator(mode="after")
    def _shape(self) -> HttpAuth:
        need: list[str] = []
        if self.type.startswith("oauth_"):
            need = ["token_url", "client_id"]
            need.append(
                "secret_ref" if self.type == "oauth_client_credentials" else "refresh_token_ref"
            )
        elif self.type == "basic":
            need = ["user", "secret_ref"]
        else:
            need = ["secret_ref"]
        missing = [f for f in need if not getattr(self, f)]
        if missing:
            raise ValueError(f"auth {self.type} needs {', '.join(missing)}")
        for f in ("secret_ref", "refresh_token_ref"):
            v = getattr(self, f)
            if v and not v.startswith(("keychain:", "env:")):
                raise ValueError(f"{f} must be keychain:<service>/<name> or env:NAME")
        return self


class Pagination(_Model):
    """How an HTTP source asks for the next page."""

    kind: Literal["next_link", "page", "offset"] = Field(
        description="next_link: the response holds the next URL; page: a page-number "
        "parameter; offset: a record-offset parameter."
    )
    next_link: str | None = Field(
        None,
        description="Dotted path to the next URL in the response (next_link), e.g. 'links.next'.",
    )
    param: str | None = Field(None, description="Query parameter for the page number or offset.")
    start: int = Field(1, description="First page number (page) or offset (offset).")
    size: int | None = Field(None, ge=1, description="Records per page.")
    size_param: str | None = Field(None, description="Query parameter that carries `size`.")
    max_pages: int = Field(1000, ge=1, description="Stop after this many pages.")

    @model_validator(mode="after")
    def _shape(self) -> Pagination:
        if self.kind == "next_link" and not self.next_link:
            raise ValueError("pagination next_link needs `next_link` (a path in the response)")
        if self.kind in ("page", "offset") and not self.param:
            raise ValueError(f"pagination {self.kind} needs `param`")
        if self.kind == "offset" and not self.size:
            raise ValueError("pagination offset needs `size`")
        return self


class HttpSource(_Model):
    """Records from a JSON web API. Header values may hold `${keychain:service/name}`."""

    type: Literal["http"]
    url: str = Field(description="Request URL.")
    connection: str | None = Field(None, description="Named data connection from connections.yaml")
    auth: HttpAuth | None = Field(
        None, description="OAuth client credentials / refresh token, API key, basic or bearer."
    )
    method: Literal["GET", "POST"] = "GET"
    description: str | None = None
    headers: dict[str, str] = Field(
        default_factory=dict,
        description="Request headers; secrets as `${keychain:service/name}` references.",
    )
    params: dict[str, str | int | float | bool] = Field(
        default_factory=dict, description="Query parameters."
    )
    body: Any = Field(None, description="JSON body (POST).")
    records: str | None = Field(
        None, description="Dotted path to the list of records, e.g. 'data.items'."
    )
    pagination: Pagination | None = None
    flatten: bool = Field(True, description="Turn nested objects into columns (a.b -> a_b).")
    separator: str = "_"
    max_depth: int | None = Field(None, ge=0)
    retries: int = Field(3, ge=0, le=10, description="Retries on 429, 5xx and network errors.")
    timeout: float = Field(60.0, gt=0, description="Seconds per request.")
    columns: list[str] = Field(
        default_factory=list, description="Columns to keep; empty: every key seen."
    )
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()


class DataverseChangesSource(_Model):
    """Incremental read with Dataverse change tracking.

    The first run reads every record and stores a delta token; later runs read only the
    records created or updated since, and the deleted ids land in `<source>__deleted`.
    The token is saved only when the whole job succeeds (never in a dry run).
    """

    type: Literal["dataverse_changes"]
    description: str | None = None
    profile: str | None = Field(None, description="Read from this profile instead of the job's.")
    entity: str = Field(description="Entity logical name; it must have change tracking enabled.")
    columns: list[str] = Field(
        default_factory=list,
        description="Attributes to read (lookups give their GUID); empty: every attribute.",
    )
    on_expired: Literal["full", "error"] = Field(
        "full",
        description="The stored token has expired: read everything again (full) or fail.",
    )
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()


AUDIT_OPERATIONS = {"create": 1, "update": 2, "delete": 3, "access": 4, "upsert": 5}


class DataverseAuditSource(_Model):
    """Audit history of one entity, one row per changed attribute (old and new value)."""

    type: Literal["dataverse_audit"]
    description: str | None = None
    profile: str | None = Field(None, description="Read from this profile instead of the job's.")
    entity: str = Field(description="Entity logical name whose audit history to read.")
    since: str | None = Field(
        None, description="From this date/time (ISO 8601) or a job var (':name'), inclusive."
    )
    until: str | None = Field(
        None, description="Up to this date/time (ISO 8601) or a job var (':name'), exclusive."
    )
    operations: list[Literal["create", "update", "delete", "access", "upsert"]] = Field(
        default_factory=list, description="Only these operations; empty: all."
    )
    attributes: list[str] = Field(
        default_factory=list, description="Only changes to these attributes; empty: all."
    )
    details: bool = Field(
        True, description="Expand each audit record's changed attributes (one request each)."
    )
    concurrency: int = Field(4, ge=1, le=16, description="Parallel detail requests.")
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()


METADATA_KINDS = ("entities", "attributes", "optionsets", "relationships", "keys")


class DataverseMetadataSource(_Model):
    """Entity metadata as a table, for documentation jobs and comparisons."""

    type: Literal["dataverse_metadata"]
    description: str | None = None
    profile: str | None = Field(None, description="Read from this profile instead of the job's.")
    kind: Literal["entities", "attributes", "optionsets", "relationships", "keys"] = Field(
        description="What to list: one row per entity, attribute, option, relationship or key."
    )
    entities: list[str] = Field(
        default_factory=list,
        description="Entities to describe; empty: every entity (kind: entities only).",
    )
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _needs_entities(self) -> DataverseMetadataSource:
        if self.kind != "entities" and not self.entities:
            raise ValueError(f"kind: {self.kind} needs `entities`")
        return self


class DataverseFilesSource(_Model):
    """Download file and image columns (or note attachments) to a file location; one row per
    file with the record id, column, name, size, MIME type and where it was saved. A dry run
    lists the files without downloading them."""

    type: Literal["dataverse_files"]
    description: str | None = None
    profile: str | None = Field(None, description="Read from this profile instead of the job's.")
    entity: str = Field(description="Entity with the file or image columns (annotation: notes).")
    columns: list[str] = Field(
        default_factory=list,
        description="File or image columns to download; empty: all of them (notes: documentbody).",
    )
    filter: str | None = Field(None, description="OData $filter choosing the records.")
    fetchxml: str | None = Field(
        None, description="FetchXML choosing the records instead of filter."
    )
    top: int | None = Field(None, ge=1, description="Download for at most this many records.")
    target: str = Field(description="Folder to save into: a local path or a storage URL.")
    connection: str | None = Field(
        None, description="Named storage connection the target is relative to."
    )
    path_template: str = Field(
        "{entity}/{id}/{column}/{file_name}",
        description="Path of each file under the target; {entity} {id} {column} {file_name}.",
    )
    overwrite: bool = Field(True, description="Replace files that already exist at the target.")
    concurrency: int = Field(4, ge=1, le=16, description="Files downloaded in parallel.")
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @model_validator(mode="after")
    def _one_query(self) -> DataverseFilesSource:
        if self.filter and self.fetchxml:
            raise ValueError("set filter or fetchxml, not both")
        return self


class SqlConnection(_Model):
    """Fields shared by SQL Server / Azure SQL sources and destinations."""

    connection: str = Field(
        description="ODBC connection string, e.g. 'Driver={ODBC Driver 18 for SQL Server};"
        "Server=tcp:contoso.database.windows.net;Database=sales'. Secrets as "
        "`${keychain:service/name}`."
    )
    auth: Literal["connection_string", "sql", "entra"] = Field(
        "connection_string",
        description="connection_string: as written; sql: add `user` and `password`; entra: "
        "a Microsoft Entra token from the job profile's sign-in.",
    )
    user: str | None = Field(None, description="SQL login (auth: sql).")
    password: str | None = Field(
        None,
        description="Keyring reference for the password, e.g. keychain:d365tool/sql (auth: sql).",
    )
    timeout: int = Field(30, ge=1, description="Login timeout in seconds.")

    @model_validator(mode="after")
    def _auth(self) -> SqlConnection:
        if self.auth == "sql" and not (self.user and self.password):
            raise ValueError("auth: sql needs user and password (a keyring reference)")
        if self.password and not self.password.startswith("keychain:"):
            raise ValueError("password must be a keyring reference (keychain:<service>/<name>)")
        return self


class SqlServerSource(SqlConnection):
    type: Literal["sqlserver"]
    description: str | None = None
    query: str = Field(description="SELECT to run; `?` placeholders take `params` in order.")
    params: list[str | int | float | bool | None] = Field(
        default_factory=list, description="Values for `?` placeholders; ':name' reads a job var."
    )
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()


DB_TYPES = ("postgres", "mysql", "oracle")


class DbConnection(_Model):
    """Fields shared by PostgreSQL, MySQL / MariaDB and Oracle sources and destinations."""

    connection: str | None = Field(
        None,
        description="Named data connection of the same type (connections.yaml), or a DSN: "
        "'postgresql://contoso-db/sales' (postgres) or 'contoso-db:1521/SALES' (oracle). "
        "Secrets as `${keychain:service/name}`.",
    )
    host: str | None = Field(None, description="Server name.")
    port: int | None = Field(None, description="Port; empty: the type's default.")
    database: str | None = Field(
        None, description="Database (postgres, mysql) or service name (oracle)."
    )
    user: str | None = Field(None, description="Login.")
    password: str | None = Field(
        None,
        description="Secret reference for the password (keychain:<service>/<name> or env:NAME).",
    )
    timeout: int = Field(30, ge=1, description="Connect timeout in seconds.")

    @model_validator(mode="after")
    def _where(self) -> DbConnection:
        if not (self.connection or self.host):
            raise ValueError("needs `connection` (a named connection or DSN) or `host`")
        if self.password and not self.password.startswith(("keychain:", "env:")):
            raise ValueError("password must be keychain:<service>/<name> or env:NAME")
        return self


class DbSource(DbConnection):
    """Rows from a SELECT on PostgreSQL, MySQL / MariaDB or Oracle."""

    type: Literal["postgres", "mysql", "oracle"]
    description: str | None = None
    query: str = Field(
        description="SELECT to run. Placeholders in the driver's style: %s (postgres, mysql) "
        "or :1, :2 (oracle), filled from `params` in order."
    )
    params: list[str | int | float | bool | None] = Field(
        default_factory=list, description="Placeholder values; ':name' reads a job var."
    )
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()


class KeyFilter(_Model):
    """Fetch only records whose `attribute` is among the distinct values of `from`.`column`.

    The runner sends the values in batches (`in` conditions); this is how a per-row
    lookup (KingswaySoft partial cache) becomes one set-based query.
    """

    attribute: str
    from_: str = Field(alias="from")
    column: str
    # Values per request (`in` condition size); keeps the FetchXML URL short.
    batch_size: int = Field(200, ge=1, le=2000)


class DataverseSource(_Model):
    type: Literal["dataverse"]
    description: str | None = None
    profile: str | None = Field(None, description="Read from this profile instead of the job's.")
    sql: str | None = None
    fetchxml: str | None = None
    key_filter: KeyFilter | None = None
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _one_query(self) -> DataverseSource:
        if bool(self.sql) == bool(self.fetchxml):
            raise ValueError("a dataverse source needs exactly one of sql or fetchxml")
        return self


class ODataSource(_Model):
    """Read a Finance & Operations data entity (type: fo) or a Business Central API entity
    (type: bc): an entity set with OData options, or a SQL SELECT over entity sets."""

    type: Literal["fo", "bc"]
    description: str | None = None
    profile: str | None = Field(
        None, description="An fo / bc profile; defaults to the job's profile."
    )
    entity: str | None = Field(None, description="Entity set, e.g. CustomersV3 or customers.")
    select: list[str] = Field(default_factory=list, description="Fields ($select).")
    filter: str | None = Field(None, description="OData $filter expression.")
    orderby: str | None = Field(None, description="OData $orderby.")
    top: int | None = Field(None, ge=0)
    sql: str | None = Field(None, description="SELECT over entity sets instead of `entity`.")
    service: str | None = Field(
        None, description="bc: a published page / query (OData V4 web service) instead of entity."
    )
    expand: ExpandSpec = Field(
        default_factory=dict,
        description="Navigations to $expand (name, or name: [fields]); collections become "
        "child tables <source>__<nav>.",
    )
    expand_mode: EXPAND_MODES = "table"
    read_scale_out: bool = Field(
        True, description="bc: read from the read-only replica (Data-Access-Intent: ReadOnly)."
    )
    columns: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()
    expect_unused: bool = _expect_unused_field()

    @model_validator(mode="after")
    def _one_query(self) -> ODataSource:
        if self.type != "bc" and (self.service or not self.read_scale_out):
            raise ValueError("service / read_scale_out apply to bc sources only")
        if sum(map(bool, (self.sql, self.entity, self.service))) != 1:
            what = "entity, service or sql" if self.type == "bc" else "entity or sql"
            raise ValueError(f"a {self.type} source needs exactly one of {what}")
        if self.sql and self.expand:
            raise ValueError("expand goes with entity or service, not sql")
        if self.sql and (self.select or self.filter or self.orderby or self.top is not None):
            raise ValueError("select / filter / orderby / top go with entity, not sql")
        return self


Source = Annotated[
    CsvSource
    | XlsxSource
    | ParquetSource
    | JsonSource
    | XmlSource
    | HttpSource
    | SqlServerSource
    | DbSource
    | DataverseSource
    | DataverseChangesSource
    | DataverseAuditSource
    | DataverseMetadataSource
    | DataverseFilesSource
    | ODataSource,
    Field(discriminator="type"),
]
DATAVERSE_SOURCES = (
    DataverseSource,
    DataverseChangesSource,
    DataverseAuditSource,
    DataverseMetadataSource,
    DataverseFilesSource,
)
DELETED_SUFFIX = "__deleted"
DELETED_COLUMNS = ("id", "reason")


# Steps


class Step(_Model):
    """One table made from others: SQL, a transform (form-shaped, compiled to SQL) or a
    Python script. Exactly one of `sql`, `transform`, `script`."""

    name: Name = Field(description="Table name the step makes.")
    sql: str | None = Field(None, description="SELECT that makes the table (SQLite).")
    transform: Transform | None = Field(
        None, description="A transform (derived column, split, lookup, ...) compiled to SQL."
    )
    script: ScriptStep | None = Field(
        None,
        description="Python, C# or VB.NET code run over the input rows (trusted local code).",
    )
    description: str | None = None
    todo: list[str] = Field(default_factory=list)
    checks: list[Check] = _checks_field()

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _one(self) -> Step:
        given = [k for k in ("sql", "transform", "script") if getattr(self, k) is not None]
        if len(given) != 1:
            raise ValueError(
                "a step needs exactly one of sql, transform, script "
                f"(got {', '.join(given) or 'none'})"
            )
        return self

    @property
    def kind(self) -> str:
        """'sql', 'script', or the transform type."""
        if self.transform is not None:
            return self.transform.type
        return "script" if self.script is not None else "sql"

    def reads(self) -> set[str]:
        """Lower-cased names of the tables the step reads (raises ParseError for bad SQL)."""
        if self.transform is not None:
            return {t.lower() for t in transform_inputs(self.transform)}
        if self.script is not None:
            return {table_ref(t).lower() for t in self.script.inputs}
        return sql_tables(self.sql or "")

    def vars_used(self) -> set[str]:
        """Lower-cased job var names the step reads (`:name` in SQL, `@name` in expressions)."""
        if self.sql is not None:
            return {v.lower() for v in re.findall(r"(?<![:\w]):([A-Za-z_]\w*)", self.sql)}
        if self.transform is not None:
            text = self.transform.model_dump_json()
            return {v.lower() for v in re.findall(r"@\[?(?:\$?\w+::)?([A-Za-z_]\w*)", text)}
        return set()

    def outputs(self) -> list[str]:
        """Tables the step makes: its own, then `<name>__<output>` ones."""
        extra = transform_outputs(self.name, self.transform) if self.transform else []
        if self.script is not None and self.script.extra_outputs:
            extra = [t for o, t in self.script.output_tables(self.name).items() if o is not None]
        return [self.name, *extra]


# Destinations


class LookupRef(_Model):
    """Text lookup: find the record of `entity` whose `by` attributes equal the `value`
    columns, and write its GUID."""

    entity: str = Field(description="Entity to search (the lookup target).")
    by: str | list[str] = Field(description="Attribute(s) of that entity to match on.")
    value: str | list[str] = Field(description="Input column(s) with the values, in `by` order.")
    case_sensitive: bool = Field(False, description="Match text with exact case.")
    ignore_diacritics: bool = Field(False, description="Treat 'e' and 'é' as equal.")
    on_missing: Literal["error", "null", "skip_row"] | None = Field(
        None, description="No match: fail the row (default), clear the lookup, or skip the row."
    )
    on_multiple: Literal["error", "first", "skip_row"] = Field(
        "error", description="Several matches: fail the row, take the first, or skip the row."
    )


class OptionSetRef(_Model):
    from_label: str = Field(description="Input column with the choice label (or value).")
    on_unknown: Literal["error", "null", "skip_row", "create"] = Field(
        "error",
        description="Label not in the option set: fail the row, clear the value, skip the row, "
        "or add the option.",
    )
    allow_global: bool = Field(
        False, description="Let on_unknown: create add options to a global option set."
    )


class ColumnMap(_Model):
    """One attribute's value: a source column, a constant, an expression, a lookup or a label."""

    column: str | None = None
    value: Annotated[str | int | float | bool | None, BeforeValidator(lambda v: yaml11_bool(v))] = (
        None
    )
    expression: str | None = None
    lookup: LookupRef | None = None
    optionset: OptionSetRef | None = None
    on_missing: Literal["error", "null", "skip_row"] | None = None
    # Target entity of a polymorphic lookup (customer, owner, regarding).
    target: str | None = None
    target_from: str | None = Field(
        None,
        description="Input column holding the lookup's target entity per row (owner type, "
        "customer type), e.g. 'systemuser' or 'team'.",
    )
    content: Literal["path", "base64"] | None = Field(
        None,
        description="File, image and note-attachment columns: the value is a file path or "
        "base64 data.",
    )
    file_name_from: str | None = Field(
        None, description="Input column with the file name (for base64 content)."
    )
    party_mode: Literal["replace", "append"] = Field(
        "replace",
        description="Party lists on update: replace this list's parties, or add to them.",
    )
    changed_from: str | None = Field(
        None,
        description="Input column saying whether this field changed (true/false); when false "
        "the field is left out of the row's write, so a source can send sparse updates.",
    )

    @model_validator(mode="after")
    def _one(self) -> ColumnMap:
        given = [
            k
            for k in ("column", "value", "expression", "lookup", "optionset")
            if getattr(self, k) is not None
        ]
        if len(given) != 1:
            raise ValueError(
                "a column mapping needs exactly one of column, value, expression, lookup, "
                f"optionset (got {', '.join(given) or 'none'})"
            )
        if self.on_missing and not self.lookup:
            raise ValueError("on_missing only applies to lookup")
        if self.target and self.target_from:
            raise ValueError("set target or target_from, not both")
        if self.lookup and (self.target or self.target_from):
            raise ValueError("a lookup's target is its entity; drop target / target_from")
        return self


class Match(_Model):
    """How rows find existing records. Set at most one of primary_key, alternate_key, fields,
    duplicate_rule."""

    primary_key: str | None = None
    alternate_key: str | list[str] | None = None
    # Schema name of the alternate key, when the entity has more than one.
    key_name: str | None = None
    fields: str | list[str] | None = None
    duplicate_rule: str | None = Field(
        None,
        description="Name or id of a duplicate detection rule whose conditions find the records.",
    )
    on_multiple: Literal["error", "update_all", "update_one", "ignore"] | None = Field(
        None,
        description="Several records match the fields: fail the row (default), write all, "
        "write the first, or skip the row.",
    )
    on_duplicate_input: Literal["error", "first", "last"] = Field(
        "error",
        description="Several input rows address one record: reject the later rows, keep the "
        "first, or keep the last.",
    )
    on_none: Literal["error", "skip", "create"] | None = Field(
        None,
        description="No record matches: fail the row, skip it, or create it. Empty: the "
        "action's default.",
    )

    @model_validator(mode="after")
    def _one(self) -> Match:
        given = [
            x for x in (self.primary_key, self.alternate_key, self.fields, self.duplicate_rule) if x
        ]
        if len(given) > 1:
            raise ValueError(
                "match: set only one of primary_key, alternate_key, fields, duplicate_rule"
            )
        return self


class Options(_Model):
    batch_size: int = Field(100, ge=1, le=MAX_BATCH_SIZE)
    concurrency: Literal["auto"] | int = "auto"
    ignore_unchanged: bool = False
    ignore_nulls: bool = False
    bypass: list[Bypass] = Field(default_factory=list)
    # Switch these off while the destination writes and back on afterwards (also after a
    # crash: see `write.logic`). Plug-ins: the table's enabled custom steps for the messages
    # the action sends; workflows: its activated classic workflows with a matching trigger;
    # auditing: the table's audit setting.
    disable_plugins: bool = False
    disable_workflows: bool = False
    disable_auditing: bool = False
    strip_invalid_chars: bool = Field(
        False,
        description="Remove characters XML 1.0 can't carry (control characters other than "
        "tab, CR and LF, unpaired surrogates) from text values before writing.",
    )
    truncate_text: bool = Field(
        False,
        description="Cut text longer than the column's maximum length (with a warning count) "
        "instead of failing the row.",
    )
    duplicate_detection: bool = Field(
        False,
        description="Let duplicate detection rules reject rows; rejected rows name the "
        "existing record.",
    )
    impersonate: str | None = Field(
        None,
        description="Write as this user: a systemuser id, or domainname:, email: or "
        "fullname: and a value.",
    )
    input_time_zone: str | None = Field(
        None,
        description="Time zone of date/times without an offset: IANA name, +01:00, utc or user.",
    )
    max_records: int | None = Field(None, ge=1)
    empty_as_null: bool = False
    deterministic_ids: bool = Field(
        True,
        description="Creates: give each new record an id derived from the run and row "
        "(when the primary key isn't mapped), so a retried create can't make a duplicate.",
    )
    precision: Literal["stop", "warn", "round"] = Field(
        "stop",
        description="A number with more decimals than its column keeps (Dynamics would round "
        "it without saying so): stop the destination before anything is written (stop), "
        "write it as it is and report it (warn), or round it half up to the column's "
        "decimals before writing (round).",
    )
    verify_writes: bool = Field(
        True,
        description="Real runs: after writing, read the written columns of every record "
        "written back and report the records stored differently than sent. Never writes.",
    )

    @field_validator("concurrency")
    @classmethod
    def _conc(cls, v: str | int) -> str | int:
        if isinstance(v, int) and not 1 <= v <= MAX_CONCURRENCY:
            raise ValueError(f"concurrency must be 'auto' or 1..{MAX_CONCURRENCY}")
        return v

    @field_validator("input_time_zone")
    @classmethod
    def _tz(cls, v: str | None) -> str | None:
        from d365tool.write.timezone import check_time_zone

        return check_time_zone(v)

    @field_validator("impersonate")
    @classmethod
    def _who(cls, v: str | None) -> str | None:
        from d365tool.write.impersonate import parse_caller

        if v is not None:
            parse_caller(v)
        return v


class Errors(_Model):
    # fail: stop the job; redirect: keep failed rows (file and/or `<name>_errors` table);
    # ignore: count failures and carry on.
    mode: Literal["fail", "redirect", "ignore"] = "fail"
    file: str | None = None
    max_errors: int | None = Field(
        None, ge=0, description="Stop the destination once more than this many rows failed."
    )


class DestinationOutput(_Model):
    """Columns a named destination adds to its output table."""

    record_id: str = "_record_id"
    is_new: str = "_is_new"


class Verify(_Model):
    """Read back what a Dataverse destination wrote: `count` checks that every written
    record id exists (deleted ones don't), in FetchXML aggregate requests; `sample` reads
    that many written records by id and compares the written values."""

    count: bool = True
    sample: int = Field(0, ge=0, le=5000)
    severity: Literal["error", "warn"] = "error"


def _review_columns_field() -> Any:
    return Field(
        default_factory=list,
        description="Input columns shown for context in the change file and the review "
        "workbook, next to the key and before the was / will-be values (e.g. a product "
        "code or a customer number); they are not written.",
    )


class DataverseDestination(_Model):
    type: Literal["dataverse"] = "dataverse"
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    profile: str | None = Field(None, description="Write to this profile instead of the job's.")
    entity: str
    from_: str = Field(alias="from")
    # SQL boolean expression over the `from` table's columns; rows where it is not true
    # are skipped (a conditional-split output feeding this destination).
    when: str | None = None
    action: Literal[
        "create",
        "update",
        "upsert",
        "delete",
        "merge",
        "assign",
        "setstate",
        "qualify_lead",
        "convert",
        "execute",
        "bulk_delete",
        "calculate_rollup",
        "associate",
        "disassociate",
        "grant_access",
        "revoke_access",
        "modify_access",
        "send_email",
        "revise_quote",
    ] = Field(description="What to do with each row.")
    match: Match = Field(default_factory=Match)
    # Attribute -> source column name, or a ColumnMap.
    columns: dict[str, str | ColumnMap] = Field(default_factory=dict)
    params: ActionParams = Field(
        default_factory=ActionParams,
        description="Settings for actions other than create / update / upsert / delete.",
    )
    options: Options = Field(default_factory=Options)
    errors: Errors = Field(default_factory=Errors)
    output: DestinationOutput | None = None
    verify: Verify | None = Field(
        None, description="After writing, read back and compare (see Verify)."
    )
    review_columns: list[str] = _review_columns_field()
    guards: list[Guard] = guards_field()
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @field_validator("entity")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()

    @model_validator(mode="after")
    def _params(self) -> DataverseDestination:
        check_action_params(self.action, self.params)
        return self

    def to_write_spec(self, job: str | None = None) -> Any:
        """The write engine's spec for this destination (plain column mappings only).

        Text lookups, option-set policies, constants and expressions are resolved by the job
        runner (`jobs.mapping.build_write_mapping`), which knows the input columns.
        """
        from d365tool.jobs.mapping import MappingError, build_write_mapping

        cols: list[str] = []
        for attr, m in self.columns.items():
            if isinstance(m, str):
                cols.append(m)
            elif m.column and not (m.target_from or m.content):
                cols.append(m.column)
                if m.changed_from:
                    cols.append(m.changed_from)
            else:
                raise ValueError(
                    f"{attr}: only plain column mappings convert to a WriteSpec; "
                    "constants, expressions, lookups and option sets are resolved by the runner"
                )
        p = self.params
        cols += [
            c
            for c in (
                p.subordinate,
                p.principal,
                p.principal_type_from,
                p.access_from,
                p.fetchxml_from,
                p.related,
                p.tracking_token_from,
            )
            if c
        ]
        cols += [v for v in p.parameters.values() if isinstance(v, str)]
        cols += [v.column for v in p.parameters.values() if not isinstance(v, str) and v.column]
        try:
            return build_write_mapping(self, list(dict.fromkeys(cols)), job=job).spec
        except MappingError as e:
            raise ValueError(str(e)) from None


class FileDestination(_Model):
    type: Literal["csv", "xlsx", "parquet"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    from_: str = Field(alias="from")
    when: str | None = None
    path: str
    sheet: str | None = None
    mode: Literal["overwrite", "append"] = Field(
        "overwrite", description="Replace the file (or sheet) or add rows to it."
    )
    header: bool = Field(True, description="Write a header row (csv, xlsx).")
    delimiter: str = ","
    quoting: Literal["minimal", "all", "nonnumeric", "none"] = Field(
        "minimal", description="CSV quoting: only when needed, every value, text, or never."
    )
    encoding: str = "utf-8"
    skip_if_empty: bool = False
    dry_run_copy: bool = Field(
        False,
        description="A dry run also writes its preview next to the real file, named "
        "'<name> (dry run)<extension>', so the proposed file can be reviewed where the real one "
        "goes; only a real run writes the real file. In a flow dry run, later job tasks that "
        "read the file read the copy. Local, uncompressed files only.",
    )
    # Output column (header) -> source column. Empty: every column of `from`.
    columns: dict[str, str] = Field(default_factory=dict)
    connection: str | None = _connection_field()
    compression: Compression | None = Field(
        None,
        description="Write a zip or gzip archive (none: plain). Empty: by the path's "
        "extension (.zip, .gz).",
    )
    member: str | None = Field(
        None, description="Name of the file inside a zip; empty: the path without .zip."
    )
    guards: list[Guard] = guards_field()
    exception_list: bool | None = Field(
        None,
        description="The file lists exceptions for follow-up (rows with problems, decreases, "
        "items to check): the review workbook's Read me lists it with its row count and path. "
        "Empty: a file whose description mentions problems, follow-up, decreases or exceptions "
        "counts; false: never (for example a check file that is all 'ok').",
    )
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)


# Words in a file destination's description that say it lists exceptions to follow up.
EXCEPTION_WORDS = re.compile(
    r"problem|follow[- ]?up|decreas|exception|error|fail|reject|mismatch|invalid|missing",
    re.IGNORECASE,
)


def lists_exceptions(d: FileDestination) -> bool:
    """The file lists exceptions to follow up: `exception_list: true`, or its description
    mentions problems, follow-up, decreases, exceptions and the like."""
    if d.exception_list is not None:
        return d.exception_list
    return bool(d.description and EXCEPTION_WORDS.search(d.description))


class XmlDestination(FileDestination):
    """Rows as an XML document: <root><record><column>value</column>...</record></root>."""

    type: Literal["xml"]  # type: ignore[assignment]
    root: str = Field("rows", description="Name of the document element.")
    record: str = Field("row", description="Name of each row's element.")
    attributes: list[str] = Field(
        default_factory=list,
        description="Output columns written as attributes of the record element; the rest "
        "become child elements. Empty values are left out.",
    )

    @model_validator(mode="after")
    def _overwrite(self) -> XmlDestination:
        if self.mode != "overwrite":
            raise ValueError("an xml destination writes a whole document (mode: overwrite)")
        return self


HTTP_OUTPUT_COLUMNS = ("_result", "_status", "_error", "_response")


_URL_COLUMN = re.compile(r"\{(\w+)\}")


def url_columns(url: str) -> list[str]:
    """The {column} placeholders of an HTTP destination's URL."""
    return _URL_COLUMN.findall(url or "")


class HttpDestination(_Model):
    """POST (or PUT / PATCH) rows as JSON, one request per row or per batch."""

    type: Literal["http"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    from_: str = Field(alias="from")
    when: str | None = None
    url: str = Field(
        description=(
            "Request URL, or `dataverse-env:<schema name>`: the value of that environment "
            "variable in the job's environment, read when sending (never stored or logged). "
            "{column} takes each row's value of that column, URL-encoded (batch_size 1)."
        )
    )
    connection: str | None = Field(None, description="Named data connection from connections.yaml")
    auth: HttpAuth | None = Field(
        None, description="OAuth client credentials / refresh token, API key, basic or bearer."
    )
    method: Literal["POST", "PUT", "PATCH"] = "POST"
    body: Literal["json", "form"] = Field(
        "json", description="Send each row as JSON, or as form fields (batch_size 1)."
    )
    headers: dict[str, str] = Field(
        default_factory=dict,
        description="Request headers; secrets as `${keychain:service/name}` references.",
    )
    batch_size: int = Field(
        1, ge=1, le=10000, description="1: one object per request; more: a JSON array per request."
    )
    wrap: str | None = Field(
        None, description="Send each batch as {wrap: [...]} instead of a bare array."
    )
    nest: bool = Field(False, description="Turn dotted column names (a.b) into nested objects.")
    retries: int = Field(3, ge=0, le=10, description="Retries on 429, 5xx and network errors.")
    timeout: float = Field(60.0, gt=0)
    errors: Literal["fail", "ignore"] = Field(
        "fail", description="A request that still fails after retries: stop the job, or go on."
    )
    # Output field -> source column. Empty: every column of `from`.
    columns: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _one_row_per_request(self) -> HttpDestination:
        if self.batch_size != 1 and (self.body == "form" or url_columns(self.url)):
            raise ValueError(
                "body: form and {column} in the URL send one row per request (batch_size 1)"
            )
        return self


class SqlServerDestination(SqlConnection):
    """Write rows to a SQL Server / Azure SQL table."""

    type: Literal["sqlserver"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    from_: str = Field(alias="from")
    when: str | None = None
    table: str = Field(description="Target table, e.g. dbo.Contacts.")
    mode: Literal["insert", "upsert", "truncate_insert"] = Field(
        "insert",
        description="insert: add rows; upsert: MERGE on `keys`; truncate_insert: empty the "
        "table first.",
    )
    keys: list[str] = Field(default_factory=list, description="Target key columns (upsert).")
    batch_size: int = Field(1000, ge=1, le=100000, description="Rows per executemany call.")
    # Target column -> source column. Empty: every column of `from`.
    columns: dict[str, str] = Field(default_factory=dict)
    guards: list[Guard] = guards_field()
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _keys(self) -> SqlServerDestination:
        if self.mode == "upsert" and not self.keys:
            raise ValueError("mode: upsert needs `keys` (target key columns)")
        return self


class DbDestination(DbConnection):
    """Write rows to a PostgreSQL, MySQL / MariaDB or Oracle table in one transaction."""

    type: Literal["postgres", "mysql", "oracle"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    from_: str = Field(alias="from")
    when: str | None = None
    table: str = Field(description="Target table, e.g. public.contacts or SALES.CONTACTS.")
    mode: Literal["insert", "upsert", "truncate_insert"] = Field(
        "insert",
        description="insert: add rows; upsert: insert or update on `keys` (postgres ON "
        "CONFLICT, mysql ON DUPLICATE KEY UPDATE, oracle MERGE); truncate_insert: empty the "
        "table first (DELETE on mysql / oracle so it rolls back with the rest).",
    )
    keys: list[str] = Field(
        default_factory=list,
        description="Target key columns (upsert); postgres needs a unique index on them.",
    )
    batch_size: int = Field(1000, ge=1, le=100000, description="Rows per executemany call.")
    # Target column -> source column. Empty: every column of `from`.
    columns: dict[str, str] = Field(default_factory=dict)
    guards: list[Guard] = guards_field()
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _keys(self) -> DbDestination:
        if self.mode == "upsert" and not self.keys:
            raise ValueError("mode: upsert needs `keys` (target key columns)")
        return self


def _addresses(v: Any) -> Any:
    if isinstance(v, str):
        return [a.strip() for a in v.replace(";", ",").split(",") if a.strip()]
    return v


Addresses = Annotated[list[str], BeforeValidator(_addresses)]


class EmailDestination(_Model):
    """Send email through a named smtp data connection: one summary message (the rows
    attached as CSV or Excel) or one message per row. Subject, body and recipients may
    hold {column} placeholders (per_row) or {rows}, {job}, {date} (summary)."""

    type: Literal["email"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    from_: str = Field(alias="from")
    when: str | None = None
    connection: str = Field(description="Named smtp data connection from connections.yaml.")
    sender: str | None = Field(
        None, description="From address; empty: the connection's from_address."
    )
    to: Addresses = Field(description="Recipients (a list, or comma-separated).")
    cc: Addresses = Field(default_factory=list, description="Copy recipients.")
    bcc: Addresses = Field(default_factory=list, description="Blind copy recipients.")
    subject: str = Field(description="Subject line (placeholders allowed).")
    body: str = Field("", description="Message text (placeholders allowed).")
    html: bool = Field(False, description="The body is HTML.")
    mode: Literal["summary", "per_row"] = Field(
        "summary", description="summary: one message for all rows; per_row: one per row."
    )
    attach: Literal["none", "csv", "xlsx"] = Field(
        "csv", description="summary: attach the rows as CSV or Excel (or nothing)."
    )
    attachment_name: str | None = Field(
        None, description="Attachment file name; empty: '<from table>.csv' / '.xlsx'."
    )
    skip_if_empty: bool = Field(True, description="summary: send nothing when no rows.")
    max_messages: int = Field(
        500, ge=1, description="per_row: refuse to send more than this many messages."
    )
    errors: Literal["fail", "ignore"] = Field(
        "fail", description="A message that can't be sent: stop the job, or go on."
    )
    # Output column -> source column for the attachment. Empty: every column of `from`.
    columns: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _who(self) -> EmailDestination:
        if not self.to:
            raise ValueError("an email destination needs at least one `to` address")
        return self


ODATA_OUTPUT_COLUMNS = ("_result", "_status", "_key", "_error")


class ODataDestination(_Model):
    """Write rows to a Finance & Operations data entity (type: fo) or a Business Central
    API entity (type: bc)."""

    type: Literal["fo", "bc"]
    name: Name | None = None
    description: str | None = None
    enabled: bool = True
    profile: str | None = Field(
        None, description="An fo / bc profile; defaults to the job's profile."
    )
    entity: str = Field("", description="Entity set, e.g. CustomersV3 or customers.")
    service: str | None = Field(
        None, description="bc: a published page (OData V4 web service) instead of entity."
    )
    from_: str = Field(alias="from")
    when: str | None = None
    action: Literal["create", "update", "upsert", "delete", "invoke"]
    invoke: BcInvoke | None = Field(None, description="bc, action invoke: the bound action.")
    lines: BcLines | None = Field(None, description="bc, action create: deep insert lines.")
    parent: BcParent | None = Field(None, description="bc: write under a parent record.")
    content: BcContent | None = Field(None, description="bc: file to upload after writing.")
    isolation: ISOLATION | None = Field(
        None, description="bc: snapshot runs each $batch as one transaction (all or nothing)."
    )
    if_match: IF_MATCH = Field(
        "etag", description="bc: etag (read it when not given) or any (If-Match: *)."
    )
    keys: list[str] = Field(
        default_factory=list,
        description="Fields that find the record (update / upsert / delete). Default: the "
        "entity key (F&O keys include dataAreaId). Other fields are looked up with $filter.",
    )
    # Field -> source column. Empty: every source column named like a field.
    columns: dict[str, str] = Field(default_factory=dict)
    batch_size: int = Field(
        50, ge=1, le=100, description="Requests per $batch; 1 sends one request per row."
    )
    etag_column: str | None = Field(
        None,
        description="bc: source column holding the record's @odata.etag for If-Match "
        "(default: the etag read just before the write, or *).",
    )
    errors: Errors = Field(default_factory=Errors)
    review_columns: list[str] = _review_columns_field()
    guards: list[Guard] = guards_field()
    notes: list[str] = Field(default_factory=list)
    todo: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str | None) -> str | None:
        return _check_name(v)

    @model_validator(mode="after")
    def _bc_parts(self) -> ODataDestination:
        bc_only = (self.service, self.invoke, self.lines, self.parent, self.content)
        if self.type != "bc" and (any(bc_only) or self.isolation or self.if_match != "etag"):
            raise ValueError(
                "service / invoke / lines / parent / content / isolation / if_match apply "
                "to bc destinations only"
            )
        if bool(self.entity) == bool(self.service):
            what = "entity or service" if self.type == "bc" else "entity"
            raise ValueError(f"a {self.type} destination needs exactly one of {what}")
        if (self.action == "invoke") != (self.invoke is not None):
            raise ValueError("action invoke goes with `invoke: {name: ...}` (and only it)")
        if self.lines and self.action != "create":
            raise ValueError("lines (deep insert) go with action create")
        return self


FILE_TYPES = ("csv", "xlsx", "parquet")


def _destination_kind(v: Any) -> str:
    t = v.get("type", "dataverse") if isinstance(v, dict) else getattr(v, "type", "dataverse")
    if t in FILE_TYPES:
        return "file"
    if t in ("fo", "bc"):
        return "odata"
    if t in DB_TYPES:
        return "db"
    return t if t in ("http", "sqlserver", "xml", "email") else "dataverse"


Destination = Annotated[
    Annotated[DataverseDestination, Tag("dataverse")]
    | Annotated[FileDestination, Tag("file")]
    | Annotated[XmlDestination, Tag("xml")]
    | Annotated[HttpDestination, Tag("http")]
    | Annotated[SqlServerDestination, Tag("sqlserver")]
    | Annotated[DbDestination, Tag("db")]
    | Annotated[EmailDestination, Tag("email")]
    | Annotated[ODataDestination, Tag("odata")],
    Discriminator(_destination_kind),
]


# Job-level extras


class FileAction(_Model):
    """A file operation run after the destinations once they all succeeded (a dry run
    lists what it would do). `from` may be a glob and either side a remote location; a
    glob, or a `to` ending in '/', copies / moves into that folder keeping file names."""

    action: Literal["rename", "move", "copy", "delete"] = Field(
        description="copy; move (rename is the same); delete."
    )
    from_: str = Field(alias="from", description="File, glob or URL to act on.")
    to: str | None = Field(None, description="Target file, or folder ending in '/'.")
    overwrite: bool = Field(False, description="Replace existing targets (if_exists: overwrite).")
    if_exists: Literal["error", "overwrite", "skip"] | None = Field(
        None, description="A target exists: fail (default), replace it, or skip the file."
    )
    if_missing: Literal["error", "ignore"] | None = Field(
        None,
        description="Nothing matches `from`: fail, or carry on. Default: ignore for delete, "
        "error otherwise.",
    )
    connection: str | None = Field(None, description="Named file-store data connection for `from`.")
    to_connection: str | None = Field(
        None, description="Named file-store data connection for `to` (default: `connection`)."
    )
    description: str | None = None

    def exists_policy(self) -> str:
        return self.if_exists or ("overwrite" if self.overwrite else "error")

    def missing_policy(self) -> str:
        return self.if_missing or ("ignore" if self.action == "delete" else "error")


class Todo(_Model):
    """Logic the importer could not convert; the job is incomplete until these are done."""

    component: str
    kind: str
    reason: str
    original: str | None = None
    file: str | None = None


class Origin(_Model):
    tool: str = "ssis"
    project: str | None = None
    package: str | None = None
    executable: str | None = None


DEFAULT_CHANGES_FOLDER = "./output/changes"


class Resilience(_Model):
    """How a run rides out an unreliable service. Every request is retried on 429 (after
    its Retry-After), 5xx, 408, timeouts and dropped connections; a source page or a write
    batch that still fails because the service can't be reached is tried again for up to
    `outage_wait` seconds before the run stops (resumable with --resume)."""

    max_retries: int = Field(
        5, ge=0, description="Retries of a request after a 5xx, 408, timeout or dropped connection."
    )
    max_throttle_retries: int = Field(
        10, ge=0, description="Retries of a request throttled by service protection (429)."
    )
    max_backoff: float = Field(
        30.0, gt=0, description="Longest wait (seconds) between two retries of a request."
    )
    outage_wait: float = Field(
        600.0,
        ge=0,
        description="Seconds to retry a page or batch while the service is "
        "unreachable (0: stop at once).",
    )
    stall_warning: float = Field(
        600.0,
        ge=0,
        description="Warn, naming what the run waits on, after this many seconds without "
        "progress (0: off).",
    )


class Job(_Model):
    job: str
    description: str | None = None
    review_notes: list[str] = Field(
        default_factory=list,
        description="Business rules and edge cases reviewers should know (a rounding rule, "
        "items left out, how missing data is handled): listed on the review workbook's "
        "Read me sheet under what the job does.",
    )
    profile: str | None = None
    cross_environment: bool = Field(
        False,
        description="This job intentionally reads or writes another environment, e.g. an "
        "environment-to-environment copy. Without it a real run is refused when a source or "
        "destination names another environment than the job's, or a flow task or --profile "
        "runs the job on another one.",
    )
    enabled: bool = True
    # Jobs that must finish before this one starts.
    after: list[str] = Field(default_factory=list)
    origin: Origin | None = None
    vars: dict[str, Any] = Field(default_factory=dict)
    sources: dict[str, Source] = Field(default_factory=dict)
    steps: list[Step] = Field(default_factory=list)
    destinations: list[Destination] = Field(default_factory=list)
    post: list[FileAction] = Field(default_factory=list)
    todo: list[Todo] = Field(default_factory=list)
    checks: list[Check] = Field(
        default_factory=list,
        description="Checks on any table (`table:`), run as soon as the tables they read "
        "exist; see Check.",
    )
    local_only: bool = Field(
        False,
        description="Never write to Dataverse, Finance & Operations or Business Central: "
        "their destinations are planned like a dry run and written as change files (CSV) "
        "in `changes_folder`; file destinations and file actions run for real.",
    )
    change_files: bool = Field(
        False,
        description="Real runs also write a change file (CSV) per Dataverse, Finance & "
        "Operations and Business Central destination in `changes_folder`: what was sent, "
        "with each row's `result` and `error` (`<job> - <destination>.csv`), and a review "
        "workbook of them (`<job> - review.xlsx`). Dry runs and local-only runs always write "
        "change files (a dry run's: `<job> - <destination> (dry run).csv` and `<job> - "
        "review (dry run).xlsx`). The run's log folder keeps a copy of each.",
    )
    changes_folder: str | None = Field(
        None,
        description="Folder for change files and review workbooks (dry runs, local-only "
        "runs, `change_files`), relative to the job file (default "
        f"{DEFAULT_CHANGES_FOLDER}).",
    )
    compare: bool = Field(
        True,
        description="Dry runs show each record's current values beside the new ones; "
        "`false` skips those reads (and such a dry run can't be applied, see apply_max_age).",
    )
    write_if_unchanged: bool = Field(
        False,
        description="Real runs read the version of every record they update, upsert or "
        "delete while planning, and write it only if it is unchanged then (If-Match); a "
        "record changed in between is not written and is listed in a 'changed since review' "
        "file. A run that applies a reviewed dry run always does this.",
    )
    apply_max_age: float = Field(
        24.0,
        gt=0,
        description="Hours after it finished that a dry run's reviewed plan can be applied "
        "(`d365 run JOB --apply-dry-run RUN_ID`, Run this reviewed plan for real).",
    )
    resilience: Resilience = Field(
        default_factory=Resilience,
        description="Retries, outage waits and the stall warning of a run; see Resilience.",
    )
    unused_rows: Literal["warn", "error", "ignore"] = Field(
        "warn",
        description="After every run (dry or real), each source's rows are traced to the "
        "destinations' input tables by their id: a source whose rows were read but reached "
        "no output is a warning (`error`: the run fails, so a dry run doesn't go on to a "
        "real one; `ignore`: not checked). Sources with `expect_unused: true` are not "
        "flagged.",
    )
    unused_rows_share: float = Field(
        1.0,
        gt=0,
        le=1,
        description="Flag a source when at least this share of the rows it read reached "
        "no output (1: only when none did; 0.5: when half or more didn't).",
    )

    @model_validator(mode="before")
    @classmethod
    def _yaml_names(cls, data: Any) -> Any:
        if isinstance(data, dict):
            sources = data.get("sources")
            for k in sources if isinstance(sources, dict) else ():
                not_bool(k)
            v = data.get("vars")
            if isinstance(v, dict):
                data = {**data, "vars": {k: yaml11_bool(x) for k, x in v.items()}}
        return data

    @field_validator("sources")
    @classmethod
    def _source_names(cls, v: dict[str, Any]) -> dict[str, Any]:
        for k in v:
            _check_name(k)
        return v

    @model_validator(mode="after")
    def _unique(self) -> Job:
        for d in self.destinations:
            d.from_ = table_ref(d.from_)
        for src in self.sources.values():
            if isinstance(src, DataverseSource) and src.key_filter:
                src.key_filter.from_ = table_ref(src.key_filter.from_)
        seen: set[str] = set()
        for n in self._producers():
            key = n.lower()
            if key in seen:
                raise ValueError(f"duplicate table name '{n}'")
            seen.add(key)
        return self

    def _producers(self) -> list[str]:
        names = list(self.sources)
        names += [
            n + DELETED_SUFFIX
            for n, src in self.sources.items()
            if isinstance(src, DataverseChangesSource)
        ]
        names += list(_bc_child_tables(self.sources))
        names += [o for s in self.steps for o in s.outputs()]
        for d in self.destinations:
            if d.name:
                names.append(d.name)
                redirect = isinstance(d, DataverseDestination | ODataDestination)
                if redirect and d.errors.mode == "redirect":
                    names.append(d.name + ERRORS_SUFFIX)
        return names

    def profiles(self) -> set[str]:
        """Profiles named by sources and destinations (`profile:` overrides)."""
        out = {getattr(s, "profile", None) for s in self.sources.values()}
        out |= {getattr(d, "profile", None) for d in self.destinations}
        return {p for p in out if p}

    def tables(self) -> set[str]:
        """Every table name a step or destination can read."""
        return {n.lower() for n in self._producers()}

    def _deps(self) -> dict[str, set[str]]:
        """Node -> nodes it reads. Nodes: sources, steps, and destinations (`dest[i]`)."""
        owner: dict[str, str] = {s.lower(): s.lower() for s in self.sources}
        owner |= {
            (n + DELETED_SUFFIX).lower(): n.lower()
            for n, src in self.sources.items()
            if isinstance(src, DataverseChangesSource)
        }
        owner |= {
            child.lower(): src.lower() for child, src in _bc_child_tables(self.sources).items()
        }
        owner |= {o.lower(): s.name.lower() for s in self.steps for o in s.outputs()}
        for i, d in enumerate(self.destinations):
            if d.name:
                owner[d.name.lower()] = f"dest[{i}]"
                owner[(d.name + ERRORS_SUFFIX).lower()] = f"dest[{i}]"
        deps: dict[str, set[str]] = {s.lower(): set() for s in self.sources}
        for name, src in self.sources.items():
            if isinstance(src, DataverseSource) and src.key_filter:
                deps[name.lower()] = {owner.get(src.key_filter.from_.lower(), "?")}
        var_owner = {
            s.transform.variable.lower(): s.name.lower()  # type: ignore[union-attr]
            for s in self.steps
            if s.transform is not None and s.transform.type == "row_count"
        }
        for s in self.steps:
            deps[s.name.lower()] = {owner.get(t, f"?{t}") for t in s.reads()}
            for v in s.vars_used() & set(var_owner):
                if var_owner[v] != s.name.lower():
                    deps[s.name.lower()].add(var_owner[v])
        for i, d in enumerate(self.destinations):
            deps[f"dest[{i}]"] = {owner.get(d.from_.lower(), f"?{d.from_.lower()}")}
        return deps

    def problems(self) -> list[str]:
        """References to unknown tables, unparsable SQL and cycles (empty when runnable)."""
        out: list[str] = []
        known = self.tables()
        for s in self.steps:
            try:
                refs = s.reads()
            except sqlglot.errors.ParseError as e:
                out.append(f"step {s.name}: SQL does not parse: {str(e).splitlines()[0]}")
                continue
            out += [f"step {s.name}: unknown table '{t}'" for t in refs if t not in known]
        for i, d in enumerate(self.destinations):
            if d.from_.lower() not in known:
                out.append(f"destinations[{i}]: unknown table '{d.from_}'")
        for name, src in self.sources.items():
            if isinstance(src, DataverseSource) and src.key_filter:
                if src.key_filter.from_.lower() not in known:
                    out.append(f"source {name}: key_filter reads unknown '{src.key_filter.from_}'")
        if not out:
            try:
                self.execution_order()
            except ValueError as e:
                out.append(str(e))
        return out

    def execution_order(self) -> list[str]:
        """Sources, steps and destinations (`dest[i]`) in an order that respects reads."""
        deps = self._deps()
        order: list[str] = []
        state: dict[str, int] = {}

        def visit(n: str, trail: list[str]) -> None:
            if state.get(n) == 2:
                return
            if state.get(n) == 1:
                raise ValueError("cycle: " + " -> ".join([*trail, n]))
            state[n] = 1
            for d in sorted(deps.get(n, ())):
                if d in deps:
                    visit(d, [*trail, n])
            state[n] = 2
            order.append(n)

        for n in deps:
            visit(n, [])
        return order


def sql_tables(sql: str) -> set[str]:
    """Lower-cased names of the tables a SQL statement reads (CTE names excluded)."""
    tree = sqlglot.parse_one(sql, read="sqlite")
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    # A table-valued function (json_each, json_tree, ...) is not a table the job makes.
    return {
        t.name.lower()
        for t in tree.find_all(exp.Table)
        if t.name and not isinstance(t.this, exp.Func) and t.name.lower() not in ctes
    }


def _bc_child_tables(sources: dict[str, Any]) -> dict[str, str]:
    """`<source>__<nav>` tables made by Business Central and Finance & Operations sources
    that expand collections."""
    from d365tool.connectors.bc.read import child_tables
    from d365tool.connectors.fo.read import child_tables as fo_child_tables

    return child_tables(sources) | fo_child_tables(sources)
