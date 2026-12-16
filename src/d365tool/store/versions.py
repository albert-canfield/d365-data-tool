"""Comparing app version strings (1.2, v1.2.3, 0.1.0rc1, 0.1.0.dev0)."""

from __future__ import annotations

import re

_PRE_ORDER = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3, "c": 3}
_VERSION_RE = re.compile(
    r"^\s*v?(?P<rel>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre>dev|alpha|beta|rc|a|b|c)[-_.]?(?P<pren>\d*))?"
    r"(?:[-_.]?dev[-_.]?(?P<devn>\d*))?",
    re.IGNORECASE,
)


def version_key(text: str) -> tuple:
    """Sortable key for 1.2, v1.2.3, 0.1.0rc1, 0.1.0.dev0 (dev < a < b < rc < final)."""
    m = _VERSION_RE.match(text or "")
    if not m:
        return ((0,), -1, 0)
    rel = tuple(int(p) for p in m.group("rel").split("."))
    while len(rel) > 1 and rel[-1] == 0:
        rel = rel[:-1]
    pre, devn = m.group("pre"), m.group("devn")
    if pre:
        stage = _PRE_ORDER[pre.lower()]
        num = int(m.group("pren") or 0)
        if devn is not None:
            num -= 0.5
    elif devn is not None or (text and ".dev" in text.lower()):
        stage, num = -1, int(devn or 0)
    else:
        stage, num = 9, 0
    return (rel, stage, num)


def is_newer(candidate: str, current: str) -> bool:
    return version_key(candidate) > version_key(current)
