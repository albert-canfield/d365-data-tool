"""Make (and share per run) the file system for a parsed location."""

from __future__ import annotations

from typing import Any

from d365tool.connectors.storage import FileSystem, Location, StorageContext, StorageError


def library(kind: str) -> Any:
    """Import the library a store kind needs (StorageError naming the extra when missing)."""
    if kind == "sftp":
        from d365tool.connectors.storage.sftp import _paramiko

        return _paramiko()
    if kind == "azure_blob":
        from d365tool.connectors.storage.azure import _blob

        return _blob()
    if kind == "adls":
        from d365tool.connectors.storage.azure import _datalake

        return _datalake()
    if kind == "s3":
        from d365tool.connectors.storage.s3 import _boto3

        return _boto3()
    return None


def _key(loc: Location) -> tuple[str, str]:
    ident = "|".join(
        str(x or "")
        for x in (loc.connection_name, loc.host, loc.port, loc.user, loc.container, loc.account)
    )
    if loc.kind == "sharepoint":
        ident += "|" + loc.path.strip("/").split("/")[0] + "|" + "/".join(loc.path.split("/")[:4])
    return loc.kind, ident


def make(loc: Location, ctx: StorageContext) -> tuple[FileSystem, str]:
    key = _key(loc)
    fs = ctx._fs.get(key)
    if fs is None:
        if loc.kind == "sftp":
            from d365tool.connectors.storage.sftp import SftpFileSystem

            fs = SftpFileSystem(loc, ctx)
        elif loc.kind == "ftp":
            from d365tool.connectors.storage.ftp import FtpFileSystem

            fs = FtpFileSystem(loc, ctx)
        elif loc.kind == "azure_blob":
            from d365tool.connectors.storage.azure import BlobFileSystem

            fs = BlobFileSystem(loc, ctx)
        elif loc.kind == "adls":
            from d365tool.connectors.storage.azure import AdlsFileSystem

            fs = AdlsFileSystem(loc, ctx)
        elif loc.kind == "s3":
            from d365tool.connectors.storage.s3 import S3FileSystem

            fs = S3FileSystem(loc, ctx)
        elif loc.kind == "sharepoint":
            from d365tool.connectors.storage.sharepoint import SharePointFileSystem

            fs = SharePointFileSystem(loc, ctx)
        else:
            raise StorageError(f"unsupported location kind '{loc.kind}'")
        ctx._fs[key] = fs
    if loc.kind == "sharepoint":
        from d365tool.connectors.storage.sharepoint import SharePointFileSystem

        assert isinstance(fs, SharePointFileSystem)
        if loc.host is not None:
            from d365tool.connectors.storage.sharepoint import split_site, split_url

            dc = loc.connection
            default_host = split_site(dc.site)[0] if dc and dc.site else None
            return fs, split_url(loc.host, loc.path, default_host)[3]
        return fs, loc.path
    return fs, loc.path
