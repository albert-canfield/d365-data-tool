"""Project bundles: a versioned zip of a jobs folder's jobs, flows, environment files and
script / SQL files, with a manifest of their hashes.

Profiles, data connections, MCP settings and the keyring live in the user's config folder
and are never part of a bundle; a file in the jobs folder whose secret-like keys hold a
literal value (not a `keychain:` / `env:` reference) is left out with a warning. Importing
checks every hash and path first, then writes the files; a file it replaces is kept as a
version (`.d365-history/`).
"""

from __future__ import annotations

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
SKIP_DIRS = {"logs", "data", "out", "output", "staging", "node_modules", "__pycache__"}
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
SECRET_KEY_RE = re.compile(
    r"^\s*-?\s*['\"]?([A-Za-z_]*(?:password|passwd|secret|token|api_?key|apikey|private_key|"
    r"client_secret|connection_string|sas)[A-Za-z_]*)['\"]?\s*:\s*(.*?)\s*(?:#.*)?$",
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
MAX_FILES = 2000
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024


class BundleError(ValueError):
    pass


@dataclass
class BundleFile:
    path: str
    sha256: str
    size: int
    kind: str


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
    dry_run: bool = False


def secret_keys(text: str) -> list[str]:
    """Keys in YAML text that look like secrets and hold a literal value."""
    out = []
    for line in text.splitlines():
        m = SECRET_KEY_RE.match(line)
        if not m or m.group(1).lower().endswith(REF_KEY_SUFFIXES):
            continue
        value = m.group(2).strip().strip("'\"").strip()
        if not SAFE_VALUE_RE.match(value):
            out.append(m.group(1))
    return out


def _kind_of(rel: str, text: str | None) -> str:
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


def candidates(root: Path) -> list[Path]:
    """Files a bundle of `root` takes: YAML and script / SQL files, outside hidden, log
    and data folders."""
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
                if depth < 6 and p.name.lower() not in SKIP_DIRS:
                    walk(p, depth + 1)
            elif p.suffix.lower() in YAML_SUFFIXES + CODE_SUFFIXES:
                if p.name.lower() not in NEVER and not p.name.endswith(".bak"):
                    out.append(p)

    if root.is_dir():
        walk(root, 0)
    return out


def export_bundle(
    root: Path, version: str, *, name: str | None = None, only: list[str] | None = None
) -> ExportResult:
    """The zip of `root` as bytes. `only`: folder-relative paths to take (default: all)."""
    if not VERSION_RE.match(version or ""):
        raise BundleError("The version is MAJOR.MINOR.PATCH, e.g. 1.4.0.")
    root = root.resolve()
    wanted = {p.strip().replace("\\", "/") for p in only} if only else None
    files: list[BundleFile] = []
    skipped: list[str] = []
    buf = io.BytesIO()
    total = 0
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in candidates(root):
            rel = p.relative_to(root).as_posix()
            if wanted is not None and rel not in wanted:
                continue
            try:
                data = p.read_bytes()
            except OSError as e:
                skipped.append(f"{rel}: {e}")
                continue
            if len(data) > MAX_FILE_BYTES:
                skipped.append(f"{rel}: larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
                continue
            text = data.decode("utf-8", errors="replace")
            keys = secret_keys(text) if p.suffix.lower() in YAML_SUFFIXES else []
            if keys:
                skipped.append(
                    f"{rel}: holds a literal secret ({', '.join(sorted(set(keys)))}); "
                    "use a keychain: or env: reference"
                )
                continue
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise BundleError("The bundle would be larger than 200 MB.")
            info = zipfile.ZipInfo(f"files/{rel}", date_time=time.localtime()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
            files.append(
                BundleFile(
                    rel,
                    hashlib.sha256(data).hexdigest(),
                    len(data),
                    _kind_of(rel, text if p.suffix.lower() in YAML_SUFFIXES else None),
                )
            )
        if wanted is not None:
            missing = wanted - {f.path for f in files} - {s.split(":", 1)[0] for s in skipped}
            if missing:
                raise BundleError("Not in the jobs folder: " + ", ".join(sorted(missing)))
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
        zf.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
    return ExportResult(buf.getvalue(), manifest, skipped)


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
    if pp.suffix.lower() not in YAML_SUFFIXES + CODE_SUFFIXES:
        raise BundleError(f"{rel}: only YAML and script / SQL files are imported")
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
            rel = _safe_rel(str((e or {}).get("path") or ""))
            try:
                info = zf.getinfo(f"files/{rel}")
            except KeyError:
                raise BundleError(f"{rel} is in the manifest but not in the zip") from None
            if info.file_size > MAX_FILE_BYTES:
                raise BundleError(f"{rel} is too large")
            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                raise BundleError("The bundle is larger than 200 MB.")
            body = zf.read(info)
            if hashlib.sha256(body).hexdigest() != str(e.get("sha256")):
                raise BundleError(f"{rel}: content does not match the manifest hash")
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                raise BundleError(f"{rel} is not UTF-8 text") from None
            if rel.lower().endswith(YAML_SUFFIXES) and secret_keys(text):
                raise BundleError(f"{rel} holds a literal secret; it is not imported")
            out[rel] = body
    return manifest, out


def import_bundle(data: bytes, root: Path, *, dry_run: bool = False) -> ImportResult:
    """Unpack a bundle into `root`; replaced files are kept as versions."""
    from d365tool.jobs.io import write_text_atomic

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
        old = history.snapshot(target)
        if old == body:
            res.unchanged.append(rel)
            continue
        (res.created if old is None else res.replaced).append(rel)
    if dry_run:
        return res
    note = f"bundle {manifest.get('name') or ''} {manifest.get('version') or ''}".strip()
    with history.source("bundle", note):
        for rel in res.created + res.replaced:
            target = root.joinpath(*PurePosixPath(rel).parts)
            write_text_atomic(target, files[rel].decode("utf-8"), backup=False)
    return res
