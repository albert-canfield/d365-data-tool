"""Read-only environments, enforced where requests leave the app.

Every Dataverse, Finance & Operations and Business Central request goes through one of two
clients; both ask `refusal` before sending. When the profile doesn't allow writes, or the
client is made `read_only` (a local-only job run), only reads get through:

- GET and HEAD requests;
- `$batch` bodies whose every part is a GET;
- actions Dataverse only offers as POST although they change nothing (solution export,
  file and attachment downloads).

Anything else is refused before a byte is sent, whatever feature asked for it: the clients
raise their usual error with the code `WritesNotAllowed`.

Data connections (connections.yaml) have the same switch, `allow_writes`. While it is off,
a real run of a job or flow sends nothing through the connection that could change
something: HTTP destinations and non-GET HTTP tasks, database destinations and SQL tasks
other than a plain SELECT, email, and file uploads, moves and deletes on a file store are
refused before anything is sent (`connection_refusal`). Sources, connection tests and
downloads still read. `write_connections` names the connections a destination, file action
or flow task writes through; validation and the run confirmation use it to warn early.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# POST-only actions that read and change nothing. Keep this list short and specific.
READ_ONLY_ACTIONS = frozenset(
    {
        "exportsolution",
        "exportsolutionasync",
        "downloadsolutionexportdata",
        "initializefileblocksdownload",
        "initializeattachmentblocksdownload",
        "initializeannotationblocksdownload",
        "downloadblock",
        "downloadfile",
        "retrievedependenciesforuninstall",
        "whoami",
    }
)

_BATCH_REQUEST_LINE = re.compile(
    rb"^(GET|HEAD|POST|PATCH|PUT|DELETE|MERGE)\s+\S+\s+HTTP/1\.[01]\s*$",
    re.MULTILINE | re.IGNORECASE,
)


CODE = "WritesNotAllowed"


def refusal(
    *, allow_writes: bool, env: str, method: str, path: str, content: bytes | None = None
) -> str | None:
    """Why this request may not be sent, or None when it is a read or writes are allowed."""
    if allow_writes:
        return None
    m = method.upper()
    if m in READ_METHODS or (m == "POST" and is_read_only_post(path, content)):
        return None
    return (
        f'Refused {m} {_short(path)}: {env} is read-only. Turn on "Allow writes" for this '
        "environment (Connections, or `d365 profile set NAME --allow-writes`) if you mean to "
        "change data."
    )


def is_read_only_post(path: str, content: bytes | None) -> bool:
    last = path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    name = last.rsplit(".", 1)[-1].split("(", 1)[0].lower()
    if name == "$batch":
        return batch_is_read_only(content or b"")
    return name in READ_ONLY_ACTIONS


def batch_is_read_only(body: bytes) -> bool:
    """True when every request inside a multipart `$batch` body is a GET (or HEAD)."""
    methods = [m.upper() for m in _BATCH_REQUEST_LINE.findall(body)]
    return bool(methods) and all(m in (b"GET", b"HEAD") for m in methods)


def _short(path: str) -> str:
    p = path.split("?", 1)[0]
    return p if len(p) <= 80 else p[:77] + "..."


def connection_refusal(dc: Any, name: str) -> str | None:
    """Why nothing may be sent through data connection `name`, or None when it allows
    writes (or `dc` is None: not a data connection)."""
    if dc is None or getattr(dc, "allow_writes", False):
        return None
    return read_only_refusal(name)


def read_only_refusal(name: str) -> str:
    """The refusal of a write through read-only data connection `name`."""
    return (
        f"Refused: data connection '{name}' is read-only, so nothing is sent or changed "
        'through it. Turn on "Allow writes" for this connection (Environments, data '
        f"connections, or `d365 connection set {name} --allow-writes`) if you mean to send "
        "or change data."
    )


def connection_note(name: str) -> str:
    """The warning shown before a run: a real run would be refused."""
    return (
        f"data connection '{name}' is read-only: a real run refuses to send or change data "
        "through it (allow writes on the connection first)"
    )


def read_only_connections(
    names: Iterable[str | None], conns: Mapping[str, Any] | None = None
) -> list[str]:
    """The data connections among `names` that don't allow writes (unknown names are left
    out: they fail on their own)."""
    wanted = [n for n in dict.fromkeys(names) if n]
    if not wanted:
        return []
    if conns is None:
        from d365tool.config import ConfigError, load_data_connections

        try:
            conns = load_data_connections()
        except ConfigError:
            return []
    return [n for n in wanted if connection_refusal(conns.get(n), n)]


def refuse_connections(names: Iterable[str | None]) -> str | None:
    """The refusal for the first read-only data connection among `names`, or None."""
    ro = read_only_connections(names)
    return read_only_refusal(ro[0]) if ro else None


_DB_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SQL_STRING = re.compile(r"'(?:[^']|'')*'")
_SQL_WRITES = re.compile(
    r"\b(insert|update|delete|merge|upsert|truncate|create|alter|drop|grant|revoke|deny|"
    r"exec|execute|call|into|copy|lock|vacuum|analyze|reindex|refresh|rename|set|declare|"
    r"begin|commit|rollback|do|kill|shutdown|backup|restore|dbcc|bulk|openrowset|nextval|"
    r"setval|sp_\w+|xp_\w+)\b",
    re.I,
)


def sql_is_read_only(query: str) -> bool:
    """Whether `query` is one plain SELECT (or WITH ... SELECT) that changes nothing. Errs
    on the side of no: a statement that names a write keyword anywhere isn't one."""
    text = _SQL_STRING.sub("''", _SQL_COMMENT.sub(" ", query or "")).strip().rstrip(";")
    if ";" in text or not re.match(r"(select|with)\b", text, re.I):
        return False
    return not _SQL_WRITES.search(text)


