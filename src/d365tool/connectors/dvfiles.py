"""Download Dataverse file and image columns, and note attachments, to a file location.

- File columns: `InitializeFileBlocksDownload` gives the size and name; files up to
  `SINGLE_MAX` come with one `GET <set>(<id>)/<column>/$value`, larger ones in
  `DownloadBlock` blocks of `BLOCK` bytes written straight to disk (when the file is kept
  outside file storage, `IsChunkingSupported` is false and the whole file is one block).
  https://learn.microsoft.com/power-apps/developer/data-platform/file-column-data#download-files
- Image columns: `GET <set>(<id>)/<column>/$value?size=full` (full-size image); a column
  that doesn't keep full-size images answers 204 and the thumbnail is saved instead.
  https://learn.microsoft.com/power-apps/developer/data-platform/image-column-data#download-images
- Notes (annotation): `documentbody` (base64) read per note.

One output row per downloaded value: record id, column, file name, size, MIME type, where
it was saved and a status (saved, thumbnail, exists, would_download, empty, failed).
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from d365tool.client import DataverseClient, DataverseError
from d365tool.metadata.models import EntityMeta
from d365tool.oscompat import atomic_output, atomic_write_bytes, safe_name

FILES_COLUMNS = (
    "record_id",
    "entity",
    "column",
    "file_name",
    "size",
    "mime_type",
    "saved_path",
    "status",
    "error",
)
SINGLE_MAX = 16 * 1024 * 1024
BLOCK = 4 * 1024 * 1024
NOTE_ENTITY = "annotation"
NOTE_COLUMN = "documentbody"
DEFAULT_TEMPLATE = "{entity}/{id}/{column}/{file_name}"

# (local file, path relative to the target) -> where it was saved.
SaveFn = Callable[[Path, str], Awaitable[str]]
ExistsFn = Callable[[str], Awaitable[bool]]


class FilesError(ValueError):
    pass


@dataclass
class FilesResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    records: int = 0
    requests: int = 0
    bytes: int = 0


def file_columns(meta: EntityMeta, columns: list[str]) -> list[str]:
    """The columns to download, checked against metadata."""
    if meta.logical_name == NOTE_ENTITY:
        cols = [c.lower() for c in columns] or [NOTE_COLUMN]
        if cols != [NOTE_COLUMN]:
            raise FilesError("annotation: the only downloadable column is documentbody")
        return cols
    if not columns:
        cols = [a.logical_name for a in meta.attributes.values() if a.is_file or a.is_image]
        if not cols:
            raise FilesError(f"{meta.logical_name} has no file or image columns")
        return sorted(cols)
    out = []
    for c in columns:
        a = meta.attribute(c)
        if a is None:
            raise FilesError(f"{meta.logical_name} has no column '{c}'")
        if not (a.is_file or a.is_image):
            raise FilesError(f"{a.logical_name} is not a file or image column")
        out.append(a.logical_name)
    return out


def _presence(meta: EntityMeta, col: str) -> list[str]:
    """Columns to read so empty values are skipped without a download."""
    if meta.logical_name == NOTE_ENTITY:
        return ["filename", "mimetype", "filesize", "isdocument"]
    a = meta.attributes[col]
    if a.is_image:
        return [f"{col}id"] if meta.attribute(f"{col}id") else []
    extra = [f"{col}_name"] if meta.attribute(f"{col}_name") else []
    return [col, *extra]


def _has_value(meta: EntityMeta, col: str, rec: dict[str, Any]) -> bool:
    if meta.logical_name == NOTE_ENTITY:
        return rec.get("isdocument") is not False and bool(
            rec.get("filename") or rec.get("filesize")
        )
    keys = _presence(meta, col)
    if not keys:
        return True
    return rec.get(keys[0]) not in (None, "")


def target_path(template: str, meta: EntityMeta, rid: str, col: str, name: str) -> str:
    parts = {
        "entity": safe_name(meta.logical_name),
        "id": rid,
        "column": safe_name(col),
        "file_name": safe_name(name, default="file"),
    }
    try:
        rel = template.format(**parts)
    except (KeyError, IndexError, ValueError) as e:
        raise FilesError(
            f"path template {template!r}: {e}; use {{entity}}, {{id}}, {{column}}, {{file_name}}"
        ) from None
    return "/".join(p for p in rel.replace("\\", "/").split("/") if p not in ("", ".", ".."))


def inject_attributes(fetchxml: str, names: list[str]) -> tuple[str, str]:
    """FetchXML with `names` added to the root entity; returns (xml, entity name)."""
    root = ET.fromstring(fetchxml)
    ent = root.find("entity")
    if ent is None:
        raise FilesError("FetchXML has no <entity>")
    if ent.find("all-attributes") is None:
        have = {a.get("name", "").lower() for a in ent.findall("attribute")}
        for n in names:
            if n.lower() not in have:
                ET.SubElement(ent, "attribute", {"name": n})
    return ET.tostring(root, encoding="unicode"), ent.get("name", "")


async def list_records(
    client: DataverseClient,
    meta: EntityMeta,
    columns: list[str],
    *,
    filter: str | None = None,
    fetchxml: str | None = None,
    top: int | None = None,
) -> list[dict[str, Any]]:
    pk = meta.primary_id_attribute
    want = list(dict.fromkeys([pk, *(c for col in columns for c in _presence(meta, col))]))
    if fetchxml:
        xml, name = inject_attributes(fetchxml, want)
        if name.lower() != meta.logical_name:
            raise FilesError(f"FetchXML reads {name}, not {meta.logical_name}")
        out: list[dict[str, Any]] = []
        async for page in client.fetchxml(meta.entity_set_name, xml):
            out.extend(page)
            if top is not None and len(out) >= top:
                return out[:top]
        return out
    params: dict[str, Any] = {"$select": ",".join(want)}
    flt = filter
    if meta.logical_name == NOTE_ENTITY:
        flt = f"isdocument eq true and ({flt})" if flt else "isdocument eq true"
    if flt:
        params["$filter"] = flt
    return [r async for r in client.iter_records(meta.entity_set_name, params, top=top)]


def _ext_name(col: str, mime: str | None) -> str:
    ext = mimetypes.guess_extension(mime or "") or ".bin"
    return f"{col}{ext}"


async def _get_bytes(client: DataverseClient, path: str) -> tuple[int, dict[str, str], bytes]:
    resp = await client.request("GET", path, headers={"Accept": "*/*"})
    return resp.status_code, dict(resp.headers), resp.content


async def _download_file(
    client: DataverseClient, meta: EntityMeta, rid: str, col: str, local: Path
) -> tuple[str, str | None, int, int]:
    """(file name, mime, size, requests) of a file column value written to `local`."""
    init = await client.invoke_action(
        "InitializeFileBlocksDownload",
        {
            "Target": {
                "@odata.type": f"Microsoft.Dynamics.CRM.{meta.logical_name}",
                meta.primary_id_attribute: rid,
            },
            "FileAttributeName": col,
        },
    )
    size = int(init.get("FileSizeInBytes") or 0)
    name = str(init.get("FileName") or col)
    requests = 1
    if size <= SINGLE_MAX:
        _, headers, data = await _get_bytes(client, f"{meta.entity_set_name}({rid})/{col}/$value")
        atomic_write_bytes(local, data)
        return name, headers.get("mimetype"), len(data), requests + 1
    token = init["FileContinuationToken"]
    block = BLOCK if init.get("IsChunkingSupported", True) else size
    written = 0
    with atomic_output(local) as part:
        with part.open("wb") as fh:
            for offset in range(0, size, block):
                got = await client.invoke_action(
                    "DownloadBlock",
                    {"Offset": offset, "BlockLength": block, "FileContinuationToken": token},
                )
                requests += 1
                chunk = base64.b64decode(got.get("Data") or "")
                fh.write(chunk)
                written += len(chunk)
        if written != size:
            raise FilesError(f"downloaded {written} of {size} bytes")
    return name, mimetypes.guess_type(name)[0], size, requests


async def _download_image(
    client: DataverseClient, meta: EntityMeta, rid: str, col: str, local: Path
) -> tuple[str, str | None, int, int, bool]:
    """(file name, mime, size, requests, full size) of an image column value."""
    base = f"{meta.entity_set_name}({rid})/{col}/$value"
    status, headers, data = await _get_bytes(client, base + "?size=full")
    requests, full = 1, True
    if status == 204 or not data:
        status, headers, data = await _get_bytes(client, base)
        requests, full = 2, False
    if status == 204 or not data:
        return "", None, 0, requests, full
    atomic_write_bytes(local, data)
    mime = headers.get("mimetype") or headers.get("content-type")
    name = headers.get("x-ms-file-name") or _ext_name(col, mime)
    return name, mime, len(data), requests, full


async def _download_note(
    client: DataverseClient, meta: EntityMeta, rid: str, rec: dict[str, Any], local: Path
) -> tuple[str, str | None, int, int]:
    data = await client.get(f"{meta.entity_set_name}({rid})", {"$select": NOTE_COLUMN})
    raw = base64.b64decode(data.get(NOTE_COLUMN) or "")
    atomic_write_bytes(local, raw)
    return str(rec.get("filename") or "note.bin"), rec.get("mimetype"), len(raw), 1


async def download_files(
    client: DataverseClient,
    meta: EntityMeta,
    records: list[dict[str, Any]],
    columns: list[str],
    *,
    save: SaveFn | None,
    exists: ExistsFn | None = None,
    template: str = DEFAULT_TEMPLATE,
    overwrite: bool = True,
    concurrency: int = 4,
    gate: Callable[[], Awaitable[None]] | None = None,
) -> FilesResult:
    """Download every non-empty value; `save=None` lists them only (dry run)."""
    pk = meta.primary_id_attribute
    res = FilesResult(records=len(records))
    sem = asyncio.Semaphore(max(1, concurrency))
    todo = [(rec, col) for rec in records for col in columns if _has_value(meta, col, rec)]
    rows: list[dict[str, Any] | None] = [None] * len(todo)

    async def one(i: int, rec: dict[str, Any], col: str) -> None:
        rid = str(rec.get(pk) or "").lower()
        row: dict[str, Any] = {
            "record_id": rid,
            "entity": meta.logical_name,
            "column": col,
            "file_name": rec.get(f"{col}_name") or rec.get("filename"),
            "size": rec.get("filesize"),
            "mime_type": rec.get("mimetype"),
            "saved_path": None,
            "status": "would_download",
            "error": None,
        }
        rows[i] = row
        if save is None:
            return
        async with sem:
            if gate is not None:
                await gate()
            with tempfile.TemporaryDirectory(prefix="d365files-") as tmp:
                local = Path(tmp) / "data"
                try:
                    full = True
                    if meta.logical_name == NOTE_ENTITY:
                        name, mime, size, n = await _download_note(client, meta, rid, rec, local)
                    elif meta.attributes[col].is_image:
                        name, mime, size, n, full = await _download_image(
                            client, meta, rid, col, local
                        )
                    else:
                        name, mime, size, n = await _download_file(client, meta, rid, col, local)
                    res.requests += n
                    if not name:
                        row["status"] = "empty"
                        return
                    row.update(file_name=name, mime_type=mime or row["mime_type"], size=size)
                    rel = target_path(template, meta, rid, col, name)
                    if not overwrite and exists is not None and await exists(rel):
                        row["status"] = "exists"
                        row["saved_path"] = rel
                        return
                    row["saved_path"] = await save(local, rel)
                    row["status"] = "saved" if full else "thumbnail"
                    res.bytes += size
                except DataverseError as e:
                    row["status"], row["error"] = "failed", e.message[:500]
                except (OSError, FilesError, ValueError) as e:
                    row["status"], row["error"] = "failed", str(e)[:500]

    await asyncio.gather(*(one(i, rec, col) for i, (rec, col) in enumerate(todo)))
    res.rows = [r for r in rows if r is not None]
    return res
