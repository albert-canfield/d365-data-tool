"""File locations a job can read from and write to: the local disk, SFTP, FTP / FTPS,
Azure Blob, ADLS Gen2, S3 (and S3-compatible stores) and SharePoint document libraries.

A location is a URL-style path (`sftp://host/in/a.csv`, `azure://container/in/a.csv`,
`abfss://fs@account.dfs.core.windows.net/in`, `s3://bucket/key`,
`sharepoint://contoso.sharepoint.com/sites/Finance/Documents/in/a.csv`, `ftp://host/x`) or a
path relative to a named data connection (`connection: contoso_sftp`, `path: in/a.csv`),
which also carries the credentials. Every backend offers the same small, synchronous
interface (`FileSystem`); the job runner calls it from a worker thread.
"""

from __future__ import annotations

import posixpath
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from d365tool.config import STORAGE_KINDS, ConfigError, DataConnection, get_data_connection
from d365tool.oscompat import atomic_output, retry_locked, safe_name, user_path

SCHEMES = ("sftp", "ftp", "ftps", "azure", "abfss", "s3", "sharepoint")
SCHEME_KIND = {
    "sftp": "sftp",
    "ftp": "ftp",
    "ftps": "ftp",
    "azure": "azure_blob",
    "abfss": "adls",
    "s3": "s3",
    "sharepoint": "sharepoint",
}
KIND_SCHEME = {"sftp": "sftp", "ftp": "ftp", "azure_blob": "azure", "adls": "abfss", "s3": "s3"}
KIND_SCHEME["sharepoint"] = "sharepoint"
EXTRAS = {"sftp": "sftp", "azure_blob": "azure", "adls": "azure", "s3": "s3"}
WILDCARD = re.compile(r"[*?\[]")


class StorageError(Exception):
    pass


def need_extra(label: str, extra: str, err: Exception | None = None) -> StorageError:
    tail = f" ({err})" if err else ""
    return StorageError(f"{label} needs the {extra} extra: uv sync --extra {extra}{tail}")


def is_remote(path: str | None) -> bool:
    """Whether a path is a URL for one of the remote schemes."""
    if not path or "://" not in path:
        return False
    return path.split("://", 1)[0].lower() in SCHEMES


def has_wildcard(path: str) -> bool:
    return bool(WILDCARD.search(path))


def glob_regex(pattern: str) -> re.Pattern[str]:
    """`*` and `?` stay within one folder, `**` crosses folders, `[...]` is a class."""
    out = ""
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
            continue
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
            continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        elif c == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out += re.escape(c)
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out += "[" + body.replace("\\", "\\\\") + "]"
                i = j
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out + r"\Z", re.S)


def split_glob(pattern: str) -> tuple[str, bool]:
    """(folder to list, recursive) for a glob: the leading segments without wildcards."""
    parts = pattern.split("/")
    fixed: list[str] = []
    for p in parts[:-1]:
        if has_wildcard(p):
            break
        fixed.append(p)
    rest = parts[len(fixed) :]
    recursive = len(rest) > 1 or "**" in pattern
    return "/".join(fixed), recursive


@dataclass
class StorageContext:
    """What backends need from the run: the Entra sign-in to borrow and where to put
    warnings. `credential_for` turns a profile name (None: the job's profile) into an
    azure-identity credential; tests replace it."""

    profile: Any = None
    base_dir: Path = field(default_factory=Path.cwd)
    warnings: list[str] = field(default_factory=list)
    credential_for: Callable[[str | None], Any] | None = None
    http_transport: Any = None
    _fs: dict[tuple[str, str], FileSystem] = field(default_factory=dict)

    def credential(self, profile_name: str | None) -> Any:
        if self.credential_for is not None:
            return self.credential_for(profile_name)
        from d365tool.auth import build_credential

        if profile_name:
            from d365tool.config import get_profile

            return build_credential(get_profile(profile_name)[1])
        if self.profile is None:
            from d365tool.config import get_profile

            return build_credential(get_profile(None)[1])
        return build_credential(self.profile)

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def close(self) -> None:
        for fs in self._fs.values():
            try:
                fs.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                pass
        self._fs.clear()


