"""Project bundles: a versioned zip of a jobs folder's jobs, flows, environment files and
script / SQL files, and any data files and docs asked for, with a manifest of their roles
and hashes.

Profiles, data connections, MCP settings and the keyring live in the user's config folder
and are never part of a bundle; a file in the jobs folder whose secret-like keys hold a
literal value (not a `keychain:` / `env:` reference) is left out with a warning, as are
hidden files, `.d365-history/`, `logs/`, `.drafts/`, databases, keys and programs, and
files over the size limit. Importing checks every hash and path first, then writes the
files; a job, flow, environment or script file it replaces is kept as a version
(`.d365-history/`), and a data file that differs is kept unless overwriting is asked for.
"""

from __future__ import annotations

import glob
import hashlib
import io
import json
import re
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from d365tool import __version__
from d365tool.jobs import history

MANIFEST = "d365-bundle.json"
FORMAT = 1
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
CODE_SUFFIXES = (".py", ".cs", ".vb", ".sql")
YAML_SUFFIXES = (".yaml", ".yml")
MANAGED_SUFFIXES = YAML_SUFFIXES + CODE_SUFFIXES
# What the "data files" list offers; `--data` / `--file` take other types too.
DATA_SUFFIXES = (".csv", ".tsv", ".xlsx", ".json", ".xml", ".parquet", ".txt", ".md")
DOC_STEMS = {"readme", "changelog", "changes", "license", "licence", "notes", "notice"}
SKIP_DIRS = {"logs", "data", "out", "output", "staging", "node_modules", "__pycache__"}
# Never bundled, whatever the pattern: run logs and caches (hidden folders, which include
# `.d365-history/` and `.drafts/`, are refused too).
EXCLUDED_DIRS = {"logs", "node_modules", "__pycache__"}
# Files that hold credentials or local settings: never bundled, never imported.
NEVER = {
    "profiles.yaml",
    "connections.yaml",
    "mcp.yaml",
    "history.json",
    ".env",
    "secrets.yaml",
    "secrets.yml",
}
# Databases, keys and certificates with private parts, programs, temporary files.
EXCLUDED_SUFFIXES = {
    ".bak", ".tmp", ".part", ".lock", ".swp",
    ".sqlite", ".sqlite3", ".db", ".wal", ".sqlite-wal", ".sqlite-shm", ".db-wal", ".db-shm",
    ".pem", ".key", ".pfx", ".p12", ".jks", ".keystore", ".kdbx", ".keychain", ".ppk",
    ".exe", ".dll", ".so", ".dylib", ".msi", ".app", ".bat", ".cmd", ".ps1", ".sh", ".pyc",
}  # fmt: skip
# Text files whose `key: value` lines are checked for literal secrets.
CONFIG_SUFFIXES = YAML_SUFFIXES + (".json", ".ini", ".cfg", ".conf", ".properties", ".toml")
PRIVATE_KEY_RE = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
SECRET_KEY_RE = re.compile(
    r"^\s*-?\s*['\"]?([A-Za-z_]*(?:password|passwd|secret|token|api_?key|apikey|private_key|"
    r"client_secret|connection_string|sas)[A-Za-z_]*)['\"]?\s*([:=])\s*(.*?)\s*(?:#.*)?$",
    re.I,
)
SAFE_VALUE_RE = re.compile(r"^(?:keychain:|env:|\$\{|\{|\[|\||>|(?:null|true|false|~)$|$)", re.I)
REF_KEY_SUFFIXES = (
    "_ref",
    "_name",
    "_header",
    "_var",
    "_env",
    "_file",
    "_path",
    "_column",
    "_field",
)
MB = 1024 * 1024
MAX_FILES = 2000
# Job, flow, environment and script files.
MAX_FILE_BYTES = 20 * MB
DEFAULT_MAX_FILE_BYTES = 100 * MB
MAX_TOTAL_BYTES = 512 * MB


class BundleError(ValueError):
    pass


@dataclass
class BundleFile:
    path: str
    sha256: str
    size: int
    kind: str
    role: str


@dataclass
class ExportResult:
    data: bytes
    manifest: dict[str, Any]
    skipped: list[str] = field(default_factory=list)


