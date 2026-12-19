"""`d365 runs revert RUN_ID [--dry-run]`."""

from __future__ import annotations

import json
import re

import pytest
import respx
from conftest import FakeTokens
from revertfixtures import A1, A2, Service, metadata, update_job, write_csv
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.store import open_store

runner = CliRunner()


def make(p):
    return DataverseClient(p, token_provider=FakeTokens(), http2=False)


@pytest.fixture(autouse=True)
def patch_client(monkeypatch):
    monkeypatch.setattr("d365tool.cli.jobs.make_client", make)
    monkeypatch.setattr("d365tool.cli.revert.make_client", make)


@pytest.fixture
def fake():
    dv = Service()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        yield dv


def flat(text: str) -> str:
    return " ".join(text.split())


def setup_job(tmp_path, *, writes: bool = True):
    args = ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com"]
    r = runner.invoke(app, args + (["--allow-writes"] if writes else []))
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        for e in metadata().list_entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())
    rows = [
        {"accountid": A1, "limit": 1500, "phone": "555-0201"},
        {"accountid": A2, "limit": 2500, "phone": "555-0202"},
    ]
    write_csv(tmp_path, "in.csv", rows)
    p = tmp_path / "limits.yaml"
    p.write_text(update_job(), encoding="utf-8")
    r = runner.invoke(app, ["run", str(p), "--yes", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        return max(r["id"] for r in s.list_runs(5) if r["kind"] == "job")


def test_revert_from_the_command_line_asks_first(tmp_path, fake, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_id = setup_job(tmp_path)
    assert fake.rows[A1]["creditlimit"] == 1500.0

    r = runner.invoke(app, ["runs", "revert", str(run_id), "--dry-run", "--profile", "dev"])
    out = flat(r.output)
    assert r.exit_code == 0, r.output
    assert "nothing was written" in out and "restore 2 updated" in out
    assert "https://org.crm.dynamics.com" in out and "revert-review.xlsx" in out
    assert fake.rows[A1]["creditlimit"] == 1500.0

    r = runner.invoke(app, ["runs", "revert", str(run_id), "--profile", "dev"], input="n\n")
    assert r.exit_code == 1 and "for real on dev" in flat(r.output)
    assert fake.rows[A1]["creditlimit"] == 1500.0

    r = runner.invoke(app, ["runs", "revert", str(run_id), "--profile", "dev"], input="y\n")
    assert r.exit_code == 0, r.output
    assert re.search(r"Revert run \d+ of run \d+: ok; restored 2", flat(r.output))
    assert fake.rows[A1]["creditlimit"] == 1000.0 and fake.rows[A2]["creditlimit"] == 2000.0
    with open_store("dev") as s:
        detail = json.loads(s.get_run(run_id)["detail"])
    assert detail["reverted_by"]

    r = runner.invoke(app, ["runs", "revert", str(run_id), "--profile", "dev", "--yes"])
    assert r.exit_code == 1 and "already reverted" in flat(r.output)


def test_a_read_only_profile_gets_the_dry_run_only(tmp_path, fake, monkeypatch):
    monkeypatch.chdir(tmp_path)
    run_id = setup_job(tmp_path)
    r = runner.invoke(app, ["profile", "set", "dev", "--read-only"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["runs", "revert", str(run_id), "--profile", "dev", "--yes"])
    out = flat(r.output)
    assert r.exit_code == 1 and "read-only" in out and "dry run" in out
    assert "restore 2 updated" in out, "the dry run of the revert is shown"
    assert fake.rows[A1]["creditlimit"] == 1500.0
