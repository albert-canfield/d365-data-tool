"""Versions of job, flow, environment and script files: every save keeps the content it
replaces.

A folder with tracked files gets a `.d365-history/` folder next to them:

    .d365-history/blobs/<sha256>.gz   one gzip per distinct content (shared in the folder)
    .d365-history/<file name>.json    the file's versions, oldest first

A save records the content it replaces (unless that is already the latest version) and the
new content, each with where the change came from (`designer`, `code`, `mcp`, `import`...).
Untagged versions beyond the retention setting are pruned; tagged versions never are.
Recording never makes a save fail: problems are logged and the save goes on.
"""

from __future__ import annotations

import contextvars
import difflib
import gzip
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from d365tool.oscompat import atomic_write_text, replace_file, unlink_file
from d365tool.store import formats

log = logging.getLogger(__name__)

HISTORY_DIR = ".d365-history"
INDEX_FORMAT = 1
BLOBS = "blobs"
DEFAULT_KEEP = 100
MAX_KEEP = 10_000
TRACKED_SUFFIXES = (".yaml", ".yml", ".py", ".cs", ".vb")
SKIP_PARENTS = {".drafts", HISTORY_DIR}
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}$")
MAX_NOTE = 500
SOURCE_LABELS = {
    "designer": "Designer",
    "code": "Code view",
    "mapping": "Mapping editor",
    "wizard": "Load wizard",
    "mcp": "MCP client",
    "import": "SSIS import",
    "bundle": "Bundle import",
    "restore": "Restore",
    "cli": "Command line",
    "scripts": "Script editor",
    "original": "Before tracking",
    "external": "Changed outside the app",
    "save": "Save",
}

_source: contextvars.ContextVar[tuple[str, str | None]] = contextvars.ContextVar(
    "d365_history_source", default=("save", None)
)
_lock = threading.RLock()


class HistoryError(ValueError):
    """An unknown version, a bad tag, or a file that has no history."""


@dataclass
class Version:
    id: int
    time: float
    size: int
    hash: str
    source: str
    tag: str | None = None
    note: str | None = None

    @property
    def label(self) -> str:
        return f"v{self.id}"

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)


@dataclass
class Settings:
    keep: int = DEFAULT_KEEP
    enabled: bool = True


# where the change comes from


@contextmanager
def source(name: str, note: str | None = None) -> Iterator[None]:
    """Saves inside the block are recorded as coming from `name` (with an optional note)."""
    token = _source.set((name, note))
    try:
        yield
    finally:
        _source.reset(token)


def current_source() -> tuple[str, str | None]:
    return _source.get()


# settings


def settings_path() -> Path:
    from d365tool.config import home_dir

    return home_dir() / "history.json"


