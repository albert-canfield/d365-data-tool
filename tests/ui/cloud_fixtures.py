"""Pretend files are cloud-only (iCloud / OneDrive placeholders) without a cloud provider."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from d365tool import oscompat

MODULES = (
    "d365tool.oscompat",
    "d365tool.ui.cloud",
    "d365tool.ui.workspace",
    "d365tool.ui.jobfolders",
    "d365tool.ui.runview",
    "d365tool.ui.preview",
    "d365tool.ui.flowdesigner",
    "d365tool.ui.app",
)


def pretend_dataless(monkeypatch: Any, paths: set[Path]) -> list[str]:
    """Make `is_dataless` true for `paths` everywhere the UI asks; downloads are recorded,
    not started. Returns the list of requested downloads."""
    import importlib

    wanted = {os.path.normcase(os.path.abspath(p)) for p in paths}
    requested: list[str] = []

    def is_dataless(path: Any) -> bool:
        return os.path.normcase(os.path.abspath(os.fspath(path))) in wanted

    def request_download(path: Any, *, force: bool = False) -> bool:
        requested.append(os.fspath(path))
        return True

    for name in MODULES:
        mod = importlib.import_module(name)
        if hasattr(mod, "is_dataless"):
            monkeypatch.setattr(mod, "is_dataless", is_dataless)
        if hasattr(mod, "request_download"):
            monkeypatch.setattr(mod, "request_download", request_download)
    assert oscompat.is_dataless is is_dataless
    return requested