@dataclass
class ImportResult:
    manifest: dict[str, Any]
    created: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    data_created: list[str] = field(default_factory=list)
    data_replaced: list[str] = field(default_factory=list)
    data_unchanged: list[str] = field(default_factory=list)
    # Data files that already exist with other content: left as they are.
    data_kept: list[str] = field(default_factory=list)
    dry_run: bool = False


@dataclass
class DataFile:
    """A file the export dialog offers as a data file."""

    path: str
    size: int
    role: str
    refused: str | None = None

    @property
    def size_label(self) -> str:
        return size_text(self.size)


def secret_keys(text: str, *, equals: bool = False) -> list[str]:
    """Keys in YAML or JSON text (`equals`: INI-like `key = value` text too) that look like
    secrets and hold a literal value."""
    out = []
    for line in text.splitlines():
        m = SECRET_KEY_RE.match(line)
        if not m or m.group(1).lower().endswith(REF_KEY_SUFFIXES):
            continue
        if m.group(2) == "=" and not equals:
            continue
        value = m.group(3).strip().rstrip(",").strip().strip("'\"").strip()
        if not SAFE_VALUE_RE.match(value):
            out.append(m.group(1))
    return out


def _json_secret_keys(text: str) -> list[str]:
    try:
        doc = json.loads(text)
    except ValueError:
        return secret_keys(text)
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for k, item in v.items():
                if isinstance(item, str) and secret_keys(f"{k}: {json.dumps(item)}"):
                    out.append(str(k))
                else:
                    walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)

    walk(doc)
    return out