def http_connection(connection: str | None, url: str | None) -> str | None:
    """The data connection an HTTP step uses: `connection:`, or a `connection:<name>/path`
    URL."""
    u = str(url or "")
    if u.startswith("connection:"):
        return u[len("connection:") :].partition("/")[0] or None
    return connection or None


def _db_connection(ref: str | None) -> str | None:
    r = str(ref or "").strip()
    return r if r and "=" not in r and _DB_NAME.match(r) else None


def _file_names(action: str, connection: str | None, to_conn: str | None) -> list[str | None]:
    if action in ("delete", "mkdir"):
        return [connection]
    if action in ("move", "rename"):
        return [connection, to_conn]
    return [to_conn]


def write_connections(item: Any) -> list[str]:
    """The data connections a job destination, file action, files source or flow task
    sends or changes data through when it runs for real (reads aren't counted)."""
    from d365tool.connectors.storage import is_remote
    from d365tool.jobs import flow_models as fm
    from d365tool.jobs import models as jm

    names: list[str | None] = []
    if isinstance(item, jm.HttpDestination):
        names = [http_connection(item.connection, item.url)]
    elif isinstance(item, jm.SqlServerDestination | jm.DbDestination):
        names = [_db_connection(item.connection)]
    elif isinstance(item, jm.EmailDestination | fm.MailTask):
        names = [item.connection]
    elif isinstance(item, jm.FileDestination | jm.DataverseFilesSource):
        names = [item.connection]
    elif isinstance(item, jm.FileAction | fm.FileTask):
        to = item.to
        to_conn = item.to_connection or (item.connection if not is_remote(to) else None)
        names = _file_names(item.action, item.connection, to_conn)
    elif isinstance(item, fm.SqlTask):
        names = [] if sql_is_read_only(item.query) else [item.connection]
    elif isinstance(item, fm.HttpTask):
        if item.method.upper() not in READ_METHODS:
            names = [http_connection(item.connection, item.url)]
    return [n for n in dict.fromkeys(names) if n]
