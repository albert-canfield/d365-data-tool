"""In-memory stand-ins for paramiko, ftplib, the Azure storage SDKs and boto3.

Each fake keeps files in a dict (path -> bytes) and records how it was connected, so
tests can check credentials and host-key policy without any network."""

from __future__ import annotations

import io
import stat
from types import SimpleNamespace
from typing import Any


class Store:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[Any, ...]] = []


# paramiko


class FakeSSHException(Exception):
    pass


class _Policy:
    def __init__(self, name: str) -> None:
        self.name = name


class FakeSFTP:
    def __init__(self, store: Store):
        self.store = store

    def _norm(self, p: str) -> str:
        return "/" + p.strip("/")

    def listdir_attr(self, folder: str) -> list[Any]:
        base = self._norm(folder) if folder not in ("", ".") else "/"
        prefix = base.rstrip("/") + "/"
        out: dict[str, Any] = {}
        for p in self.store.files:
            if p.startswith(prefix):
                rest = p[len(prefix) :]
                head, sep, _ = rest.partition("/")
                mode = stat.S_IFDIR if sep else stat.S_IFREG
                out[head] = SimpleNamespace(filename=head, st_mode=mode)
        if not out and base != "/" and not any(p.startswith(prefix) for p in self.store.files):
            raise OSError(2, "no such folder")
        return list(out.values())

    def stat(self, path: str) -> Any:
        p = self._norm(path)
        if p in self.store.files:
            return SimpleNamespace(st_mode=stat.S_IFREG)
        if any(f.startswith(p.rstrip("/") + "/") for f in self.store.files):
            return SimpleNamespace(st_mode=stat.S_IFDIR)
        raise OSError(2, "no such file")

    def get(self, path: str, local: str) -> None:
        p = self._norm(path)
        if p not in self.store.files:
            raise OSError(2, f"no such file {p}")
        with open(local, "wb") as fh:
            fh.write(self.store.files[p])

    def put(self, local: str, path: str) -> None:
        with open(local, "rb") as fh:
            self.store.files[self._norm(path)] = fh.read()
        self.store.calls.append(("put", self._norm(path)))

    def mkdir(self, path: str) -> None:
        self.store.calls.append(("mkdir", path))

    def remove(self, path: str) -> None:
        del self.store.files[self._norm(path)]

    def posix_rename(self, src: str, dst: str) -> None:
        self.store.files[self._norm(dst)] = self.store.files.pop(self._norm(src))

    def close(self) -> None:
        pass


def fake_paramiko(store: Store, *, known: set[str] | None = None) -> Any:
    """A paramiko module whose SSHClient serves `store`; hosts not in `known` are rejected
    unless the client was told to auto-add them."""
    known = known if known is not None else set()

    class SSHClient:
        def __init__(self) -> None:
            self.policy: Any = None
            self.host_files: list[str] = []

        def load_system_host_keys(self) -> None:
            self.host_files.append("~/.ssh/known_hosts")

        def load_host_keys(self, path: str) -> None:
            self.host_files.append(path)

        def set_missing_host_key_policy(self, policy: Any) -> None:
            self.policy = policy

        def connect(self, **kw: Any) -> None:
            store.calls.append(("connect", kw, self.policy.name, list(self.host_files)))
            if kw["hostname"] not in known and self.policy.name == "reject":
                raise FakeSSHException(f"Server '{kw['hostname']}' not found in known_hosts")

        def open_sftp(self) -> FakeSFTP:
            return FakeSFTP(store)

        def close(self) -> None:
            pass

    return SimpleNamespace(
        SSHClient=SSHClient,
        AutoAddPolicy=lambda: _Policy("autoadd"),
        RejectPolicy=lambda: _Policy("reject"),
        SSHException=FakeSSHException,
    )


# ftplib


def fake_ftp_class(store: Store, *, tls: bool = False) -> Any:
    import ftplib

    class FakeFTP:
        def __init__(self, timeout: float | None = None) -> None:
            self.timeout = timeout

        def connect(self, host: str, port: int) -> None:
            store.calls.append(("connect", host, port, tls))

        def login(self, user: str, pwd: str) -> None:
            store.calls.append(("login", user, pwd))

        def prot_p(self) -> None:
            store.calls.append(("prot_p",))

        def mlsd(self, folder: str, facts: Any = None) -> Any:
            prefix = "/" + folder.strip("/") + "/" if folder.strip("/") else "/"
            seen: dict[str, str] = {}
            for p in store.files:
                if p.startswith(prefix):
                    head, sep, _ = p[len(prefix) :].partition("/")
                    seen[head] = "dir" if sep else "file"
            return [(n, {"type": t}) for n, t in seen.items()]

        def size(self, path: str) -> int:
            p = "/" + path.strip("/")
            if p not in store.files:
                raise ftplib.error_perm("550 not found")
            return len(store.files[p])

        def retrbinary(self, cmd: str, cb: Any) -> None:
            p = "/" + cmd.split(" ", 1)[1].strip("/")
            if p not in store.files:
                raise ftplib.error_perm("550 not found")
            cb(store.files[p])

        def storbinary(self, cmd: str, fh: Any) -> None:
            store.files["/" + cmd.split(" ", 1)[1].strip("/")] = fh.read()

        def mkd(self, path: str) -> None:
            raise ftplib.error_perm("550 exists")

        def delete(self, path: str) -> None:
            del store.files["/" + path.strip("/")]

        def rename(self, src: str, dst: str) -> None:
            store.files["/" + dst.strip("/")] = store.files.pop("/" + src.strip("/"))

        def quit(self) -> None:
            pass

        def close(self) -> None:
            pass

    return FakeFTP