def size_text(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    if n < MB:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * MB:
        return f"{n / MB:.1f} MB"
    return f"{n / (1024 * MB):.2f} GB"


def parse_size(text: str) -> int:
    """'100', '100MB', '1.5 GB', '500k' as bytes (a bare number is megabytes)."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmg]?)i?b?\s*", str(text), re.I)
    if not m or float(m.group(1)) <= 0:
        raise BundleError(f"size '{text}': a number of megabytes, e.g. 100 or 250MB or 1GB")
    unit = {"k": 1024, "": MB, "m": MB, "g": 1024 * MB}[m.group(2).lower()]
    return int(float(m.group(1)) * unit)


def is_managed(rel: str) -> bool:
    """Job, flow, environment and script files: replaced on import, keeping a version."""
    return rel.lower().endswith(MANAGED_SUFFIXES)


def _data_role(rel: str) -> str:
    pp = PurePosixPath(rel)
    if pp.suffix.lower() == ".md" or pp.stem.lower() in DOC_STEMS:
        return "doc"
    return "data"


def _kind_of(rel: str, text: str | None) -> str:
    if not is_managed(rel):
        return _data_role(rel)
    if rel.lower().endswith(CODE_SUFFIXES):
        return "script"
    if rel.startswith("environments/"):
        return "environment"
    if text is not None:
        from d365tool.jobs.io import yaml_load

        try:
            data = yaml_load(text)
        except Exception:
            return "yaml"
        if isinstance(data, dict):
            if "job" in data:
                return "job"
            if "flow" in data:
                return "flow"
    return "yaml"


ROLES = {"environment": "env", "yaml": "config"}


def role_of(kind: str) -> str:
    """The manifest role: job, flow, env, script, config, data or doc."""
    return ROLES.get(kind, kind)


def candidates(root: Path) -> list[Path]:
    """Files a bundle of `root` takes: YAML and script / SQL files, outside hidden, log
    and data folders."""
    return _walk(root, MANAGED_SUFFIXES, SKIP_DIRS, skip_never=True)


def _walk(root: Path, suffixes: tuple[str, ...], skip_dirs: set[str], *,
          skip_never: bool) -> list[Path]:  # fmt: skip
    root = root.resolve()
    out: list[Path] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for p in entries:
            if p.name.startswith(".") or p.is_symlink() or len(out) >= MAX_FILES:
                continue
            if p.is_dir():
                if depth < 6 and p.name.lower() not in skip_dirs:
                    walk(p, depth + 1)
            elif p.suffix.lower() in suffixes:
                if not skip_never or (p.name.lower() not in NEVER and not p.name.endswith(".bak")):
                    out.append(p)

    if root.is_dir():
        walk(root, 0)
    return out


def location_refusal(rel: str) -> str | None:
    """Why a folder-relative path is never bundled or imported, from its location and type
    alone (None when it may be)."""
    pp = PurePosixPath(rel)
    for part in pp.parts[:-1]:
        if part.startswith("."):
            return f"in a hidden folder ({part}/); never bundled"
        if part.lower() in EXCLUDED_DIRS:
            return f"in {part}/; run logs and caches are never bundled"
    if pp.name.startswith("."):
        return "a hidden file; never bundled"
    if pp.name.lower() in NEVER:
        return "a settings or credentials file; never bundled"
    suffix = pp.suffix.lower()
    if suffix in EXCLUDED_SUFFIXES or pp.name.lower().endswith(".bak"):
        return f"excluded type ({suffix or pp.name}): databases, keys, programs and " \
            "temporary files are never bundled"  # fmt: skip
    return None


def content_refusal(rel: str, data: bytes) -> str | None:
    """Why a file's content keeps it out of a bundle (a literal secret, a private key)."""
    if PRIVATE_KEY_RE.search(data):
        return "secret-like content (a private key); never bundled"
    low = rel.lower()
    if low.endswith(CONFIG_SUFFIXES):
        text = data.decode("utf-8", errors="replace")
        if low.endswith(".json"):
            keys = _json_secret_keys(text)
        else:
            keys = secret_keys(text, equals=not low.endswith(YAML_SUFFIXES))
        if keys:
            return (
                f"holds a literal secret ({', '.join(sorted(set(keys)))}); "
                "use a keychain: or env: reference"
            )
    return None


def _too_large(size: int, limit: int) -> str:
    return f"larger than the {size_text(limit)} size limit ({size_text(size)})"


def data_files(root: Path, max_file_bytes: int = DEFAULT_MAX_FILE_BYTES) -> list[DataFile]:
    """Data files and docs in `root` (CSV, Excel, JSON, XML, Parquet, text, Markdown) the
    export can add, with the reason any of them would be refused."""
    root = root.resolve()
    out = []
    for p in _walk(root, DATA_SUFFIXES, EXCLUDED_DIRS, skip_never=False):
        rel = p.relative_to(root).as_posix()
        try:
            size = p.stat().st_size
        except OSError:
            continue
        why = location_refusal(rel)
        if why is None and size > max_file_bytes:
            why = _too_large(size, max_file_bytes)
        out.append(DataFile(rel, size, _data_role(rel), why))
    return out


def _clean_rel(text: str) -> str:
    return text.strip().replace("\\", "/").removeprefix("./")


def _outside(rel: str) -> bool:
    pp = PurePosixPath(rel)
    return (
        not rel
        or pp.is_absolute()
        or ".." in pp.parts
        or bool(re.match(r"^[A-Za-z]:", rel))
        or "\x00" in rel
    )


def _expand(root: Path, pattern: str) -> tuple[list[str], bool]:
    """Folder-relative paths a `--data` pattern names, and whether it was a glob."""
    pat = _clean_rel(pattern)
    if _outside(pat):
        raise BundleError(f"{pattern}: outside the jobs folder")
    if not glob.has_magic(pat):
        return [pat], False
    out = []
    for p in sorted(root.glob(pat)):
        if len(out) >= MAX_FILES:
            break
        if p.is_file():
            out.append(p.relative_to(root).as_posix())
    return out, True


def _summarise(skipped: dict[str, str]) -> list[str]:
    """Skip notes, one per file, but one line per excluded folder."""
    out: list[str] = []
    folders: dict[str, list[str]] = {}
    for rel, why in skipped.items():
        if why.startswith("in ") and "/" in rel:
            folders.setdefault(why, []).append(rel)
        else:
            out.append(f"{rel}: {why}")
    for why, rels in folders.items():
        if len(rels) == 1:
            out.append(f"{rels[0]}: {why}")
        else:
            out.append(f"{len(rels)} files ({rels[0]}, ...): {why}")
    return out


def export_bundle(
    root: Path,
    version: str,
    *,
    name: str | None = None,
    only: list[str] | None = None,
    data: list[str] | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> ExportResult:
    """The zip of `root` as bytes. `only`: folder-relative paths to take instead of the
    jobs, flows, environment and script files (any type); `data`: paths or glob patterns
    of data files and docs to add. A file named exactly (in `only`, or a `data` path that
    isn't a pattern) that can't be taken is an error saying why; one a pattern matched is
    skipped with a note."""
    if not VERSION_RE.match(version or ""):
        raise BundleError("The version is MAJOR.MINOR.PATCH, e.g. 1.4.0.")
    root = root.resolve()
    if not root.is_dir():
        raise BundleError(f"{root}: no such folder")
    # rel -> named exactly
    picked: dict[str, bool] = {}
    if only:
        for entry in only:
            if entry.strip():
                picked[_clean_rel(entry)] = True
    else:
        picked.update((p.relative_to(root).as_posix(), False) for p in candidates(root))
    notes: list[str] = []
    for pattern in data or []:
        if not pattern.strip():
            continue
        rels, was_glob = _expand(root, pattern)
        if was_glob and not rels:
            notes.append(f"{pattern}: matched no files")
        for rel in rels:
            picked[rel] = picked.get(rel, False) or not was_glob
    if len(picked) > MAX_FILES:
        raise BundleError(f"More than {MAX_FILES} files; narrow the patterns.")

    refused: dict[str, str] = {}
    skipped: dict[str, str] = {}
    files: list[BundleFile] = []
    bodies: list[tuple[str, bytes]] = []
    total = 0
    for rel, exact in picked.items():
        out = refused if exact else skipped
        p = root.joinpath(*PurePosixPath(rel).parts)
        why = _path_refusal(root, rel, p)
        if why is None:
            limit = min(max_file_bytes, MAX_FILE_BYTES) if is_managed(rel) else max_file_bytes
            try:
                size = p.stat().st_size
                body = p.read_bytes() if size <= limit else b""
            except OSError as e:
                why = f"can't be read ({e.strerror or e})"
            else:
                why = _too_large(size, limit) if size > limit else content_refusal(rel, body)
        if why is not None:
            out[rel] = why
            continue
        total += len(body)
        if total > MAX_TOTAL_BYTES:
            raise BundleError(f"The bundle would be larger than {size_text(MAX_TOTAL_BYTES)}.")
        text = (
            body.decode("utf-8", errors="replace") if rel.lower().endswith(YAML_SUFFIXES) else None
        )
        kind = _kind_of(rel, text)
        files.append(
            BundleFile(rel, hashlib.sha256(body).hexdigest(), len(body), kind, role_of(kind))
        )
        bodies.append((rel, body))
    if refused:
        raise BundleError(
            "Can't bundle " + "; ".join(f"{rel}: {why}" for rel, why in refused.items()) + "."
        )
    if not files:
        raise BundleError("Nothing to bundle: no job, flow or environment files.")
    manifest = {
        "format": FORMAT,
        "name": name or root.name,
        "version": version,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tool": f"d365tool {__version__}",
        "files": [f.__dict__ for f in files],
    }
    buf = io.BytesIO()
    stamp = time.localtime()[:6]
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for rel, body in bodies:
            info = zipfile.ZipInfo(f"files/{rel}", date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, body)
        zf.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
    return ExportResult(buf.getvalue(), manifest, notes + _summarise(skipped))


def _path_refusal(root: Path, rel: str, p: Path) -> str | None:
    if _outside(rel):
        return "outside the jobs folder"
    if p.is_symlink():
        return "a symbolic link; never followed"
    try:
        if not p.resolve().is_relative_to(root):
            return "outside the jobs folder"
    except OSError:
        return "outside the jobs folder"
    why = location_refusal(rel)
    if why is not None:
        return why
    if p.is_dir():
        return "a folder, not a file"
    if not p.is_file():
        return "no such file in the jobs folder"
    return None


def bundle_name(manifest: dict[str, Any]) -> str:
    from d365tool.oscompat import safe_name

    stem = safe_name(f"{manifest.get('name') or 'bundle'}-{manifest.get('version')}", strict=True)
    return f"{stem}.zip"


def _safe_rel(rel: str) -> str:
    pp = PurePosixPath(rel)
    if (
        not rel
        or "\\" in rel
        or "\x00" in rel
        or pp.is_absolute()
        or ".." in pp.parts
        or any(part.startswith(".") for part in pp.parts)
        or re.match(r"^[A-Za-z]:", rel)
    ):
        raise BundleError(f"unsafe path in the bundle: {rel!r}")
    if pp.name.lower() in NEVER:
        raise BundleError(f"{rel}: settings and credential files are never imported")
    why = location_refusal(rel)
    if why is not None:
        raise BundleError(f"{rel}: {why.replace('bundled', 'imported')}")
    return pp.as_posix()


def read_manifest(data: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The manifest and the files of a bundle, every hash and path checked."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise BundleError(f"Not a bundle (zip): {e}") from None
    with zf:
        try:
            manifest = json.loads(zf.read(MANIFEST).decode("utf-8"))
        except KeyError:
            raise BundleError(f"Not a bundle: no {MANIFEST} in the zip.") from None
        except ValueError as e:
            raise BundleError(f"The manifest is not valid JSON: {e}") from None
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BundleError("Unsupported bundle format.")
        entries = manifest.get("files")
        if not isinstance(entries, list) or len(entries) > MAX_FILES:
            raise BundleError("The manifest lists no files (or too many).")
        out: dict[str, bytes] = {}
        total = 0
        for e in entries:
            if not isinstance(e, dict):
                raise BundleError("The manifest lists a file without a path.")
            rel = _safe_rel(str(e.get("path") or ""))
            if rel in out:
                raise BundleError(f"{rel} is in the manifest twice")
            try:
                info = zf.getinfo(f"files/{rel}")
            except KeyError:
                raise BundleError(f"{rel} is in the manifest but not in the zip") from None
            limit = MAX_FILE_BYTES if is_managed(rel) else MAX_TOTAL_BYTES
            if info.file_size > limit:
                raise BundleError(f"{rel} is too large ({size_text(info.file_size)})")
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise BundleError(f"The bundle is larger than {size_text(MAX_TOTAL_BYTES)}.")
            try:
                body = zf.read(info)
            except (zipfile.BadZipFile, OSError, EOFError) as err:
                raise BundleError(f"{rel}: damaged in the zip ({err})") from None
            if hashlib.sha256(body).hexdigest() != str(e.get("sha256")):
                raise BundleError(f"{rel}: content does not match the manifest hash")
            if is_managed(rel):
                try:
                    body.decode("utf-8")
                except UnicodeDecodeError:
                    raise BundleError(f"{rel} is not UTF-8 text") from None
            why = content_refusal(rel, body)
            if why is not None:
                if why.startswith("holds a literal secret"):
                    raise BundleError(f"{rel} holds a literal secret; it is not imported")
                raise BundleError(f"{rel}: {why.replace('bundled', 'imported')}")
            out[rel] = body
    return manifest, out


def _file_hash(path: Path) -> str | None:
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def import_bundle(
    data: bytes, root: Path, *, dry_run: bool = False, overwrite_data: bool = False
) -> ImportResult:
    """Unpack a bundle into `root`. Job, flow, environment and script files it replaces
    are kept as versions; data files and docs that exist with other content are left as
    they are unless `overwrite_data`."""
    from d365tool.jobs.io import write_text_atomic
    from d365tool.oscompat import atomic_write_bytes

    manifest, files = read_manifest(data)
    root = root.resolve()
    res = ImportResult(manifest=manifest, dry_run=dry_run)
    for rel, body in files.items():
        target = root.joinpath(*PurePosixPath(rel).parts)
        if not target.resolve().is_relative_to(root):
            raise BundleError(f"unsafe path in the bundle: {rel!r}")
        for parent in [target, *target.parents]:
            if parent == root:
                break
            if parent.is_symlink():
                raise BundleError(f"{rel}: symbolic links are not followed")
        if target.is_dir():
            raise BundleError(f"{rel}: a folder of that name is in the way")
        for parent in target.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                raise BundleError(f"{rel}: {parent.relative_to(root).as_posix()} is a file")
        if is_managed(rel):
            old = history.snapshot(target)
            if old == body:
                res.unchanged.append(rel)
            else:
                (res.created if old is None else res.replaced).append(rel)
            continue
        have = _file_hash(target) if target.exists() else None
        if have is None:
            res.data_created.append(rel)
        elif have == hashlib.sha256(body).hexdigest():
            res.data_unchanged.append(rel)
        elif overwrite_data:
            res.data_replaced.append(rel)
        else:
            res.data_kept.append(rel)
    if dry_run:
        return res
    note = f"bundle {manifest.get('name') or ''} {manifest.get('version') or ''}".strip()
    with history.source("bundle", note):
        for rel in res.created + res.replaced:
            target = root.joinpath(*PurePosixPath(rel).parts)
            write_text_atomic(target, files[rel].decode("utf-8"), backup=False)
    for rel in res.data_created + res.data_replaced:
        atomic_write_bytes(root.joinpath(*PurePosixPath(rel).parts), files[rel])
    return res
