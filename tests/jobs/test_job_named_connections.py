"""Jobs that name saved data connections (connections.yaml)."""

from __future__ import annotations

from d365tool.config import DataConnection, DataConnectionKind, save_data_connections
from d365tool.connectors import sqlserver
from d365tool.jobs import load_job
from d365tool.jobs.models import HttpDestination, HttpSource, SqlServerSource
from d365tool.jobs.runner import JobRunner


def test_http_source_and_destination_accept_a_connection():
    job = load_job(
        """
job: contoso-api
sources:
  items: {type: http, url: /items, connection: contoso_api}
destinations:
- {type: http, from: items, url: /sink, connection: contoso_api}
"""
    )
    src = job.sources["items"]
    assert isinstance(src, HttpSource) and src.connection == "contoso_api"
    dest = job.destinations[0]
    assert isinstance(dest, HttpDestination) and dest.connection == "contoso_api"


async def test_named_sqlserver_connection_with_entra_gets_a_token(
    monkeypatch, store, client, profile
):
    save_data_connections(
        {
            "contoso_sql": DataConnection(
                kind=DataConnectionKind.SQLSERVER,
                connection="Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso;Database=x",
                auth="entra",
            ),
            "plain_sql": DataConnection(
                kind=DataConnectionKind.SQLSERVER,
                connection="Driver={ODBC Driver 18 for SQL Server};Server=tcp:contoso;Database=y",
            ),
        }
    )
    calls = []

    async def fake_token(p):
        calls.append(p)
        return "entra-token"

    monkeypatch.setattr(sqlserver, "entra_token", fake_token)
    job = load_job("job: contoso-sql\n")
    runner = JobRunner(job, profile_name="dev", profile=profile, store=store, client=client)
    named = SqlServerSource(type="sqlserver", connection="contoso_sql", query="SELECT 1")
    assert await runner._sql_token(named) == "entra-token"
    plain = SqlServerSource(type="sqlserver", connection="plain_sql", query="SELECT 1")
    assert await runner._sql_token(plain) is None
    assert len(calls) == 1
