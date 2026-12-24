"""File actions (copy / move / delete) between any two locations, for a job's `post:`
list. Independent of the data flow, so a control-flow step can reuse it."""

from __future__ import annotations

import posixpath
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from d365tool.connectors.storage import (
    FileSystem,
    StorageContext,
    has_wildcard,
    is_remote,
    open_location,
)
from d365tool.oscompat import safe_name


class TransferError(Exception):
    pass


def _name(path: str) -> str:
    return posixpath.basename(path.replace("\\", "/").rstrip("/"))


def _between(src_fs: FileSystem, src: str, dst_fs: FileSystem, dst: str, *, move: bool) -> None:
    if src_fs is dst_fs:
        if move:
            src_fs.move(src, dst)
        else:
            src_fs.copy(src, dst)
        return
    with tempfile.TemporaryDirectory(prefix="d365-xfer-", ignore_cleanup_errors=True) as tmp:
        local = Path(tmp) / safe_name(_name(src), default="file", max_len=120)
        src_fs.download(src, local)
        dst_fs.upload(local, dst)
    if move:
        src_fs.delete(src)


def run_action(
    a: Any,
    ctx: StorageContext,
    resolve: Callable[[str], Path] | None = None,
    *,
    dry_run: bool = False,
) -> list[str]:
    """Do (or, in a dry run, describe) one `FileAction`; returns one line per file. A real
    run that would change a file through a read-only data connection is refused first."""
    from d365tool import writeguard

    lines: list[str] = []
    ro = writeguard.read_only_connections(writeguard.write_connections(a))
    if ro and not dry_run:
        raise TransferError(writeguard.read_only_refusal(ro[0]))
    lines += [f"a real run is refused: {writeguard.connection_note(n)}" for n in ro]
    src_fs, src_path = open_location(a.from_, a.connection, ctx)
    matches = src_fs.glob(src_path)
    if not matches:
        if a.missing_policy() == "error":
            raise TransferError(f"nothing matches '{a.from_}'")
        return lines + [f"{a.action} {a.from_}: no matching file, nothing to do"]
    pre = "would " if dry_run else ""
    if a.action == "delete":
        for m in matches:
            if not dry_run:
                src_fs.delete(m)
            lines.append(f"{pre}delete {src_fs.url(m)}")
        return lines
    if not a.to:
        raise TransferError(f"{a.action} needs `to`")
    to_conn = a.to_connection or (a.connection if not is_remote(a.to) else None)
    dst_fs, dst_path = open_location(a.to, to_conn, ctx)
    into_folder = a.to.endswith(("/", "\\")) or has_wildcard(src_path) or len(matches) > 1
    move = a.action in ("move", "rename")
    verb = "move" if move else "copy"
    policy = a.exists_policy()
    for m in matches:
        target = dst_fs.join(dst_path.rstrip("/\\"), _name(m)) if into_folder else dst_path
        if dst_fs.exists(target):
            if policy == "skip":
                lines.append(f"skip {src_fs.url(m)}: {dst_fs.url(target)} exists")
                continue
            if policy == "error":
                msg = f"{dst_fs.url(target)} exists (set if_exists: overwrite or skip)"
                if dry_run:
                    lines.append(f"would fail: {msg}")
                    continue
                raise TransferError(msg)
            if not dry_run and move and src_fs is dst_fs and src_fs.scheme in ("ftp", "abfss"):
                dst_fs.delete(target)
        if not dry_run:
            _between(src_fs, m, dst_fs, target, move=move)
        lines.append(f"{pre}{verb} {src_fs.url(m)} -> {dst_fs.url(target)}")
    return lines
