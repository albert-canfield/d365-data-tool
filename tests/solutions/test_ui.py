from __future__ import annotations

import base64
import json
import re

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from d365tool.store import open_store
from d365tool.ui.app import create_app

from .conftest import DEV, IMPORT_DATA, OP_ID, PROD, UAT, factory, sol_row, solution_zip

TOKEN = "test-token"
H = {"x-csrf-token": TOKEN}


@pytest.fixture
def app(envs, tmp_path):
    a = create_app(client_factory=factory, token=TOKEN, jobs_dir=tmp_path / "jobs")
    a.state.solutions.poll = 0
    return a


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def solutions(base: str, rows: list[dict]) -> None:
    respx.get(base + "solutions").mock(return_value=httpx.Response(200, json={"value": rows}))


def finish(app, html: str) -> str:
    """Wait for the task a response started and return its finished view."""
    m = re.search(r'id="soltask-([0-9a-f]+)"', html)
    assert m, html
    t = app.state.solutions.tasks.get(m.group(1))
    t.wait(10)
    assert t.done
    return TestClient(app).get(f"/solutions/task/{t.id}").text


def stage_ok(missing: bool = False) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "StageSolutionResults": {
                "StageSolutionStatus": "Passed",
                "SolutionDetails": {
                    "SolutionUniqueName": "ContosoCore",
                    "SolutionFriendlyName": "Contoso Core",
                    "SolutionVersion": "1.0.0.2",
                    "IsManaged": True,
                },
                "MissingDependencies": (
                    [
                        {
                            "RequiredComponentDisplayName": "Base table",
                            "RequiredSolutionName": "ContosoBase",
                        }
                    ]
                    if missing
                    else []
                ),
            }
        },
    )


@respx.mock
def test_nav_and_list(client):
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1"), sol_row("Basic", "1", visible=False)])
    t = client.get("/solutions?profile=dev").text
    assert 'data-nav="solutions"' in t and 'aria-current="page"' in t
    assert 'hx-get="/solutions/list?profile=dev"' in t
    t = client.get("/solutions/list?profile=dev").text
    assert "ContosoCore" in t and "Basic" not in t and "1 system and Microsoft solution hidden" in t
    t = client.get("/solutions/list?profile=dev&system=1").text
    assert "Basic" in t


@respx.mock
def test_detail_components_secrets_and_dependencies(client):
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1")])
    respx.get(DEV + "msdyn_solutioncomponentsummaries").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "msdyn_componenttypename": "Table",
                        "msdyn_displayname": "Project",
                        "msdyn_name": "con_project",
                        "msdyn_objectid": "t1",
                    },
                    {
                        "msdyn_componenttypename": "Environment Variable Definition",
                        "msdyn_name": "con_ApiKey",
                        "msdyn_objectid": "e1",
                    },
                    {
                        "msdyn_componenttypename": "Connection Reference",
                        "msdyn_name": "con_sql",
                        "msdyn_objectid": "c1",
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
    respx.get(DEV + "connectionreferences").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "connectionreferencelogicalname": "con_sql",
                        "connectorid": "/providers/Microsoft.PowerApps/apis/shared_sql",
                        "connectionid": None,
                    }
                ]
            },
        )
    )
    respx.get(url__startswith=DEV + "RetrieveDependenciesForUninstall").mock(
        return_value=httpx.Response(
            200, json={"value": [{"requiredcomponenttype": 1, "dependentcomponenttype": 60}]}
        )
    )
    t = client.get("/solutions/s/ContosoCore?profile=dev").text
    assert "Contoso Core" in t and "Export" in t and 'name="bump_to" value="1.0.0.2"' in t
    t = client.get("/solutions/s/ContosoCore/components?profile=dev").text
    assert "Tables" in t and "Project" in t and "Connection references" in t
    assert "con_ApiKey" in t and "s3cr3t" not in t and "Secret values are never read" in t
    assert "shared_sql" in t and "not set" in t
    t = client.get("/solutions/s/ContosoCore/dependencies?profile=dev").text
    assert "would block uninstalling" in t and "Form" in t


@respx.mock
def test_detail_unknown_solution(client):
    solutions(DEV, [])
    t = client.get("/solutions/s/Nope?profile=dev").text
    assert "No solution &#39;Nope&#39;" in t or "No solution 'Nope'" in t


