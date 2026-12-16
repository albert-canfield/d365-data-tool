"""Desktop app: the local web UI in a native window, plus the pieces a packaged build needs."""

from __future__ import annotations

import sys
from pathlib import Path

import platformdirs

APP_NAME = "D365 Data Tools"
TAGLINE = (
    "Open-source data loads, queries and jobs for Microsoft Dynamics 365 & Dataverse, "
    "on Mac, Windows and Linux."
)
TRADEMARK_NOTE = (
    "D365 Data Tools is an independent open-source project. It is not affiliated with, "
    "sponsored or endorsed by Microsoft. Microsoft, Dynamics 365, Dataverse and Power Platform "
    "are trademarks of the Microsoft group of companies."
)
# Folder name for the jobs folder and the command-line shim; set before the display name
# changed and kept so existing installs keep their jobs and PATH entry.
FOLDER_NAME = "D365 Data Tool"
BUNDLE_ID = "io.github.albertcanfield.d365datatool"
REPO = "albert-canfield/d365-data-tool"
REPO_URL = f"https://github.com/{REPO}"
DOCS_URL = f"{REPO_URL}#readme"
ISSUES_URL = f"{REPO_URL}/issues/new"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"{REPO_URL}/releases/latest"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


CONSOLE_EXE = "d365.exe"


def frozen_cli() -> list[str]:
    """argv prefix that runs the CLI inside a packaged app (no console window)."""
    return [sys.executable, "cli"]


def console_cli(executable: str | None = None, platform: str | None = None) -> list[str]:
    """argv prefix for interactive use from a terminal.

    The Windows build ships a console `d365.exe` beside the windowed app, because a windowed
    executable cannot print to the terminal that started it.
    """
    exe = Path(executable or sys.executable)
    if (platform or sys.platform) == "win32":
        console = exe.with_name(CONSOLE_EXE)
        if console.exists():
            return [str(console)]
    return [str(exe), "cli"]


def desktop_dir() -> Path:
    from d365tool.config import data_dir

    d = data_dir() / "desktop"
    d.mkdir(parents=True, exist_ok=True)
    return d


def logs_dir() -> Path:
    from d365tool.config import data_dir

    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_jobs_dir() -> Path:
    """Documents/D365 Data Tool/Jobs (on Windows the real Documents folder, also when it is
    redirected to OneDrive). When it cannot be created (offline redirect, or Controlled
    Folder Access blocking writes to Documents) the app's data folder is used instead."""
    d = Path(platformdirs.user_documents_dir()) / FOLDER_NAME / "Jobs"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        from d365tool.config import data_dir

        d = data_dir() / "Jobs"
        d.mkdir(parents=True, exist_ok=True)
    return d
