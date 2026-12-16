from __future__ import annotations

import pytest
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.config import AuthMode, Profile, save_profiles

runner = CliRunner()

FLOW = """
flow: contoso-cli
params:
  who: {type: str, default: nobody}
vars: {msg: ""}
tasks:
  - {name: greet, type: set, var: msg, value: "hello {who} in {env}"}
  - name: maybe_stop
    type: if
    condition: "@who = 'stop'"
    then: [{name: wait_file, type: wait, until_file: never.flag, poll: 0.01, timeout: 0.1}]
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)


def write(tmp_path, text=FLOW):
    p = tmp_path / "f.flow.yaml"
    p.write_text(text)
    (tmp_path / "environments").mkdir(exist_ok=True)
    (tmp_path / "environments" / "uat.yaml").write_text("params:\n  who: contoso\n")
    return p


def test_validate(tmp_path):
    p = write(tmp_path)
    r = runner.invoke(app, ["flow", "validate", str(p)])
    assert r.exit_code == 0, r.output
    assert "is valid" in r.output
    bad = write(tmp_path, "flow: b\ntasks: [{name: a, type: set, var: nope, value: 1}]")
    r = runner.invoke(app, ["flow", "validate", str(bad), "--offline"])
    assert r.exit_code == 1 and "no var 'nope'" in r.output


def test_run_without_profile_and_env(tmp_path):
    p = write(tmp_path)
    r = runner.invoke(app, ["flow", "run", str(p), "--env", "uat", "--dry-run"])
    assert r.exit_code == 0, r.output
    import json

    rep = json.loads(
        next((tmp_path / "logs" / "flows" / "contoso-cli").glob("*/report.json")).read_text()
    )
    assert rep["vars"]["msg"] == "hello contoso in uat"
    r = runner.invoke(app, ["flow", "run", str(p), "--var", "nope=1", "--yes"])
    assert r.exit_code == 1 and "not a param or var" in r.output
    r = runner.invoke(app, ["flow", "run", str(p), "--env", "prod", "--yes"])
    assert r.exit_code == 1 and "environments/prod.yaml" in r.output


def test_run_with_profile_records_and_resumes(tmp_path):
    save_profiles({"dev": Profile(url="https://contoso.crm.dynamics.com", auth=AuthMode.AZCLI)})
    p = write(tmp_path)
    r = runner.invoke(app, ["flow", "run", str(p), "--var", "who=stop", "--yes"])
    assert r.exit_code == 1, r.output
    assert "--resume" in r.output
    from d365tool.store import open_store

    with open_store("dev") as store:
        run = store.list_runs_of_kind("flow", 5)[0]
        assert run["status"] == "failed" and run["target"] == "contoso-cli"
        assert store.get_checkpoint(run["id"], "task:greet")
    (tmp_path / "never.flag").write_text("")
    r = runner.invoke(
        app, ["flow", "run", str(p), "--var", "who=stop", "--yes", "--resume", str(run["id"])]
    )
    assert r.exit_code == 0, r.output
    assert "done earlier" in r.output
    with open_store("dev") as store:
        assert store.get_run(run["id"])["status"] == "ok"
    r = runner.invoke(app, ["flow", "run", str(p), "--yes", "--resume", str(run["id"])])
    assert r.exit_code == 1 and "already finished" in r.output
