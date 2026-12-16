from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.store import open_store

from .conftest import DEV, IMPORT_DATA, OP_ID, PROD, SOL_ID, UAT, factory, sol_row, solution_zip

runner = CliRunner()
pytestmark = pytest.mark.usefixtures("envs")


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    monkeypatch.setattr("d365tool.cli.solutions.make_client", factory)


def solutions(base: str, rows: list[dict]) -> None:
    respx.get(base + "solutions").mock(return_value=httpx.Response(200, json={"value": rows}))


def stage_ok() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "StageSolutionResults": {
                "StageSolutionStatus": "Passed",
                "SolutionDetails": {
                    "SolutionUniqueName": "ContosoCore",
                    "SolutionVersion": "1.0.0.2",
                },
                "SolutionValidationResults": [],
                "MissingDependencies": [],
            }
        },
    )


def import_ok(base: str):
    imp = respx.post(base + "ImportSolutionAsync").mock(
        return_value=httpx.Response(200, json={"AsyncOperationId": OP_ID})
    )
    respx.get(base + f"asyncoperations({OP_ID})").mock(
        side_effect=[
            httpx.Response(200, json={"statuscode": 20}),
            httpx.Response(200, json={"statuscode": 30}),
        ]
    )
    respx.get(url__regex=r".*/importjobs\(").mock(
        side_effect=[
            httpx.Response(200, json={"progress": 40}),
            httpx.Response(200, json={"data": IMPORT_DATA}),
        ]
    )
    respx.get(url__startswith=base + "RetrieveFormattedImportJobResults").mock(
        return_value=httpx.Response(200, json={})
    )
    return imp


@pytest.fixture
def zipfile_(tmp_path):
    p = tmp_path / "ContosoCore_1_0_0_2_managed.zip"
    p.write_bytes(solution_zip())
    return p


@respx.mock
def test_list_and_json():
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1"), sol_row("Active", "1", visible=False)])
    r = runner.invoke(app, ["solution", "list", "-p", "dev"])
    assert r.exit_code == 0, r.output
    assert "Active" not in r.output and "1 solution (system" in r.output
    r = runner.invoke(app, ["solution", "list", "-p", "dev", "--all", "--json"])
    assert {x["unique_name"] for x in json.loads(r.output)} == {"ContosoCore", "Active"}


@respx.mock
def test_compare_versions():
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.3"), sol_row("ContosoBase", "1.0")])
    solutions(UAT, [sol_row("ContosoCore", "1.0.0.1"), sol_row("ContosoBase", "1.0")])
    r = runner.invoke(app, ["solution", "compare", "-p", "dev", "-p", "uat", "--differs"])
    assert r.exit_code == 0, r.output
    assert "ContosoCore" in r.output and "ContosoBase" not in r.output
    assert "(newer)" in r.output and "(older)" in r.output


def test_compare_needs_two():
    r = runner.invoke(app, ["solution", "compare", "-p", "dev"])
    assert r.exit_code == 1 and "two to four" in r.output


@respx.mock
def test_compare_components():
    for base, comps in (
        (
            DEV,
            [
                {"msdyn_componenttypename": "Table", "msdyn_name": "con_a", "msdyn_objectid": "1"},
                {"msdyn_componenttypename": "Form", "msdyn_name": "Main", "msdyn_objectid": "2"},
            ],
        ),
        (UAT, [{"msdyn_componenttypename": "Table", "msdyn_name": "con_a", "msdyn_objectid": "1"}]),
    ):
        solutions(base, [sol_row("ContosoCore", "1.0")])
        respx.get(base + "msdyn_solutioncomponentsummaries").mock(
            return_value=httpx.Response(200, json={"value": comps})
        )
    r = runner.invoke(
        app, ["solution", "compare", "-p", "dev", "-p", "uat", "--solution", "ContosoCore"]
    )
    assert r.exit_code == 0, r.output
    assert "Only in dev" in r.output and "Main" in r.output


@respx.mock
def test_export_to_folder(tmp_path):
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1")])
    respx.post(DEV + "ExportSolution").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"z").decode()}
        )
    )
    r = runner.invoke(
        app, ["solution", "export", "ContosoCore", "-p", "dev", "--managed", "-o", str(tmp_path)]
    )
    assert r.exit_code == 0, r.output
    assert (tmp_path / "ContosoCore_1_0_0_1_managed.zip").read_bytes() == b"z"