class FileSystem:
    """One store. Paths are '/'-separated strings in the store's own namespace."""

    scheme = "file"
    label = "file"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        raise NotImplementedError

    def download(self, path: str, local: Path) -> None:
        raise NotImplementedError

    def upload(self, local: Path, path: str) -> None:
        raise NotImplementedError

    def delete(self, path: str) -> None:
        raise NotImplementedError

    def move(self, src: str, dst: str) -> None:
        """Rename within the store; backends without a rename copy and delete."""
        self.copy(src, dst)
        self.delete(src)

    def copy(self, src: str, dst: str) -> None:
        with tempfile.TemporaryDirectory(prefix="d365-", ignore_cleanup_errors=True) as tmp:
            local = Path(tmp) / safe_name(posixpath.basename(src), default="file", max_len=120)
            self.download(src, local)
            self.upload(local, dst)

    def glob(self, pattern: str) -> list[str]:
        """Files matching a glob, sorted; a pattern without wildcards is itself."""
        if not has_wildcard(pattern):
            return [pattern] if self.exists(pattern) else []
        folder, recursive = split_glob(pattern)
        rx = glob_regex(pattern.lstrip("/"))
        hits = [p for p in self.list(folder, recursive) if rx.match(p.lstrip("/"))]
        return sorted(hits)

    def join(self, folder: str, name: str) -> str:
        return posixpath.join(folder, name) if folder else name

    def url(self, path: str) -> str:
        return path

    def close(self) -> None:
        pass


class LocalFileSystem(FileSystem):
    scheme = "file"
    label = "local"

    def __init__(self, base: Path):
        self.base = base

    def _p(self, path: str) -> Path:
        return user_path(path, self.base)

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        root = self._p(folder or ".")
        if not root.is_dir():
            return []
        it = root.rglob("*") if recursive else root.iterdir()
        prefix = folder.rstrip("/")
        out = []
        for p in it:
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                out.append(f"{prefix}/{rel}" if prefix else rel)
        return out

    def glob(self, pattern: str) -> list[str]:
        if not has_wildcard(pattern):
            return [pattern] if self.exists(pattern) else []
        import glob as globmod

        full = str(self._p(pattern))
        return sorted(p for p in globmod.glob(full, recursive=True) if Path(p).is_file())

    def exists(self, path: str) -> bool:
        return self._p(path).exists()

    def download(self, path: str, local: Path) -> None:
        src = self._p(path)
        if not src.exists():
            raise StorageError(f"{src}: no such file")
        local.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, local)

    def upload(self, local: Path, path: str) -> None:
        with atomic_output(self._p(path)) as part:
            shutil.copyfile(local, part)

    def delete(self, path: str) -> None:
        p = self._p(path)
        if p.exists():
            p.unlink()

    def move(self, src: str, dst: str) -> None:
        d = self._p(dst)
        d.parent.mkdir(parents=True, exist_ok=True)
        s = self._p(src)
        retry_locked(lambda: shutil.move(s, d))

    def copy(self, src: str, dst: str) -> None:
        self.upload(self._p(src), dst)

    def join(self, folder: str, name: str) -> str:
        return str(Path(folder) / name) if folder else name

    def url(self, path: str) -> str:
        return str(self._p(path))


@dataclass
class Location:
    """A parsed location: the store kind, the parts the URL gave, and the path inside."""

    kind: str
    path: str
    host: str | None = None
    port: int | None = None
    user: str | None = None
    container: str | None = None
    account: str | None = None
    tls: bool = False
    connection: DataConnection | None = None
    connection_name: str | None = None


