from __future__ import annotations

import asyncio
import json

import pytest
from conftest import FakeTokens
from jobfixtures import JOB_YAML, entities
from mcp.client import Client
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.mcp.server import ServerContext, build_server
from d365tool.store import open_store

runner = CliRunner()


def fake_client(p):
    return DataverseClient(p, token_provider=FakeTokens(), http2=False)


@pytest.fixture(autouse=True)
def patch_client(monkeypatch):
    monkeypatch.setattr("d365tool.cli.jobs.make_client", fake_client)


def add_profile(name: str = "dev", writes: bool = True) -> None:
    args = ["profile", "add", name, "--url", "https://org.crm.dynamics.com"]
    if writes:
        args.append("--allow-writes")
    r = runner.invoke(app, args)
    assert r.exit_code == 0, r.output
    with open_store(name) as s:
        for e in entities():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())


@pytest.fixture
def job_file(workdir):
    p = workdir / "line-fix.yaml"
    p.write_text(JOB_YAML, encoding="utf-8")
    return p


def test_validate_offline_and_live(job_file):
    r = runner.invoke(app, ["validate", str(job_file), "--offline"])
    assert r.exit_code == 0, r.output
    assert "valid (offline)" in r.output
    add_profile()
    r = runner.invoke(app, ["validate", str(job_file)])
    assert r.exit_code == 0, r.output
    assert "against profile 'dev'" in r.output
    job_file.write_text(JOB_YAML.replace("x_cbid: CB-ID", "x_cbidd: CB-ID"), encoding="utf-8")
    r = runner.invoke(app, ["validate", str(job_file)])
    assert r.exit_code == 1 and "x_cbidd" in r.output


def test_run_dry_run(job_file, tmp_path, dv):
    add_profile(writes=False)
    logs = tmp_path / "logs"
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--logs", str(logs)])
    assert r.exit_code == 0, r.output
    assert "Dry run: nothing written" in r.output and "update_old_line" in r.output
    assert not any(k.endswith("Multiple") for k in dv.writes)
    assert list(logs.glob("line-fix/*/dryrun.md"))
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--strict", "--logs", str(logs)])
    assert r.exit_code == 1 and "--strict" in r.output


def test_real_run_on_a_read_only_profile_runs_dry(job_file, tmp_path, dv):
    add_profile(writes=False)
    r = runner.invoke(app, ["run", str(job_file), "--yes", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    assert "is read-only, so this ran as a dry run. Nothing was written." in " ".join(
        r.output.split()
    )
    assert not any(k.endswith("Multiple") for k in dv.writes)


def test_real_run_dry_runs_first_then_writes(job_file, tmp_path, dv):
    add_profile()
    logs = tmp_path / "logs"
    r = runner.invoke(app, ["run", str(job_file), "--logs", str(logs)], input="n\n")
    assert r.exit_code == 1 and "for real" in r.output
    assert not any(k.endswith("Multiple") for k in dv.writes)
    r = runner.invoke(
        app, ["run", str(job_file), "--yes", "--var", "inactive=1", "--logs", str(logs)]
    )
    assert r.exit_code == 2, r.output  # completed with errors: one contact is redirected
    assert dv.writes["x_lines.CreateMultiple"]
    with open_store("dev") as s:
        kinds = [x["kind"] for x in s.list_runs(50)]
        assert kinds.count("job") == 3 and "load" in kinds


def test_run_needs_a_profile_when_the_job_has_none(job_file):
    job_file.write_text(JOB_YAML.replace("profile: dev", "profile: <set me>"), encoding="utf-8")
    add_profile()
    r = runner.invoke(app, ["run", str(job_file), "--dry-run"])
    assert r.exit_code == 1 and "--profile" in r.output


def test_disabled_job_needs_force(job_file, tmp_path, dv):
    job_file.write_text(JOB_YAML.replace("profile: dev", "profile: dev\nenabled: false"))
    add_profile()
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--logs", str(tmp_path / "l")])
    assert r.exit_code == 1 and "--force" in r.output
    r = runner.invoke(
        app, ["run", str(job_file), "--dry-run", "--force", "--logs", str(tmp_path / "l")]
    )
    assert r.exit_code == 0, r.output


async def _call(server, name, args):
    async with Client(server) as c:
        res = await c.call_tool(name, args)
    assert not res.is_error, res.content
    sc = res.structured_content
    if sc is not None:
        return sc.get("result", sc) if list(sc) == ["result"] else sc
    return json.loads(res.content[0].text)


def test_mcp_validate_job_and_run_status(job_file, tmp_path, dv):
    add_profile(writes=False)
    r = runner.invoke(app, ["run", str(job_file), "--dry-run", "--logs", str(tmp_path / "logs")])
    assert r.exit_code == 0, r.output
    from d365tool.config import McpEnvironment, McpGroups, McpSettings, save_mcp_settings

    groups = McpGroups(read=True)
    save_mcp_settings(
        McpSettings(active=True, environments={"dev": McpEnvironment(enabled=True, groups=groups)})
    )
    asyncio.run(_mcp_checks(job_file))


async def _mcp_checks(job_file):
    server = build_server(ServerContext(default_profile="dev", client_factory=fake_client))
    out = await _call(server, "validate_job", {"path": str(job_file)})
    assert out["valid"] is True and out["profile"] == "dev"
    out = await _call(server, "validate_job", {"path": str(job_file), "offline": True})
    assert out["valid"] is True
    runs = await _call(server, "run_status", {})
    assert runs["runs"][0]["job"] == "line-fix" and runs["runs"][0]["dry_run"] is True
    one = await _call(server, "run_status", {"run_id": runs["runs"][0]["run_id"]})
    assert one["status"] == "planned"
    assert any(d["label"] == "update_old_line" and d["null_keys"] == 1 for d in one["destinations"])
