"""Helpers for the script tests (.NET availability, small tables)."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from d365tool.scripts import csharp


def _have_dotnet() -> bool:
    d = csharp.find_dotnet()
    if d is None or not d.usable:
        return False
    try:
        csharp.host_dll()
    except csharp.DotnetMissing:
        return False
    return True


HAVE_DOTNET = _have_dotnet()
needs_dotnet = pytest.mark.skipif(not HAVE_DOTNET, reason=".NET 8+ and the script host needed")


def table(con: sqlite3.Connection, name: str, cols: list[str], rows: list[tuple[Any, ...]]) -> None:
    con.execute(f"CREATE TABLE {name} ({', '.join(chr(34) + c + chr(34) for c in cols)})")
    if rows:
        con.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' for _ in cols)})", rows)


def rows(con: sqlite3.Connection, name: str) -> list[tuple[Any, ...]]:
    return con.execute(f'SELECT * FROM "{name}"').fetchall()
