"""Helpers for the Windows simulation tests."""

from __future__ import annotations

import re

RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])$", re.I)


def windows_valid_name(name: str) -> bool:
    """Whether Windows accepts `name` as one file or folder name."""
    if not name or len(name) > 255:
        return False
    if re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        return False
    if name[-1] in ". ":
        return False
    return not RESERVED.match(name.partition(".")[0].rstrip(" "))
