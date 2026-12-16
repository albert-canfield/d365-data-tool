"""Test a named data connection: connect, then do one harmless thing (list a folder, run
SELECT 1, fetch a token, EHLO and log in to a mail server without sending)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from d365tool.config import DATABASE_KINDS, STORAGE_KINDS, get_data_connection


async def test_data_connection(name: str, *, storage: Any = None, transport: Any = None) -> str:
    """A one-line description of what worked; raises on failure."""
    dc = get_data_connection(name)
    kind = dc.kind.value
    if kind == "sqlserver":
        from d365tool.connectors import sqlserver

        cfg = SimpleNamespace(
            connection=name, auth="connection_string", user=None, password=None, timeout=30
        )
        token = None
        if dc.auth == "entra":
            from d365tool.config import get_profile

            token = await sqlserver.entra_token(get_profile(dc.profile)[1])
        return await asyncio.to_thread(sqlserver.test_connection, cfg, token)
    if kind in ("http", "oauth"):
        from d365tool.connectors import http

        return await http.test_connection(dc, transport=transport)
    if kind in DATABASE_KINDS:
        from d365tool.connectors import sqldb

        s = sqldb.settings(SimpleNamespace(type=kind, connection=name, timeout=dc.timeout))
        return await asyncio.to_thread(sqldb.test_connection, s)
    if kind == "smtp":
        from d365tool.connectors import email

        return await asyncio.to_thread(email.test_connection, email.smtp_settings(name))
    if kind in STORAGE_KINDS:
        return await asyncio.to_thread(_list_root, name, storage)
    raise ValueError(f"can't test a {kind} connection")


def _list_root(name: str, storage: Any) -> str:
    from d365tool.connectors.storage import StorageContext, open_location

    ctx = storage or StorageContext()
    try:
        fs, path = open_location("", name, ctx)
        files = fs.list(path)
        where = fs.url(path) if path else fs.url("")
        return f"{fs.label}: {len(files)} file(s) in {where or '/'}"
    finally:
        if storage is None:
            ctx.close()