def parse(url: str, connection: str | None = None) -> Location:
    """A location from a URL and / or a named data connection."""
    dc = None
    if connection:
        dc = get_data_connection(connection)
        if dc.kind.value not in STORAGE_KINDS:
            raise StorageError(f"data connection '{connection}' is not a file store")
    if not is_remote(url):
        if dc is None:
            return Location(kind="local", path=url)
        root = dc.path or ""
        path = posixpath.join(root, url.lstrip("/")) if root else url
        return Location(kind=dc.kind.value, path=path, connection=dc, connection_name=connection)
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    kind = SCHEME_KIND[scheme]
    if dc is not None and dc.kind.value != kind:
        raise StorageError(f"data connection '{connection}' is {dc.kind.value}, not {scheme}")
    if parts.password:
        raise StorageError(
            f"{scheme}: don't put a password in the URL; use a data connection with a "
            "secret reference"
        )
    path = unquote(parts.path)
    loc = Location(kind=kind, path=path, connection=dc, connection_name=connection)
    if scheme in ("sftp", "ftp", "ftps"):
        loc.host, loc.port, loc.user = parts.hostname, parts.port, parts.username
        loc.tls = scheme == "ftps"
    elif scheme == "azure":
        # azure://container/path, or azure://container@account/path
        loc.container = parts.username or parts.hostname
        if parts.username:
            loc.account = (parts.hostname or "").split(".")[0]
        loc.path = path.lstrip("/")
    elif scheme == "abfss":
        # abfss://filesystem@account.dfs.core.windows.net/path, or abfss://filesystem/path
        loc.container = parts.username or parts.hostname
        if parts.username:
            loc.account = (parts.hostname or "").split(".")[0]
        loc.path = path.lstrip("/")
    elif scheme == "s3":
        loc.container = parts.hostname
        loc.path = path.lstrip("/")
    elif scheme == "sharepoint":
        loc.host = parts.netloc
        loc.path = path
    return loc


def open_location(url: str, connection: str | None, ctx: StorageContext) -> tuple[FileSystem, str]:
    """The file system for a location (shared per run) and the path inside it."""
    try:
        loc = parse(url, connection)
    except ConfigError as e:
        raise StorageError(str(e)) from None
    if loc.kind == "local":
        key = ("local", str(ctx.base_dir))
        if key not in ctx._fs:
            ctx._fs[key] = LocalFileSystem(ctx.base_dir)
        return ctx._fs[key], loc.path
    from d365tool.connectors.storage import backends
    from d365tool.writeguard import connection_refusal

    fs, path = backends.make(loc, ctx)
    why = connection_refusal(loc.connection, loc.connection_name or "")
    if why:
        return ReadOnlyFileSystem(fs, why), path
    return fs, path


class ReadOnlyFileSystem(FileSystem):
    """A store reached through a data connection that doesn't allow writes: reads go
    through, anything that would change a file is refused before it is sent."""

    def __init__(self, inner: FileSystem, refusal: str):
        self.inner = inner
        self.refusal = refusal
        self.scheme = inner.scheme
        self.label = inner.label

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        return self.inner.list(folder, recursive)

    def exists(self, path: str) -> bool:
        return self.inner.exists(path)

    def download(self, path: str, local: Path) -> None:
        self.inner.download(path, local)

    def glob(self, pattern: str) -> list[str]:
        return self.inner.glob(pattern)

    def join(self, folder: str, name: str) -> str:
        return self.inner.join(folder, name)

    def url(self, path: str) -> str:
        return self.inner.url(path)

    def close(self) -> None:
        self.inner.close()

    def upload(self, local: Path, path: str) -> None:
        raise StorageError(self.refusal)

    def delete(self, path: str) -> None:
        raise StorageError(self.refusal)

    def move(self, src: str, dst: str) -> None:
        raise StorageError(self.refusal)

    def copy(self, src: str, dst: str) -> None:
        raise StorageError(self.refusal)

    def mkdir(self, path: str) -> None:
        raise StorageError(self.refusal)


def download_to(fs: FileSystem, path: str, folder: Path) -> Path:
    """Download one file into `folder` keeping its name."""
    local = folder / (posixpath.basename(path.rstrip("/")) or "file")
    n = 1
    while local.exists():
        local = folder / f"{n}_{posixpath.basename(path)}"
        n += 1
    fs.download(path, local)
    return local


def available(kind: str) -> str | None:
    """None when the library a store kind needs is installed, else the error message."""
    from d365tool.connectors.storage import backends

    try:
        backends.library(kind)
    except StorageError as e:
        return str(e)
    return None