@respx.mock
def test_compare_matrix_badges(client):
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.3"), sol_row("ContosoBase", "1.0")])
    solutions(UAT, [sol_row("ContosoCore", "1.0.0.1"), sol_row("ContosoBase", "1.0")])
    solutions(PROD, [sol_row("ContosoBase", "1.0")])
    page = client.get("/solutions/compare?envs=dev&envs=uat&envs=prod").text
    assert "/solutions/compare/matrix?envs=dev&amp;envs=uat&amp;envs=prod" in page
    t = client.get("/solutions/compare/matrix?envs=dev&envs=uat&envs=prod").text
    assert "v-newer" in t and "v-older" in t and "v-missing" in t
    row = t.split("ContosoBase")[1].split("</tr>")[0]
    assert row.count("v-same") == 3
    t = client.get("/solutions/compare/matrix?envs=dev&envs=uat&envs=prod&differs=1").text
    assert "ContosoCore" in t and "ContosoBase" not in t.split("<tbody>")[1]
    assert "border" not in t


def test_compare_needs_two(client):
    assert "Pick two to four" in client.get("/solutions/compare/matrix?envs=dev").text


@respx.mock
def test_compare_components(client):
    for base, comps in (
        (
            DEV,
            [
                {
                    "msdyn_componenttypename": "Web Resource",
                    "msdyn_name": "con_/a.js",
                    "msdyn_objectid": "1",
                }
            ],
        ),
        (UAT, [{"msdyn_componenttypename": "Form", "msdyn_name": "Main", "msdyn_objectid": "2"}]),
    ):
        solutions(base, [sol_row("ContosoCore", "1.0")])
        respx.get(base + "msdyn_solutioncomponentsummaries").mock(
            return_value=httpx.Response(200, json={"value": comps})
        )
    t = client.get("/solutions/compare/components?a=dev&b=uat&solution=ContosoCore").text
    assert "Only in uat" in t and "Main" in t and "Only in dev" in t and "con_/a.js" in t


@respx.mock
def test_export_saves_file_and_downloads(app, client, tmp_path):
    solutions(DEV, [sol_row("ContosoCore", "1.0.0.1")])
    respx.post(DEV + "ExportSolutionAsync").mock(
        return_value=httpx.Response(200, json={"AsyncOperationId": OP_ID, "ExportJobId": "j1"})
    )
    respx.get(DEV + f"asyncoperations({OP_ID})").mock(
        side_effect=[
            httpx.Response(200, json={"statuscode": 20}),
            httpx.Response(200, json={"statuscode": 30}),
        ]
    )
    respx.post(DEV + "DownloadSolutionExportData").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"zip").decode()}
        )
    )
    r = client.post(
        "/solutions/s/ContosoCore/export?profile=dev",
        data={"package": "managed", "use_async": "on", "folder": str(tmp_path), "profile": "dev"},
        headers=H,
    )
    done = finish(app, r.text)
    assert "Saved 3 bytes" in done and "ContosoCore_1_0_0_1_managed.zip" in done
    tid = re.search(r"/solutions/task/([0-9a-f]+)/file", done).group(1)
    assert client.get(f"/solutions/task/{tid}/file").content == b"zip"
    with open_store("dev") as s:
        assert s.list_runs(1)[0]["kind"] == "solution_export"


def test_export_needs_csrf(client, tmp_path):
    r = client.post("/solutions/s/ContosoCore/export?profile=dev", data={"folder": str(tmp_path)})
    assert r.status_code == 403


@respx.mock
def test_export_bump_on_read_only_is_refused(client, tmp_path):
    patch = respx.patch(url__regex=r".*/solutions\(")
    exp = respx.post(UAT + "ExportSolution")
    r = client.post(
        "/solutions/s/ContosoCore/export?profile=uat",
        data={"bump": "on", "bump_to": "1.0.0.2", "confirm_name": "uat", "folder": str(tmp_path)},
        headers=H,
    )
    assert "read-only" in r.text
    assert not patch.called and not exp.called


def upload(client, profile: str, data: bytes | None = None):
    return client.post(
        f"/solutions/import/stage?profile={profile}",
        data={"profile": profile},
        files={"file": ("ContosoCore.zip", data or solution_zip(), "application/zip")},
        headers=H,
    )


