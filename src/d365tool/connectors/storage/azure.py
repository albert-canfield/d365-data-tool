"""Azure Blob Storage and ADLS Gen2 (the `azure` extra). Auth: Microsoft Entra (the
profile's sign-in), a storage connection string, an account key or a SAS token, each
secret as a reference."""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any

from d365tool.config import resolve_secret
from d365tool.connectors.secrets import expand
from d365tool.connectors.storage import (
    FileSystem,
    Location,
    StorageContext,
    StorageError,
    need_extra,
)


def _blob() -> Any:
    try:
        from azure.storage import blob
    except ImportError as e:
        raise need_extra("Azure Blob Storage", "azure", e) from None
    return blob


def _datalake() -> Any:
    try:
        from azure.storage import filedatalake
    except ImportError as e:
        raise need_extra("ADLS Gen2", "azure", e) from None
    return filedatalake


def _azure_errors() -> tuple[type[BaseException], ...]:
    try:
        from azure.core.exceptions import AzureError

        return (AzureError,)
    except ImportError:
        return (Exception,)


def _settings(loc: Location, ctx: StorageContext, service: str) -> dict[str, Any]:
    """Keyword arguments for `<Client>(...)` or `from_connection_string`."""
    dc = loc.connection
    auth = dc.auth if dc else "entra"
    if auth == "connection_string":
        assert dc is not None and dc.password
        return {"conn_str": expand(dc.password)}
    account = loc.account or (dc.account if dc else None)
    if not account:
        raise StorageError(
            f"{service}: no storage account (name it in the URL or the data connection)"
        )
    url = f"https://{account}.{'dfs' if service == 'adls' else 'blob'}.core.windows.net"
    if auth == "account_key":
        assert dc is not None and dc.password
        cred: Any = {"account_name": account, "account_key": resolve_secret(dc.password)}
    elif auth == "sas":
        assert dc is not None and dc.password
        cred = resolve_secret(dc.password).lstrip("?")
    else:
        cred = ctx.credential(dc.profile if dc else None)
    return {"account_url": url, "credential": cred}


class BlobFileSystem(FileSystem):
    scheme = "azure"
    label = "Azure Blob"

    def __init__(self, loc: Location, ctx: StorageContext):
        mod = _blob()
        self.errors = _azure_errors()
        dc = loc.connection
        self.container = loc.container or (dc.container if dc else None)
        if not self.container:
            raise StorageError("azure: no container (azure://container/path)")
        kw = _settings(loc, ctx, "azure_blob")
        if "conn_str" in kw:
            svc = mod.BlobServiceClient.from_connection_string(kw["conn_str"])
        else:
            svc = mod.BlobServiceClient(**kw)
        self.svc = svc
        self.cc = svc.get_container_client(self.container)

    def url(self, path: str) -> str:
        return f"azure://{self.container}/{path.lstrip('/')}"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        prefix = folder.strip("/")
        prefix = prefix + "/" if prefix else ""
        try:
            names = [b.name for b in self.cc.list_blobs(name_starts_with=prefix or None)]
        except self.errors as e:
            raise StorageError(f"{self.url(prefix)}: {e}") from None
        if not recursive:
            names = [n for n in names if "/" not in n[len(prefix) :]]
        return [n for n in names if not n.endswith("/")]

    def exists(self, path: str) -> bool:
        try:
            return bool(self.cc.get_blob_client(path.lstrip("/")).exists())
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            with local.open("wb") as fh:
                self.cc.get_blob_client(path.lstrip("/")).download_blob().readinto(fh)
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def upload(self, local: Path, path: str) -> None:
        try:
            with local.open("rb") as fh:
                self.cc.get_blob_client(path.lstrip("/")).upload_blob(fh, overwrite=True)
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def delete(self, path: str) -> None:
        try:
            self.cc.get_blob_client(path.lstrip("/")).delete_blob()
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def close(self) -> None:
        close = getattr(self.svc, "close", None)
        if close:
            close()


class AdlsFileSystem(FileSystem):
    scheme = "abfss"
    label = "ADLS Gen2"

    def __init__(self, loc: Location, ctx: StorageContext):
        mod = _datalake()
        self.errors = _azure_errors()
        dc = loc.connection
        self.fs_name = loc.container or (dc.container if dc else None)
        if not self.fs_name:
            raise StorageError("abfss: no file system (abfss://fs@account.dfs.core.windows.net/)")
        kw = _settings(loc, ctx, "adls")
        if "conn_str" in kw:
            svc = mod.DataLakeServiceClient.from_connection_string(kw["conn_str"])
        else:
            svc = mod.DataLakeServiceClient(**kw)
        self.svc = svc
        self.fsc = svc.get_file_system_client(self.fs_name)

    def url(self, path: str) -> str:
        return f"abfss://{self.fs_name}/{path.lstrip('/')}"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        try:
            items = self.fsc.get_paths(path=folder.strip("/") or None, recursive=recursive)
            return [p.name for p in items if not p.is_directory]
        except self.errors as e:
            if type(e).__name__ == "ResourceNotFoundError":
                return []
            raise StorageError(f"{self.url(folder)}: {e}") from None

    def exists(self, path: str) -> bool:
        try:
            return bool(self.fsc.get_file_client(path.lstrip("/")).exists())
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            with local.open("wb") as fh:
                self.fsc.get_file_client(path.lstrip("/")).download_file().readinto(fh)
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def upload(self, local: Path, path: str) -> None:
        try:
            with local.open("rb") as fh:
                self.fsc.get_file_client(path.lstrip("/")).upload_data(fh, overwrite=True)
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def delete(self, path: str) -> None:
        try:
            self.fsc.get_file_client(path.lstrip("/")).delete_file()
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def move(self, src: str, dst: str) -> None:
        try:
            folder = posixpath.dirname(dst.strip("/"))
            if folder:
                self.fsc.get_directory_client(folder).create_directory()
            fc = self.fsc.get_file_client(src.lstrip("/"))
            fc.rename_file(f"{self.fs_name}/{dst.lstrip('/')}")
        except self.errors as e:
            raise StorageError(f"{self.url(src)} -> {dst}: {e}") from None

    def close(self) -> None:
        close = getattr(self.svc, "close", None)
        if close:
            close()