def load_settings() -> Settings:
    s = Settings()
    try:
        raw = json.loads(settings_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            s.keep = _clamp_keep(raw.get("keep", s.keep))
            s.enabled = raw.get("enabled", True) is not False
    except (OSError, ValueError):
        pass
    env = os.environ.get("D365TOOL_HISTORY_KEEP")
    if env:
        try:
            s.keep = _clamp_keep(int(env))
        except ValueError:
            pass
    if os.environ.get("D365TOOL_HISTORY", "").lower() in ("0", "off", "false", "no"):
        s.enabled = False
    return s


def save_settings(s: Settings) -> None:
    data = {"keep": _clamp_keep(s.keep), "enabled": bool(s.enabled)}
    atomic_write_text(settings_path(), json.dumps(data, indent=2) + "\n")


def _clamp_keep(v: Any) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return DEFAULT_KEEP
    return max(1, min(n, MAX_KEEP))


# one file's versions


def tracked(path: Path) -> bool:
    """Whether saves of `path` are versioned (YAML and script files outside drafts and
    history)."""
    return path.suffix.lower() in TRACKED_SUFFIXES and path.parent.name not in SKIP_PARENTS


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FileHistory:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.dir = self.path.parent / HISTORY_DIR
        self.index_path = self.dir / f"{self.path.name}.json"

    # reading

    def versions(self) -> list[Version]:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            log.warning("unreadable history index %s: %s", self.index_path, e)
            return []
        out = []
        for v in raw.get("versions") or []:
            try:
                out.append(
                    Version(
                        id=int(v["id"]),
                        time=float(v["time"]),
                        size=int(v["size"]),
                        hash=str(v["hash"]),
                        source=str(v.get("source") or "save"),
                        tag=v.get("tag") or None,
                        note=v.get("note") or None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _next_id(self, versions: list[Version]) -> int:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            n = int(raw.get("next") or 0)
        except (OSError, ValueError, AttributeError):
            n = 0
        return max([n, *(v.id + 1 for v in versions), 1])

    def get(self, ref: str | int) -> Version:
        """A version by number (`3` or `v3`), tag, hash prefix, or `latest` / `previous`."""
        versions = self.versions()
        if not versions:
            raise HistoryError(f"{self.path.name} has no saved versions yet")
        text = str(ref).strip()
        low = text.lower()
        if low in ("latest", "last", "head"):
            return versions[-1]
        if low in ("previous", "prev"):
            return self.previous(versions)
        m = re.fullmatch(r"v?(\d+)", low)
        if m:
            n = int(m.group(1))
            for v in versions:
                if v.id == n:
                    return v
        for v in versions:
            if v.tag and v.tag.lower() == low:
                return v
        if len(low) >= 6 and re.fullmatch(r"[0-9a-f]+", low):
            hits = [v for v in versions if v.hash.startswith(low)]
            if hits:
                return hits[-1]
        raise HistoryError(f"{self.path.name}: no version '{text}' (see the history list)")

    def previous(self, versions: list[Version] | None = None) -> Version:
        """The newest version whose content differs from the file on disk."""
        versions = versions if versions is not None else self.versions()
        if not versions:
            raise HistoryError(f"{self.path.name} has no saved versions yet")
        cur = self.current_hash()
        for v in reversed(versions):
            if v.hash != cur:
                return v
        raise HistoryError(f"{self.path.name}: no earlier version than the current file")

    def current_hash(self) -> str | None:
        try:
            return digest(self.path.read_bytes())
        except OSError:
            return None

    def blob_path(self, h: str) -> Path:
        return self.dir / BLOBS / f"{h}.gz"

    def read(self, v: Version) -> bytes:
        try:
            data = gzip.decompress(self.blob_path(v.hash).read_bytes())
        except (OSError, EOFError, gzip.BadGzipFile) as e:
            raise HistoryError(f"{self.path.name} {v.label}: content is missing ({e})") from e
        if digest(data) != v.hash:
            raise HistoryError(f"{self.path.name} {v.label}: content does not match its hash")
        return data

    def text(self, ref: str | int | Version) -> str:
        """Text of a version, or of the file on disk for `current`."""
        if isinstance(ref, Version):
            return self.read(ref).decode("utf-8", errors="replace")
        if str(ref).strip().lower() in ("current", "file", ""):
            try:
                return self.path.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                raise HistoryError(f"{self.path.name}: {e}") from e
        return self.read(self.get(ref)).decode("utf-8", errors="replace")

    # writing

    def _write_index(self, versions: list[Version], next_id: int) -> None:
        formats.require_writable(self.index_path, INDEX_FORMAT, "version history")
        data = {
            "format": INDEX_FORMAT,
            "file": self.path.name,
            "next": next_id,
            "versions": [{k: v for k, v in asdict(x).items() if v is not None} for x in versions],
        }
        atomic_write_text(self.index_path, json.dumps(data, indent=1) + "\n")

    def _put_blob(self, data: bytes, h: str) -> None:
        target = self.blob_path(h)
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".blob.", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(gzip.compress(data, mtime=0))
                fh.flush()
                os.fsync(fh.fileno())
            replace_file(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def record(
        self,
        data: bytes,
        source: str,
        note: str | None = None,
        *,
        at: float | None = None,
        keep: int | None = None,
    ) -> Version | None:
        """Add `data` as the newest version (nothing when it already is)."""
        with _lock:
            versions = self.versions()
            h = digest(data)
            if versions and versions[-1].hash == h:
                return None
            self._put_blob(data, h)
            nid = self._next_id(versions)
            v = Version(
                id=nid,
                time=at if at is not None else time.time(),
                size=len(data),
                hash=h,
                source=source,
                note=(note or "")[:MAX_NOTE] or None,
            )
            versions.append(v)
            dropped = _prune(versions, keep if keep is not None else load_settings().keep)
            self._write_index(versions, nid + 1)
            if dropped:
                gc_blobs(self.dir)
            return v

    def tag(self, ref: str | int, name: str | None, note: str | None = None) -> Version:
        """Name a version (an empty name removes the tag); tagged versions are never pruned."""
        with _lock:
            versions = self.versions()
            target = self.get(ref)
            name = (name or "").strip() or None
            if name is not None:
                if not TAG_RE.match(name):
                    raise HistoryError(
                        "A tag is 1-60 letters, digits, spaces, '.', '_' or '-', "
                        "starting with a letter or digit."
                    )
                if re.fullmatch(r"v?\d+", name.lower()) or name.lower() in (
                    "latest",
                    "previous",
                    "current",
                ):
                    raise HistoryError(f"'{name}' would be read as a version number; pick a name")
                for v in versions:
                    if v.tag and v.tag.lower() == name.lower() and v.id != target.id:
                        raise HistoryError(f"{v.label} already has the tag '{v.tag}'")
            for v in versions:
                if v.id == target.id:
                    v.tag = name
                    if note is not None:
                        v.note = note.strip()[:MAX_NOTE] or None
                    target = v
            self._write_index(versions, self._next_id(versions))
            return target

    def prune(self, keep: int) -> int:
        with _lock:
            versions = self.versions()
            dropped = _prune(versions, _clamp_keep(keep))
            if dropped:
                self._write_index(versions, self._next_id(versions))
                gc_blobs(self.dir)
            return dropped


def _prune(versions: list[Version], keep: int) -> int:
    """Drop the oldest untagged versions beyond `keep` (in place); the newest stays."""
    untagged = [v for v in versions[:-1] if not v.tag]
    extra = len([v for v in versions if not v.tag]) - keep
    if extra <= 0:
        return 0
    drop = {v.id for v in untagged[:extra]}
    versions[:] = [v for v in versions if v.id not in drop]
    return len(drop)


def gc_blobs(folder: Path) -> int:
    """Delete blobs in a history folder that no index refers to."""
    used: set[str] = set()
    for idx in folder.glob("*.json"):
        try:
            raw = json.loads(idx.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0  # unsure what is in use: keep everything
        used |= {str(v.get("hash")) for v in raw.get("versions") or [] if isinstance(v, dict)}
    n = 0
    for blob in (folder / BLOBS).glob("*.gz"):
        if blob.name[:-3] not in used:
            try:
                unlink_file(blob)
                n += 1
            except OSError:
                pass
    return n


# hooks used by the save paths


def record_change(path: Path, old: bytes | None, new: bytes, src: str | None = None) -> None:
    """After `path` changed from `old` to `new`: keep both as versions.

    The old content is added when the history does not end with it (a file saved for the
    first time since tracking began, or changed outside the app)."""
    if old is None or old == new or not tracked(path):
        return
    try:
        s = load_settings()
        if not s.enabled:
            return
        name, note = current_source()
        if src:
            name = src
        fh = FileHistory(path)
        with _lock:
            versions = fh.versions()
            if not versions or versions[-1].hash != digest(old):
                fh.record(old, "external" if versions else "original", keep=s.keep)
            fh.record(new, name, note, keep=s.keep)
    except Exception as e:  # never fail the save
        log.warning("could not record a version of %s: %s", path, e)


def snapshot(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


@contextmanager
def tracking(path: Path, src: str | None = None) -> Iterator[None]:
    """Record a version for a file the block writes (when it replaced older content)."""
    old = snapshot(path)
    yield
    new = snapshot(path)
    if new is not None:
        record_change(path, old, new, src)


def rename(old: Path, new: Path) -> None:
    """Move a file's versions with it after a rename (the blobs too when the folder
    changes). Never fails the rename: problems are logged."""
    try:
        src, dst = FileHistory(old), FileHistory(new)
        with _lock:
            versions = src.versions()
            if not versions or dst.versions():
                return
            if src.dir == dst.dir:
                dst._write_index(versions, src._next_id(versions))
            else:
                for v in versions:
                    dst._put_blob(src.read(v), v.hash)
                dst._write_index(versions, src._next_id(versions))
            unlink_file(src.index_path)
            if src.dir != dst.dir:
                gc_blobs(src.dir)
    except Exception as e:
        log.warning("could not move the history of %s to %s: %s", old, new, e)


def restore(path: Path, ref: str | int) -> Version:
    """Write a version back to the file; the restore is itself recorded as a version."""
    from d365tool.jobs.io import write_text_atomic

    fh = FileHistory(path)
    v = fh.get(ref)
    text = fh.read(v).decode("utf-8")
    if fh.current_hash() == v.hash:
        raise HistoryError(f"{path.name} already has the content of {v.label}")
    with source("restore", f"from {v.label}" + (f" ({v.tag})" if v.tag else "")):
        write_text_atomic(path, text, backup=True)
    return fh.versions()[-1]


# diffs


def unified(path: Path, a: str | int | None = None, b: str | int | None = None) -> str:
    """Unified diff of version `a` (default: the previous one) and `b` (default: the file)."""
    fh = FileHistory(path)
    va: Any = fh.get(a) if a not in (None, "") else fh.previous()
    old = fh.text(va)
    new = fh.text(b if b not in (None, "") else "current")
    la = va.label
    lb = "current" if b in (None, "", "current") else fh.get(b).label  # type: ignore[arg-type]
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"{path.name} ({la})",
            tofile=f"{path.name} ({lb})",
        )
    )


@dataclass
class DiffRow:
    kind: str  # same, change, add, del, gap
    left_no: int | None
    left: str
    right_no: int | None
    right: str


def side_by_side(old: str, new: str, context: int = 3) -> list[DiffRow]:
    """Rows for a two-column diff; unchanged runs longer than 2 x `context` are folded into
    a `gap` row."""
    a, b = old.splitlines(), new.splitlines()
    rows: list[DiffRow] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            n = i2 - i1
            if n > 2 * context + 1:
                for k in range(context):
                    rows.append(DiffRow("same", i1 + k + 1, a[i1 + k], j1 + k + 1, b[j1 + k]))
                rows.append(DiffRow("gap", None, f"{n - 2 * context} unchanged lines", None, ""))
                for k in range(n - context, n):
                    rows.append(DiffRow("same", i1 + k + 1, a[i1 + k], j1 + k + 1, b[j1 + k]))
            else:
                for k in range(n):
                    rows.append(DiffRow("same", i1 + k + 1, a[i1 + k], j1 + k + 1, b[j1 + k]))
            continue
        left = list(range(i1, i2))
        right = list(range(j1, j2))
        for k in range(max(len(left), len(right))):
            li = left[k] if k < len(left) else None
            ri = right[k] if k < len(right) else None
            kind = "change" if li is not None and ri is not None else "del" if ri is None else "add"
            rows.append(
                DiffRow(
                    kind,
                    li + 1 if li is not None else None,
                    a[li] if li is not None else "",
                    ri + 1 if ri is not None else None,
                    b[ri] if ri is not None else "",
                )
            )
    if all(r.kind in ("same", "gap") for r in rows):
        return []
    return rows
