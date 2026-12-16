"""Format numbers for the app's small JSON files (projects.json, ui.json, history indexes).

Each file carries `"format": N`. Reading stays lenient (unknown keys are ignored), but a
file written by a newer version is never rewritten by an older one, which would drop what
the newer version added: `require_writable` raises `FileTooNew` instead. A file without a
`format` predates numbering and counts as format 1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from d365tool.store.errors import FileTooNew

KEY = "format"


def format_of(data: Any) -> int:
    if not isinstance(data, dict):
        return 1
    v = data.get(KEY)
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 1


def file_format(path: Path) -> int | None:
    """The format of the file at `path`; None when it is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return format_of(data)


def is_newer(path: Path, supported: int) -> bool:
    found = file_format(path)
    return found is not None and found > supported


def require_writable(path: Path, supported: int, what: str) -> None:
    """Raise `FileTooNew` when the file at `path` was written in a newer format."""
    found = file_format(path)
    if found is not None and found > supported:
        raise FileTooNew(what, path, found, supported)


def stamp(data: dict[str, Any], version: int) -> dict[str, Any]:
    """`data` with the format number first."""
    return {KEY: version, **{k: v for k, v in data.items() if k != KEY}}
