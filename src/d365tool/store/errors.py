"""Errors about the local data files (stores and small JSON files), worded for the user.

Every class carries a one-line `str()` for the command line and a `title` / `detail` pair for
the app's error page. The SQLite-level ones also subclass `sqlite3.OperationalError`, so
code that already catches SQLite errors keeps working.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

APP_NAME = "D365 Data Tools"
RELEASES_URL = "https://github.com/albert-canfield/d365-data-tool/releases/latest"


def _app_version() -> str:
    from d365tool import __version__

    return __version__


class StoreError(RuntimeError):
    """A data file problem the user can act on."""

    title = "The app's data could not be opened"

    def __init__(self, message: str, path: Path | str | None = None) -> None:
        super().__init__(message)
        self.path = Path(path) if path is not None else None

    @property
    def detail(self) -> str:
        return str(self)


class NewerDataError(StoreError):
    """Data saved by a newer version than this one; it is left exactly as it is."""

    title = "This data was saved by a newer version of D365 Data Tools"

    def __init__(
        self, what: str, path: Path | str, found: int, supported: int, saved_by: str | None = None
    ) -> None:
        from d365tool.store.versions import is_newer

        self.what = what
        self.found = found
        self.supported = supported
        self.app_version = _app_version()
        self.saved_by = saved_by if saved_by and is_newer(saved_by, self.app_version) else None
        by = f" (version {self.saved_by})" if self.saved_by else ""
        super().__init__(
            f"{path}: this {what} (v{found}) was saved by a newer version of {APP_NAME}{by}; "
            f"this is version {self.app_version}, which reads up to v{supported}. Install the "
            f"latest version from {RELEASES_URL}; your data is untouched.",
            path,
        )

    @property
    def detail(self) -> str:
        by = f" (version {self.saved_by})" if self.saved_by else ""
        return (
            f"This data was saved by a newer version of {APP_NAME}{by} ({self.what} "
            f"v{self.found}). This is version {self.app_version}, which reads up to "
            f"v{self.supported}. Install the latest version from {RELEASES_URL}; "
            "your data is untouched."
        )


class StoreTooNew(NewerDataError):
    def __init__(
        self, path: Path | str, found: int, supported: int, saved_by: str | None = None
    ) -> None:
        super().__init__("store", path, found, supported, saved_by)


class FileTooNew(NewerDataError):
    """A JSON file whose `format` is newer than this version writes; it is not rewritten."""


class StoreLocked(StoreError, sqlite3.OperationalError):
    title = "The app's data is busy"

    def __init__(self, path: Path | str) -> None:
        super().__init__(
            f"{path} is busy: another {APP_NAME} process (a command-line run or the app) is "
            "writing to it. Wait for it to finish and try again.",
            path,
        )


class StoreUnavailable(StoreError, sqlite3.OperationalError):
    """The file or its folder cannot be written: disk full, read-only, no permission."""

    title = "The app's data could not be saved"

    def __init__(self, path: Path | str, reason: str) -> None:
        self.reason = reason
        super().__init__(f"{path}: {reason}", path)


FULL = "the disk is full. Free some space and try again."
READ_ONLY = (
    "the file or its folder is read-only or not accessible. Check the folder's permissions "
    "(or set D365TOOL_HOME to a folder you can write to) and try again."
)
IO_ERROR = "the disk reported an error reading or writing it. Check the disk and try again."
SCHEMA_UNREADABLE = (
    "its structure could not be read. It may have been saved by a newer version of "
    f"{APP_NAME}; install the latest version from {RELEASES_URL}. The file was left as it is."
)
