"""FTP and explicit FTPS (stdlib ftplib)."""

from __future__ import annotations

import ftplib
import posixpath
from pathlib import Path

from d365tool.config import resolve_secret
from d365tool.connectors.storage import FileSystem, Location, StorageContext, StorageError


class FtpFileSystem(FileSystem):
    scheme = "ftp"
    label = "FTP"

    def __init__(self, loc: Location, ctx: StorageContext):
        dc = loc.connection
        self.host = loc.host or (dc.host if dc else None)
        if not self.host:
            raise StorageError("ftp: no host (use ftp://host/path or a data connection)")
        self.tls = loc.tls or bool(dc and (dc.tls or "").lower() in ("explicit", "ftps", "true"))
        port = loc.port or (dc.port_or_default() if dc else None) or 21
        user = loc.user or (dc.user if dc else None) or "anonymous"
        pwd = resolve_secret(dc.password) if dc and dc.auth == "password" and dc.password else ""
        timeout = float(dc.timeout if dc else 30)
        if not self.tls:
            ctx.warn(f"ftp {self.host}: plain FTP sends the password unencrypted; prefer ftps")
        ftp = ftplib.FTP_TLS(timeout=timeout) if self.tls else ftplib.FTP(timeout=timeout)
        try:
            ftp.connect(self.host, port)
            ftp.login(user, pwd)
            if self.tls:
                ftp.prot_p()
        except ftplib.all_errors as e:
            try:
                ftp.close()
            except Exception:  # noqa: BLE001
                pass
            raise StorageError(f"ftp {self.host}: {e}") from None
        self.ftp = ftp

    def url(self, path: str) -> str:
        scheme = "ftps" if self.tls else "ftp"
        return f"{scheme}://{self.host}{'' if path.startswith('/') else '/'}{path}"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        out: list[str] = []
        try:
            entries = list(self.ftp.mlsd(folder or "", facts=["type"]))
        except ftplib.error_perm as e:
            if str(e).startswith("500") or str(e).startswith("502"):
                names = self.ftp.nlst(folder or "")
                return [n if "/" in n else posixpath.join(folder, n) for n in names]
            return []
        except ftplib.all_errors:
            return []
        for name, facts in entries:
            if name in (".", ".."):
                continue
            p = posixpath.join(folder, name) if folder else name
            t = facts.get("type", "file")
            if t == "dir":
                if recursive:
                    out += self.list(p, True)
            elif t == "file":
                out.append(p)
        return out

    def exists(self, path: str) -> bool:
        try:
            self.ftp.size(path)
            return True
        except ftplib.all_errors:
            folder, name = posixpath.split(path)
            return name in {posixpath.basename(p) for p in self.list(folder)}

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            with local.open("wb") as fh:
                self.ftp.retrbinary(f"RETR {path}", fh.write)
        except ftplib.all_errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def _mkdirs(self, folder: str) -> None:
        if not folder or folder in ("/", "."):
            return
        parent = posixpath.dirname(folder.rstrip("/"))
        self._mkdirs(parent)
        try:
            self.ftp.mkd(folder)
        except ftplib.error_perm:
            pass

    def upload(self, local: Path, path: str) -> None:
        try:
            self._mkdirs(posixpath.dirname(path))
            with local.open("rb") as fh:
                self.ftp.storbinary(f"STOR {path}", fh)
        except ftplib.all_errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def delete(self, path: str) -> None:
        try:
            self.ftp.delete(path)
        except ftplib.all_errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def move(self, src: str, dst: str) -> None:
        try:
            self._mkdirs(posixpath.dirname(dst))
            self.ftp.rename(src, dst)
        except ftplib.all_errors as e:
            raise StorageError(f"{self.url(src)} -> {dst}: {e}") from None

    def close(self) -> None:
        try:
            self.ftp.quit()
        except ftplib.all_errors:
            self.ftp.close()