@respx.mock
def test_export_bump_refused_when_read_only(tmp_path):
    patch = respx.patch(url__regex=r".*/solutions\(")
    r = runner.invoke(
        app,
        [
            "solution",
            "export",
            "ContosoCore",
            "-p",
            "uat",
            "-o",
            str(tmp_path),
            "--bump-version",
            "1.0.0.9",
            "--yes",
        ],
    )
    assert r.exit_code == 1 and "read-only" in r.output
    assert not patch.called


@respx.mock
def test_import_is_a_dry_run_by_default(zipfile_):
    stage = respx.post(DEV + "StageSolution").mock(return_value=stage_ok())
    solutions(DEV, [])
    imp = respx.post(DEV + "ImportSolutionAsync")
    r = runner.invoke(app, ["solution", "import", str(zipfile_), "-p", "dev"])
    assert r.exit_code == 0, r.output
    assert stage.called and not imp.called
    assert "Dry run: nothing imported" in r.output and "new install" in r.output


@respx.mock
def test_import_refused_on_read_only(zipfile_):
    respx.post(UAT + "StageSolution").mock(return_value=stage_ok())
    solutions(UAT, [])
    imp = respx.post(UAT + "ImportSolutionAsync")
    r = runner.invoke(app, ["solution", "import", str(zipfile_), "-p", "uat", "--execute", "--yes"])
    assert r.exit_code == 1 and "read-only" in r.output
    assert not imp.called


@respx.mock
def test_import_execute(zipfile_):
    respx.post(DEV + "StageSolution").mock(return_value=stage_ok())
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1")])
    imp = import_ok(DEV)
    r = runner.invoke(
        app, ["solution", "import", str(zipfile_), "-p", "dev", "--execute", "--yes", "--overwrite"]
    )
    assert imp.called
    assert json.loads(imp.calls.last.request.content)["OverwriteUnmanagedCustomizations"] is True
    assert r.exit_code == 1, r.output  # the log has a failure
    assert "con_code is missing" in r.output and "1 failures" in r.output
    with open_store("dev") as s:
        kinds = [(x["kind"], x["status"]) for x in s.list_runs(5)]
    assert ("solution_import", "completed_with_errors") in kinds
    assert ("solution_import", "planned") in kinds


@respx.mock
def test_import_asks_for_the_name(zipfile_):
    respx.post(DEV + "StageSolution").mock(return_value=stage_ok())
    solutions(DEV, [])
    imp = respx.post(DEV + "ImportSolutionAsync")
    r = runner.invoke(
        app, ["solution", "import", str(zipfile_), "-p", "dev", "--execute"], input="wrong\n"
    )
    assert r.exit_code == 1 and "doesn't match" in r.output
    assert not imp.called


@respx.mock
def test_production_needs_the_flag():
    pub = respx.post(PROD + "PublishAllXml").mock(return_value=httpx.Response(204))
    r = runner.invoke(app, ["solution", "publish", "-p", "prod", "--execute", "--yes"])
    assert r.exit_code == 1 and "--production" in r.output
    assert not pub.called
    r = runner.invoke(
        app, ["solution", "publish", "-p", "prod", "--execute", "--yes", "--production"]
    )
    assert r.exit_code == 0, r.output
    assert pub.called


@respx.mock
def test_publish_dry_run_by_default():
    pub = respx.post(DEV + "PublishAllXml")
    r = runner.invoke(app, ["solution", "publish", "-p", "dev"])
    assert r.exit_code == 0 and "Dry run" in r.output
    assert not pub.called


@respx.mock
def test_show_with_env_vars_and_dependencies():
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1")])
    respx.get(DEV + "msdyn_solutioncomponentsummaries").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "msdyn_componenttypename": "Environment Variable Definition",
                        "msdyn_name": "con_ApiKey",
                        "msdyn_objectid": "d1",
                    },
                ]
            },
        )
    )
    respx.get(DEV + "environmentvariabledefinitions").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "schemaname": "con_ApiKey",
                        "type": 100000005,
                        "environmentvariabledefinition_environmentvariablevalue": [
                            {"value": "s3cr3t"}
                        ],
                    }
                ]
            },
        )
    )
    respx.get(url__startswith=DEV + "RetrieveDependenciesForUninstall").mock(
        return_value=httpx.Response(200, json={"value": []})
    )
    r = runner.invoke(app, ["solution", "show", "ContosoCore", "-p", "dev", "--dependencies"])
    assert r.exit_code == 0, r.output
    assert "con_ApiKey" in r.output and "s3cr3t" not in r.output
    assert "Nothing blocks uninstalling" in r.output
    assert SOL_ID not in r.output
