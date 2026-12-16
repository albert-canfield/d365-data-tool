"""zip and gzip for file sources and destinations."""

from __future__ import annotations

import gzip
import shutil
import zipfile
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

from d365tool.oscompat import safe_name


class ArchiveError(ValueError):
    pass


def compression_of(name: str, declared: str | None) -> str | None:
    """'zip', 'gzip' or None: the declared value, else by the file's extension."""
    if declared:
        return None if declared == "none" else declared
    low = name.lower()
    if low.endswith(".zip"):
        return "zip"
    if low.endswith(".gz"):
        return "gzip"
    return None


def inner_name(name: str, compression: str | None) -> str:
    """The name of the file inside an archive called `name`."""
    base = safe_name(PurePosixPath(name.replace("\\", "/")).name, default="data", max_len=120)
    for ext in (".zip", ".gz", ".gzip"):
        if compression and base.lower().endswith(ext):
            return base[: -len(ext)] or "data"
    return base


def extract(
    archive: Path, compression: str, folder: Path, member: str | None = None
) -> list[tuple[str, Path]]:
    """Unpack into `folder`: (name, path) per file, zip members filtered by `member`."""
    folder.mkdir(parents=True, exist_ok=True)
    if compression == "gzip":
        out = folder / inner_name(archive.name, "gzip")
        try:
            with gzip.open(archive, "rb") as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        except (OSError, EOFError) as e:
            raise ArchiveError(f"{archive.name}: not a gzip file ({e})") from None
        return [(out.name, out)]
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise ArchiveError(f"{archive.name}: not a zip file ({e})") from None
    found: list[tuple[str, Path]] = []
    with zf:
        for i, info in enumerate(zf.infolist()):
            name = info.filename
            if (
                info.is_dir()
                or name.startswith("__MACOSX/")
                or PurePosixPath(name).name.startswith("._")
            ):
                continue
            if member and not (fnmatch(name, member) or fnmatch(PurePosixPath(name).name, member)):
                continue
            # Never trust member paths: extract to a flat, numbered name.
            out = folder / safe_name(f"{i}_{PurePosixPath(name).name}", max_len=120)
            with zf.open(info) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            found.append((name, out))
    return found


def compress(local: Path, compression: str, out: Path, member: str | None = None) -> Path:
    """Pack one file as `out` (zip with `member` as its name inside, or gzip)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if compression == "gzip":
        with local.open("rb") as src, gzip.open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
        return out
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(local, arcname=member or local.name)
    return out
