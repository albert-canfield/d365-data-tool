"""Hard-coded Windows paths in script code and where they end up through a `path_map`.

Pure functions (no file access except `resolve_target`'s path arithmetic): used by the SSIS
importer to build path maps and by the script step panel to show them.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from d365tool.oscompat import user_path

_DRIVE = r"[A-Za-z]:\\"
_UNC = r"\\\\[^\\\"'\s]+\\"
# C# verbatim strings and VB strings: backslashes are literal.
_VERBATIM = re.compile(r'@"((?:[A-Za-z]:\\|\\\\[^\\"\s]+\\)[^"]*)"')
# C# / Python strings with escaped backslashes ("C:\\x", "\\\\server\\share").
_ESCAPED = re.compile(r'(?<![@rR])(["\'])((?:[A-Za-z]:\\\\|\\\\\\\\)(?:(?!\1)[^\\]|\\.)*)\1')
# Python raw strings and VB strings.
_RAW = re.compile(r'[rR](["\'])((?:[A-Za-z]:\\|\\\\)(?:(?!\1).)*)\1')
_PLAIN = re.compile(r'"((?:[A-Za-z]:\\|\\\\[^\\"\s]+\\)[^"]*)"')


def find_windows_paths(code: str, language: str = "csharp") -> list[str]:
    """Windows paths (drive letter or UNC) written as string literals in `code`."""
    lang = (language or "csharp").lower()
    found: set[str] = set()
    if lang in ("csharp", "c#", "cs"):
        found |= set(_VERBATIM.findall(code))
        found |= {_unescape(m[1]) for m in _ESCAPED.findall(code)}
    elif lang in ("vb", "vbnet", "visualbasic"):
        found |= set(_PLAIN.findall(code))
        found |= set(_VERBATIM.findall(code))
    else:
        found |= {_unescape(m[1]) for m in _ESCAPED.findall(code)}
        found |= {m[1] for m in _RAW.findall(code)}
    return sorted(p for p in found if is_windows_path(p))


def _unescape(s: str) -> str:
    return s.replace("\\\\", "\\")


def is_windows_path(p: str) -> bool:
    return bool(re.match(_DRIVE, p) or re.match(_UNC, p))


def folder_of(path: str) -> str:
    """The folder a hard-coded path is in, ending with a backslash (a path already ending
    with a backslash is a folder)."""
    s = path.replace("/", "\\")
    if s.endswith("\\"):
        return s
    parent = str(PureWindowsPath(s).parent)
    return parent.rstrip("\\") + "\\"


def _norm(p: str) -> str:
    return p.replace("/", "\\").rstrip("\\").lower() + "\\"


def match(path: str, path_map: dict[str, str]) -> tuple[str, str, str] | None:
    """(Windows folder, local folder, rest of the path) for the longest mapping that covers
    `path`, as the script runtime applies it."""
    probe = path.replace("/", "\\")
    for src in sorted(path_map, key=lambda k: -len(k)):
        n = _norm(src)
        if probe.lower().startswith(n) or probe.lower() + "\\" == n:
            return src, path_map[src], probe[len(n) :]
    return None


@dataclass
class MappedPath:
    path: str  # as written in the code
    folder: str  # its Windows folder
    source: str | None  # the path_map key that covers it
    target: str | None  # where it is read / written, relative to the job when inside
    absolute: str | None
    inside: bool  # the target is inside the project folder

    @property
    def mapped(self) -> bool:
        return self.source is not None


def resolve_target(local: str, rest: str, base_dir: Path) -> Path:
    target = user_path(local or ".", base_dir)
    for part in [x for x in rest.split("\\") if x]:
        target = target / part
    return Path(os.path.normpath(target))


def describe_paths(
    paths: list[str], path_map: dict[str, str], base_dir: Path, project_root: Path
) -> list[MappedPath]:
    """Each detected path with where it ends up after mapping."""
    out = []
    base = Path(os.path.normpath(base_dir))
    root = Path(os.path.normpath(project_root))
    for p in paths:
        hit = match(p, path_map)
        if hit is None:
            out.append(MappedPath(p, folder_of(p), None, None, None, False))
            continue
        src, local, rest = hit
        target = resolve_target(local, rest, base)
        inside = target == root or target.is_relative_to(root)
        shown = Path(os.path.relpath(target, base)).as_posix() if inside else str(target)
        out.append(MappedPath(p, folder_of(p), src, shown, str(target), inside))
    return out


def suggest_map(paths: list[str], local: str) -> dict[str, str]:
    """A path_map sending each path's folder to `local` (Windows folders differing only
    by case are one folder)."""
    out: dict[str, str] = {}
    seen: set[str] = set()
    for p in paths:
        folder = folder_of(p)
        if folder != "\\" and folder.lower() not in seen:
            seen.add(folder.lower())
            out[folder] = local
    return out


def relative_folder(target: Path, base_dir: Path) -> str:
    """`target` written relative to `base_dir` for a job file ('.' for the same folder)."""
    return Path(os.path.relpath(target, base_dir)).as_posix()
