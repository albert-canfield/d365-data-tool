"""Amazon S3 and S3-compatible stores (boto3, the `s3` extra). Auth: the default AWS
credential chain, an access key with a secret reference, or a named AWS profile."""

from __future__ import annotations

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


def _boto3() -> Any:
    try:
        import boto3
    except ImportError as e:
        raise need_extra("S3", "s3", e) from None
    return boto3


def _errors() -> tuple[type[BaseException], ...]:
    try:
        from botocore.exceptions import BotoCoreError, ClientError

        return (BotoCoreError, ClientError)
    except ImportError:
        return (Exception,)


class S3FileSystem(FileSystem):
    scheme = "s3"
    label = "S3"

    def __init__(self, loc: Location, ctx: StorageContext):
        boto3 = _boto3()
        self.errors = _errors()
        dc = loc.connection
        self.bucket = loc.container or (dc.container if dc else None)
        if not self.bucket:
            raise StorageError("s3: no bucket (s3://bucket/key)")
        skw: dict[str, Any] = {}
        if dc and dc.region:
            skw["region_name"] = dc.region
        if dc and dc.auth == "profile":
            skw["profile_name"] = dc.aws_profile
        if dc and dc.auth == "keys":
            assert dc.password
            skw["aws_access_key_id"] = dc.user
            skw["aws_secret_access_key"] = resolve_secret(dc.password)
        session = boto3.session.Session(**skw)
        ckw: dict[str, Any] = {}
        if dc and dc.endpoint_url:
            ckw["endpoint_url"] = dc.endpoint_url
        self.s3 = session.client("s3", **ckw)

    def url(self, path: str) -> str:
        return f"s3://{self.bucket}/{path.lstrip('/')}"

    def list(self, folder: str, recursive: bool = False) -> list[str]:
        prefix = folder.strip("/")
        prefix = prefix + "/" if prefix else ""
        out: list[str] = []
        kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
        if not recursive:
            kw["Delimiter"] = "/"
        try:
            for page in self.s3.get_paginator("list_objects_v2").paginate(**kw):
                out += [o["Key"] for o in page.get("Contents", []) if not o["Key"].endswith("/")]
        except self.errors as e:
            raise StorageError(f"{self.url(prefix)}: {e}") from None
        return out

    def exists(self, path: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=path.lstrip("/"))
            return True
        except self.errors as e:
            code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise StorageError(f"{self.url(path)}: {e}") from None

    def download(self, path: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.s3.download_file(self.bucket, path.lstrip("/"), str(local))
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def upload(self, local: Path, path: str) -> None:
        try:
            self.s3.upload_file(str(local), self.bucket, path.lstrip("/"))
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def delete(self, path: str) -> None:
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=path.lstrip("/"))
        except self.errors as e:
            raise StorageError(f"{self.url(path)}: {e}") from None

    def copy(self, src: str, dst: str) -> None:
        try:
            self.s3.copy_object(
                Bucket=self.bucket,
                Key=dst.lstrip("/"),
                CopySource={"Bucket": self.bucket, "Key": src.lstrip("/")},
            )
        except self.errors as e:
            raise StorageError(f"{self.url(src)} -> {dst}: {e}") from None
