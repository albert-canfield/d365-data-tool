"""`d365 run JOB --apply-dry-run RUN_ID` and `--retry-failed RUN_ID`."""

from __future__ import annotations

import re

import pytest
import respx
from applyfixtures import A1, A2, A3, JOB_YAML, Accounts, metadata
from conftest import FakeTokens
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.store import open_store

runner = CliRunner()


@pytest.fixture(autouse=True)
def patch_client(monkeypatch):
    monkeypatch.setattr(
        "d365tool.cli.jobs.make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )


@pytest.fixture
def fake():
    dv = Accounts()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        yield dv


@pytest.fixture
def job_file(tmp_path):
    r = runner.invoke(
        app, ["profile", "add", "dev", "--url", "https://org.crm.dynamics.com", "--allow-writes"]
    )
    assert r.exit_code == 0, r.output
    with open_store("dev") as s:
        for e in metadata().list_entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())
    p = tmp_path / "credit.yaml"
    p.write_text(JOB_YAML, encoding="utf-8")
    return p


def limits(fake):
    return {rid: r["creditlimit"] for rid, r in fake.rows.items()}


def flat(text: str) -> str:
    return " ".join(text.split())


def test_apply_a_reviewed_dry_run_from_the_command_line(job_file, tmp_path, fake):
    logs = str(tmp_path / "logs")
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--logs", logs])
    assert r.exit_code == 0, r.output
    dry = int(re.search(r"--apply-dry-run (\d+)", r.output)[1])
    reads = fake.source_reads

    r = runner.invoke(app, ["run", str(job_file), "--apply-dry-run", str(dry), "--logs", logs],
                      input="n\n")  # fmt: skip
    out = flat(r.output)
    assert r.exit_code == 1 and "This run will write to Dataverse:" in out
    assert "account: 3 updates" in out and "Reviewed:" in out
    assert f"reviewed plan of dry run {dry}" in out and "unchanged since the review" in out
    assert not fake.patches()

    r = runner.invoke(app, ["run", str(job_file), "--apply-dry-run", str(dry), "--logs", logs],
                      input="y\n")  # fmt: skip
    assert r.exit_code == 0, r.output
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0}
    assert fake.source_reads == reads

    r = runner.invoke(
        app, ["run", str(job_file), "--apply-dry-run", str(dry), "--yes", "--logs", logs]
    )
    assert r.exit_code == 1 and "already applied in run" in flat(r.output)
    assert limits(fake)[A1] == 1100.0


def test_retry_failed_and_option_checks_from_the_command_line(job_file, tmp_path, fake):
    logs = str(tmp_path / "logs")
    r = runner.invoke(app, ["run", str(job_file), "--max-age", "2", "--logs", logs])
    assert r.exit_code == 1 and "--max-age goes with --apply-dry-run" in r.output
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--logs", logs])
    dry = int(re.search(r"--apply-dry-run (\d+)", r.output)[1])
    r = runner.invoke(
        app,
        ["run", str(job_file), "--apply-dry-run", str(dry), "--dry-run", "--logs", logs],
    )
    assert r.exit_code == 1 and "write for real" in flat(r.output)
    fake.fail[A2] = (400, "0x80040265")
    r = runner.invoke(
        app, ["run", str(job_file), "--apply-dry-run", str(dry), "--yes", "--logs", logs]
    )
    assert r.exit_code == 2, r.output
    first = int(re.search(r"--retry-failed (\d+)", r.output)[1])
    fake.fail.clear()
    r = runner.invoke(
        app, ["run", str(job_file), "--retry-failed", str(first), "--yes", "--logs", logs]
    )
    assert r.exit_code == 0, r.output
    assert limits(fake) == {A1: 1100.0, A2: 2100.0, A3: 3100.0}
    assert [p.path for p in fake.patches()].count(f"accounts({A1})") == 1
