"""SFTP (paramiko, the `sftp` extra): password, private key or SSH agent; host keys are
checked against known_hosts unless the connection opts out with `insecure_host_key`."""

from __future__ import annotations

import posixpath
import stat
from pathlib import Path
from typing import Any

from d365tool.config import resolve_secret
from d365tool.connectors.storage import (
    FileSystem,
    Location,
    StorageContext,
    StorageError,
    need_extra,
)


def _paramiko() -> Any:
    try:
        import paramiko
    except ImportError as e:
        raise need_extra("SFTP", "sftp", e) from None
    return paramiko


class SftpFileSystem(FileSystem):
    scheme = "sftp"
    label = "SFTP"

    def __init__(self, loc: Location, ctx: StorageContext):
        pm = _paramiko()
        dc = loc.connection
        self.host = loc.host or (dc.host if dc else None)
        if not self.host:
            raise StorageError("sftp: no host (use sftp://host/path or a data connection)")
        self.port = loc.port or (dc.port_or_default() if dc else None) or 22
        user = loc.user or (dc.user if dc else None)
        client = pm.SSHClient()
        insecure = bool(dc and dc.insecure_host_key)
        if insecure:
            ctx.warn(
                f"sftp {self.host}: host key not checked (insecure_host_key: true); "
                "use only for test servers"
            )
            client.set_missing_host_key_policy(pm.AutoAddPolicy())
        else:
            try:
                client.load_system_host_keys()
            except OSError:
                pass
            if dc and dc.known_hosts:
                client.load_host_keys(str(Path(dc.known_hosts).expanduser()))
            client.set_missing_host_key_policy(pm.RejectPolicy())
        kw: dict[str, Any] = {
            "hostname": self.host,
            "port": self.port,
            "username": user,
            "timeout": float(dc.timeout if dc else 30),
            "allow_agent": True,
            "look_for_keys": dc is None or dc.auth != "password",
        }
        if dc and dc.auth == "password" and dc.password:
            kw["password"] = resolve_secret(dc.password)
        if dc and dc.auth == "key" and dc.key_file:
            kw["key_filename"] = str(Path(dc.key_file).expanduser())
            if dc.passphrase:
                kw["passphrase"] = resolve_secret(dc.passphrase)
        try:
            client.connect(**kw)
            self.sftp = client.open_sftp()
        except pm.SSHException as e:
            client.close()
            hint = (
                "; the host key is unknown: add it to known_hosts (ssh-keyscan) or set "
                "known_hosts on the connection"
                if "not found in known_hosts" in str(e)
                else ""
            )
            raise StorageError(f"sftp {self.host}: {e}{hint}") from None
        except OSError as e:
            client.close()
            raise StorageError(f"sftp {self.host}: {e}") from None
        self.client = client

    def url(self, path: str) -> str:
        return f"sftp://{self.host}{'' if path.startswith('/') else '/'}{path}"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        out: list[str] = []
        try:
            entries = self.sftp.listdir_attr(folder or ".")
        except OSError:
            return []
        for e in entries:
            p = posixpath.join(folder, e.filename) if folder else e.filename
            if stat.S_ISDIR(e.st_mode or 0):
                if recursive:
                    out += self.list(p, True)
            else:
                out.append(p)
        return out

    def exists(self, path: str) -> bool:
        try:
            self.sftp.stat(path)
            return True
        except OSError:
            return False

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.sftp.get(path, str(local))
        except OSError as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def _mkdirs(self, folder: str) -> None:
        if not folder or folder in ("/", "."):
            return
        if self.exists(folder):
            return
        self._mkdirs(posixpath.dirname(folder.rstrip("/")))
        try:
            self.sftp.mkdir(folder)
        except OSError:
            if not self.exists(folder):
                raise

    def upload(self, local: Path, path: str) -> None:
        try:
            self._mkdirs(posixpath.dirname(path))
            self.sftp.put(str(local), path)
        except OSError as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def delete(self, path: str) -> None:
        try:
            self.sftp.remove(path)
        except OSError as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def move(self, src: str, dst: str) -> None:
        try:
            self._mkdirs(posixpath.dirname(dst))
            rename = getattr(self.sftp, "posix_rename", None) or self.sftp.rename
            rename(src, dst)
        except OSError as e:
            raise StorageError(f"{self.url(src)} -> {dst}: {e}") from None

    def close(self) -> None:
        self.sftp.close()
        self.client.close()