# Azure


class _Downloader:
    def __init__(self, data: bytes):
        self.data = data

    def readinto(self, fh: Any) -> int:
        fh.write(self.data)
        return len(self.data)


def fake_blob_module(store: Store) -> Any:
    class BlobClient:
        def __init__(self, name: str):
            self.name = name

        def exists(self) -> bool:
            return self.name in store.files

        def download_blob(self) -> _Downloader:
            return _Downloader(store.files[self.name])

        def upload_blob(self, fh: Any, overwrite: bool = False) -> None:
            store.files[self.name] = fh.read()

        def delete_blob(self) -> None:
            del store.files[self.name]

    class ContainerClient:
        def __init__(self, name: str):
            self.name = name

        def list_blobs(self, name_starts_with: str | None = None) -> list[Any]:
            pre = name_starts_with or ""
            return [SimpleNamespace(name=n) for n in sorted(store.files) if n.startswith(pre)]

        def get_blob_client(self, name: str) -> BlobClient:
            return BlobClient(name)

    class BlobServiceClient:
        def __init__(self, account_url: str, credential: Any):
            store.calls.append(("client", account_url, credential))

        @classmethod
        def from_connection_string(cls, conn_str: str) -> BlobServiceClient:
            store.calls.append(("conn_str", conn_str))
            return cls.__new__(cls)

        def get_container_client(self, name: str) -> ContainerClient:
            store.calls.append(("container", name))
            return ContainerClient(name)

        def close(self) -> None:
            pass

    return SimpleNamespace(BlobServiceClient=BlobServiceClient)


def fake_datalake_module(store: Store) -> Any:
    class FileClient:
        def __init__(self, name: str):
            self.name = name

        def exists(self) -> bool:
            return self.name in store.files

        def download_file(self) -> _Downloader:
            return _Downloader(store.files[self.name])

        def upload_data(self, fh: Any, overwrite: bool = False) -> None:
            store.files[self.name] = fh.read()

        def delete_file(self) -> None:
            del store.files[self.name]

        def rename_file(self, new: str) -> None:
            store.calls.append(("rename", self.name, new))
            store.files[new.split("/", 1)[1]] = store.files.pop(self.name)

    class FsClient:
        def get_paths(self, path: str | None = None, recursive: bool = True) -> list[Any]:
            pre = (path + "/") if path else ""
            out = []
            for n in sorted(store.files):
                if n.startswith(pre) and (recursive or "/" not in n[len(pre) :]):
                    out.append(SimpleNamespace(name=n, is_directory=False))
            return out

        def get_file_client(self, name: str) -> FileClient:
            return FileClient(name)

        def get_directory_client(self, name: str) -> Any:
            return SimpleNamespace(create_directory=lambda: None)

    class DataLakeServiceClient:
        def __init__(self, account_url: str, credential: Any):
            store.calls.append(("client", account_url, credential))

        @classmethod
        def from_connection_string(cls, conn_str: str) -> DataLakeServiceClient:
            return cls.__new__(cls)

        def get_file_system_client(self, name: str) -> FsClient:
            store.calls.append(("fs", name))
            return FsClient()

    return SimpleNamespace(DataLakeServiceClient=DataLakeServiceClient)


# boto3


class FakeClientError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def fake_boto3(store: Store) -> Any:
    class Paginator:
        def paginate(self, Bucket: str, Prefix: str = "", Delimiter: str | None = None) -> Any:
            keys = [k for k in sorted(store.files) if k.startswith(Prefix)]
            if Delimiter:
                keys = [k for k in keys if Delimiter not in k[len(Prefix) :]]
            # two pages, to exercise pagination
            half = len(keys) // 2
            yield {"Contents": [{"Key": k} for k in keys[:half]]}
            yield {"Contents": [{"Key": k} for k in keys[half:]]}

    class Client:
        def get_paginator(self, name: str) -> Paginator:
            assert name == "list_objects_v2"
            return Paginator()

        def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
            if Key not in store.files:
                raise FakeClientError("404")
            return {}

        def download_file(self, bucket: str, key: str, filename: str) -> None:
            if key not in store.files:
                raise FakeClientError("404")
            with open(filename, "wb") as fh:
                fh.write(store.files[key])

        def upload_file(self, filename: str, bucket: str, key: str) -> None:
            with open(filename, "rb") as fh:
                store.files[key] = fh.read()

        def delete_object(self, Bucket: str, Key: str) -> None:
            store.files.pop(Key, None)

        def copy_object(self, Bucket: str, Key: str, CopySource: dict[str, str]) -> None:
            store.files[Key] = store.files[CopySource["Key"]]

    class Session:
        def __init__(self, **kw: Any):
            store.calls.append(("session", kw))

        def client(self, name: str, **kw: Any) -> Client:
            store.calls.append(("client", name, kw))
            return Client()

    return SimpleNamespace(session=SimpleNamespace(Session=Session))


def blob_bytes(text: str) -> bytes:
    return text.encode("utf-8")


def zipped(name: str, text: str) -> bytes:
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, text)
    return buf.getvalue()