@respx.mock
def test_stage_then_refuse_on_read_only(app, client):
    respx.post(UAT + "StageSolution").mock(return_value=stage_ok(missing=True))
    solutions(UAT, [sol_row("ContosoCore", "1.0.0.3")])
    imp = respx.post(UAT + "ImportSolutionAsync")
    done = finish(app, upload(client, "uat").text)
    assert "ContosoBase" in done and "Dataverse refuses to import an older version" in done
    assert "read-only" in done and "sol-importform" not in done
    token = app.state.solutions.tasks._tasks
    tok = next(iter(token.values())).ctx["token"]
    r = client.post(
        "/solutions/import/run",
        data={"profile": "uat", "token": tok, "confirm_name": "uat", "mode": "update"},
        headers=H,
    )
    assert "read-only" in r.text
    assert not imp.called


def test_stage_rejects_a_non_solution(client):
    r = upload(client, "dev", b"not a zip")
    assert "Not a .zip" in r.text


def stage_and_token(app, client, base: str, profile: str) -> tuple[str, str]:
    respx.post(base + "StageSolution").mock(return_value=stage_ok())
    solutions(base, [sol_row("ContosoCore", "1.0.0.1")])
    done = finish(app, upload(client, profile).text)
    tok = re.search(r'name="token" value="([0-9a-f]+)"', done).group(1)
    return done, tok


def mock_import(base: str):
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
            httpx.Response(200, json={"progress": 50}),
            httpx.Response(200, json={"data": IMPORT_DATA}),
        ]
    )
    respx.get(url__startswith=base + "RetrieveFormattedImportJobResults").mock(
        return_value=httpx.Response(200, json={"FormattedResults": "<Workbook/>"})
    )
    return imp


@respx.mock
def test_import_with_typed_confirmation(app, client):
    done, tok = stage_and_token(app, client, DEV, "dev")
    assert "sol-importform" in done and "Type <strong>dev</strong> to confirm" in done
    assert "confirm_production" not in done
    imp = mock_import(DEV)
    r = client.post(
        "/solutions/import/run",
        data={"profile": "dev", "token": tok, "confirm_name": "nope", "mode": "update"},
        headers=H,
    )
    assert "doesn&#39;t match" in r.text or "doesn't match" in r.text
    assert not imp.called
    r = client.post(
        "/solutions/import/run",
        data={
            "profile": "dev",
            "token": tok,
            "confirm_name": "dev",
            "mode": "holding",
            "publish_workflows": "on",
        },
        headers=H,
    )
    out = finish(app, r.text)
    body = json.loads(imp.calls.last.request.content)
    assert body["HoldingSolution"] is True and body["PublishWorkflows"] is True
    assert "1 failure" in out and "con_code is missing" in out
    tid = re.search(r"/solutions/task/([0-9a-f]+)/log", out).group(1)
    assert client.get(f"/solutions/task/{tid}/log").text == "<Workbook/>"


@respx.mock
def test_production_import_needs_extra_confirmation(app, client):
    done, tok = stage_and_token(app, client, PROD, "prod")
    assert "Production environment" in done and 'name="confirm_production"' in done
    imp = mock_import(PROD)
    r = client.post(
        "/solutions/import/run",
        data={"profile": "prod", "token": tok, "confirm_name": "prod", "mode": "update"},
        headers=H,
    )
    assert "Production" in r.text and not imp.called
    r = client.post(
        "/solutions/import/run",
        data={
            "profile": "prod",
            "token": tok,
            "confirm_name": "prod",
            "mode": "update",
            "confirm_production": "on",
        },
        headers=H,
    )
    finish(app, r.text)
    assert imp.called


@respx.mock
def test_publish_guarded(app, client):
    assert "read-only" in client.get("/solutions/publish/confirm?profile=uat").text
    t = client.get("/solutions/publish/confirm?profile=prod").text
    assert 'name="confirm_production"' in t
    pub = respx.post(PROD + "PublishAllXml").mock(return_value=httpx.Response(204))
    r = client.post(
        "/solutions/publish", data={"profile": "prod", "confirm_name": "prod"}, headers=H
    )
    assert "Production" in r.text and 'name="confirm_name"' in r.text and not pub.called
    r = client.post(
        "/solutions/publish",
        data={"profile": "prod", "confirm_name": "prod", "confirm_production": "on"},
        headers=H,
    )
    assert "All customizations published" in finish(app, r.text)
    assert pub.called


@respx.mock
def test_publish_refused_on_read_only(client):
    pub = respx.post(UAT + "PublishAllXml")
    r = client.post("/solutions/publish", data={"profile": "uat", "confirm_name": "uat"}, headers=H)
    assert "read-only" in r.text and not pub.called


def test_import_page(client):
    t = client.get("/solutions/import?profile=uat").text
    assert 'type="file"' in t and "read-only" in t and 'hx-encoding="multipart/form-data"' in t
