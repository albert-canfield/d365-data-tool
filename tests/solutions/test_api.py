from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx

from d365tool.config import Profile
from d365tool.solutions import api, ops
from d365tool.solutions.api import ImportFailed, ImportOptions, SolutionError
from d365tool.solutions.components import Component, diff_components, group_components
from d365tool.solutions.guard import SolutionGuardError
from d365tool.store import open_store

from .conftest import DEV, IMPORT_DATA, OP_ID, PROD, SOL_ID, factory, sol_row, solution_zip

pytestmark = pytest.mark.usefixtures("envs")


def dev() -> Profile:
    return Profile(url="https://contoso-dev.crm.dynamics.com", allow_writes=True)


def op(status: int, msg: str = "") -> httpx.Response:
    return httpx.Response(200, json={"statuscode": status, "message": msg})


# reading


@respx.mock
async def test_list_hides_system_solutions():
    respx.get(DEV + "solutions").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    sol_row("ContosoCore", "1.0.0.1"),
                    sol_row("Default", "1.0", visible=True),
                    sol_row("Active", "1.0", visible=False),
                    sol_row("msdynce_Sales", "9.0", pub_unique="microsoftdynamics"),
                ]
            },
        )
    )
    async with factory(dev()) as c:
        every = await api.list_solutions(c)
        mine = await api.list_solutions(c, include_system=False)
    assert len(every) == 4
    assert [s.unique_name for s in mine] == ["ContosoCore"]
    s = mine[0]
    assert (s.publisher, s.prefix, s.version, s.managed) == ("Contoso", "con", "1.0.0.1", False)
    params = respx.calls.last.request.url.params
    assert "publisherid(" in params["$expand"]


def test_versions():
    assert api.compare_versions("1.0.10.0", "1.0.9.9") == 1
    assert api.compare_versions("1.0", "1.0.0.0") == 0
    assert api.next_version("1.2.3.4") == "1.2.3.5"
    assert api.next_version("2.0") == "2.0.0.1"


def test_compare_matrix_states():
    a = api._solution(sol_row("ContosoCore", "1.0.0.3"))
    b = api._solution(sol_row("ContosoCore", "1.0.0.1"))
    same_a = api._solution(sol_row("ContosoBase", "2.0.0.0"))
    same_b = api._solution(sol_row("ContosoBase", "2.0.0.0"))
    only = api._solution(sol_row("ContosoExtra", "1.0.0.0"))
    rows = api.compare_matrix({"dev": [a, same_a, only], "uat": [b, same_b]})
    by = {r["unique_name"]: r for r in rows}
    assert [c["state"] for c in by["ContosoCore"]["cells"]] == ["newer", "older"]
    assert [c["state"] for c in by["ContosoBase"]["cells"]] == ["same", "same"]
    assert not by["ContosoBase"]["differs"]
    assert [c["state"] for c in by["ContosoExtra"]["cells"]] == ["same", "missing"]
    assert by["ContosoExtra"]["differs"] and by["ContosoCore"]["differs"]


@respx.mock
async def test_components_from_summary():
    respx.get(DEV + "msdyn_solutioncomponentsummaries").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "msdyn_componenttype": 1,
                        "msdyn_componenttypename": "Table",
                        "msdyn_displayname": "Project",
                        "msdyn_name": "con_project",
                        "msdyn_objectid": "o1",
                        "msdyn_ismanaged": "false",
                    },
                    {
                        "msdyn_componenttype": 10112,
                        "msdyn_componenttypename": "Connection Reference",
                        "msdyn_name": "con_sharedsql",
                        "msdyn_objectid": "o2",
                    },
                    {
                        "msdyn_componenttype": 60,
                        "msdyn_componenttypename": "Form",
                        "msdyn_name": "Information",
                        "msdyn_primaryentityname": "con_project",
                        "msdyn_objectid": "o3",
                    },
                ]
            },
        )
    )
    async with factory(dev()) as c:
        comps, source = await api.solution_components(c, SOL_ID)
    assert source == "summary"
    groups = {g["id"]: g for g in group_components(comps)}
    assert set(groups) == {"tables", "connrefs", "forms"}
    assert comps[0].managed is False and comps[0].label == "Project"
    assert respx.calls.last.request.url.params["$filter"] == f"msdyn_solutionid eq {SOL_ID}"


@respx.mock
async def test_components_fall_back_and_resolve_names():
    respx.get(DEV + "msdyn_solutioncomponentsummaries").mock(
        return_value=httpx.Response(404, json={"error": {"message": "not found"}})
    )
    respx.get(DEV + "solutioncomponents").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {"componenttype": 1, "objectid": "E1"},
                    {"componenttype": 61, "objectid": "w1"},
                    {"componenttype": 2, "objectid": "a1"},
                ]
            },
        )
    )
    respx.get(DEV + "EntityDefinitions").mock(
        return_value=httpx.Response(
            200, json={"value": [{"MetadataId": "e1", "LogicalName": "con_project"}]}
        )
    )
    web = respx.get(DEV + "webresourceset").mock(
        return_value=httpx.Response(
            200, json={"value": [{"webresourceid": "w1", "name": "con_/scripts/form.js"}]}
        )
    )
    async with factory(dev()) as c:
        comps, source = await api.solution_components(c, SOL_ID)
    assert source == "solutioncomponent"
    names = {c.group: c.label for c in comps}
    assert names == {
        "tables": "con_project",
        "webresources": "con_/scripts/form.js",
        "columns": "a1",
    }
    assert "webresourceid eq w1" in web.calls.last.request.url.params["$filter"]


@respx.mock
async def test_environment_variables_never_show_secrets():
    respx.get(DEV + "environmentvariabledefinitions").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "schemaname": "con_ApiUrl",
                        "type": 100000000,
                        "defaultvalue": "https://api.example.invalid",
                        "environmentvariabledefinition_environmentvariablevalue": [
                            {"value": "https://uat.example.invalid"}
                        ],
                    },
                    {
                        "schemaname": "con_ApiKey",
                        "type": 100000005,
                        "defaultvalue": "should-not-show",
                        "environmentvariabledefinition_environmentvariablevalue": [
                            {"value": "vault-ref"}
                        ],
                    },
                ]
            },
        )
    )
    async with factory(dev()) as c:
        rows = await api.environment_variables(c, ["d1", "d2"])
    by = {r["schema_name"]: r for r in rows}
    assert by["con_ApiUrl"]["value"] == "https://uat.example.invalid"
    assert by["con_ApiKey"]["secret"] and by["con_ApiKey"]["value"] is None
    assert by["con_ApiKey"]["default"] is None
    assert "should-not-show" not in json.dumps(rows) and "vault-ref" not in json.dumps(rows)


@respx.mock
async def test_uninstall_dependencies():
    route = respx.get(url__startswith=DEV + "RetrieveDependenciesForUninstall").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "requiredcomponenttype": 1,
                        "requiredcomponentobjectid": "r1",
                        "dependentcomponenttype": 26,
                        "dependentcomponentobjectid": "d1",
                    }
                ]
            },
        )
    )
    async with factory(dev()) as c:
        deps = await api.uninstall_dependencies(c, "ContosoCore")
    assert deps[0]["required_type"] == "Table" and deps[0]["dependent_type"] == "View"
    assert "%27ContosoCore%27" in str(route.calls.last.request.url)


def test_diff_components():
    a = [Component(1, "Table", "1", "con_a"), Component(61, "Web resource", "2", "con_/x.js")]
    b = [Component(1, "Table", "1", "con_a"), Component(60, "Form", "3", "Main")]
    d = diff_components(a, b)
    assert [g["id"] for g in d["added"]] == ["forms"]
    assert [g["id"] for g in d["removed"]] == ["webresources"]


# export


@respx.mock
async def test_export_sync():
    route = respx.post(DEV + "ExportSolution").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"PK-zip").decode()}
        )
    )
    async with factory(dev()) as c:
        data = await api.export_solution(
            c, "ContosoCore", managed=True, settings=["autonumbering", "general"]
        )
    assert data == b"PK-zip"
    body = json.loads(route.calls.last.request.content)
    assert body == {
        "SolutionName": "ContosoCore",
        "Managed": True,
        "ExportAutoNumberingSettings": True,
        "ExportGeneralSettings": True,
    }


async def test_export_rejects_unknown_setting():
    with pytest.raises(SolutionError, match="Unknown export setting"):
        api.export_body("ContosoCore", False, ["nope"])


@respx.mock
async def test_export_async_polls_then_downloads():
    respx.post(DEV + "ExportSolutionAsync").mock(
        return_value=httpx.Response(200, json={"AsyncOperationId": OP_ID, "ExportJobId": "j1"})
    )
    respx.get(DEV + f"asyncoperations({OP_ID})").mock(side_effect=[op(0), op(20), op(30)])
    dl = respx.post(DEV + "DownloadSolutionExportData").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"zipdata").decode()}
        )
    )
    seen: list[str] = []
    async with factory(dev()) as c:
        data = await api.export_solution(
            c,
            "ContosoCore",
            managed=False,
            use_async=True,
            poll=0,
            progress=lambda m, p: seen.append(m),
        )
    assert data == b"zipdata"
    assert json.loads(dl.calls.last.request.content) == {"ExportJobId": "j1"}
    assert "In progress" in seen and seen[-1] == "Downloading"


@respx.mock
async def test_export_async_failure():
    respx.post(DEV + "ExportSolutionAsync").mock(
        return_value=httpx.Response(200, json={"AsyncOperationId": OP_ID, "ExportJobId": "j1"})
    )
    respx.get(DEV + f"asyncoperations({OP_ID})").mock(return_value=op(31, "Solution is too large"))
    async with factory(dev()) as c:
        with pytest.raises(SolutionError, match="Failed: Solution is too large"):
            await api.export_solution(c, "ContosoCore", managed=False, use_async=True, poll=0)


# zip and staging


def test_read_manifest():
    m = api.read_manifest(solution_zip("ContosoCore", "1.2.0.0", managed=False))
    assert (m.unique_name, m.version, m.managed, m.friendly_name) == (
        "ContosoCore",
        "1.2.0.0",
        False,
        "Contoso Core",
    )
    with pytest.raises(SolutionError, match="Not a .zip"):
        api.read_manifest(b"plain text")


def stage_response(missing: bool = False) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "StageSolutionResults": {
                "StageSolutionStatus": "Passed",
                "StageSolutionUploadId": "u1",
                "SolutionDetails": {
                    "SolutionUniqueName": "ContosoCore",
                    "SolutionFriendlyName": "Contoso Core",
                    "SolutionVersion": "1.0.0.2",
                    "IsManaged": True,
                },
                "SolutionValidationResults": [
                    {"SolutionValidationResultType": "Warning", "Message": "Old format"}
                ],
                "MissingDependencies": (
                    [
                        {
                            "RequiredComponentDisplayName": "Contoso Base Table",
                            "RequiredComponentType": "Entity",
                            "RequiredSolutionName": "ContosoBase",
                            "DependentComponentDisplayName": "Project",
                        }
                    ]
                    if missing
                    else []
                ),
                "SolutionComponentsDetails": [{}, {}, {}],
            }
        },
    )


@respx.mock
async def test_stage_reports_version_and_dependencies():
    route = respx.post(DEV + "StageSolution").mock(return_value=stage_response(missing=True))
    respx.get(DEV + "solutions").mock(
        return_value=httpx.Response(200, json={"value": [sol_row("ContosoCore", "1.0.0.1")]})
    )
    data = solution_zip()
    async with factory(dev()) as c:
        res = await api.stage_solution(c, data)
    assert json.loads(route.calls.last.request.content) == {
        "CustomizationFile": base64.b64encode(data).decode()
    }
    assert res.status == "Passed" and res.components == 3
    assert res.version_check[0] == "upgrade"
    assert res.missing[0]["required_solution"] == "ContosoBase"
    assert res.validation[0]["type"] == "Warning"
    assert not res.ok


# import


def import_routes(action: str = "ImportSolutionAsync", final: int = 30):
    imp = respx.post(DEV + action).mock(
        return_value=httpx.Response(200, json={"AsyncOperationId": OP_ID, "ImportJobKey": "k"})
    )
    respx.get(DEV + f"asyncoperations({OP_ID})").mock(
        side_effect=[op(10), op(20), op(final, "Import failed: missing column")]
    )
    respx.get(url__regex=r".*/importjobs\([^)]+\)").mock(
        side_effect=[
            httpx.Response(200, json={"progress": 10.0}),
            httpx.Response(200, json={"progress": 55.5}),
            httpx.Response(200, json={"data": IMPORT_DATA}),
        ]
    )
    respx.get(url__startswith=DEV + "RetrieveFormattedImportJobResults").mock(
        return_value=httpx.Response(200, json={"FormattedResults": "<Workbook/>"})
    )
    return imp


@respx.mock
async def test_import_polls_progress_and_reads_the_log():
    imp = import_routes()
    seen: list[tuple[str, float | None]] = []
    opts = ImportOptions(overwrite_unmanaged=True, publish_workflows=False)
    async with factory(dev()) as c:
        res = await api.import_solution(
            c, solution_zip(), opts, poll=0, progress=lambda m, p: seen.append((m, p))
        )
    body = json.loads(imp.calls.last.request.content)
    assert body["OverwriteUnmanagedCustomizations"] is True
    assert body["PublishWorkflows"] is False
    assert "HoldingSolution" not in body and body["ImportJobId"] == res.job_id
    assert ("In progress", 55.5) in seen
    assert res.failures == 1 and res.warnings == 1 and len(res.results) == 3
    assert res.results[1]["kind"] == "entities" and "con_code" in res.results[1]["error"]
    assert res.formatted == "<Workbook/>"


@respx.mock
async def test_import_failure_keeps_the_log():
    import_routes(final=31)
    async with factory(dev()) as c:
        with pytest.raises(ImportFailed, match="missing column") as e:
            await api.import_solution(c, solution_zip(), ImportOptions(), poll=0)
    assert e.value.result.failures == 1


@respx.mock
async def test_holding_import_then_apply_upgrade():
    imp = import_routes()
    promote = respx.post(DEV + "DeleteAndPromote").mock(
        return_value=httpx.Response(200, json={"SolutionId": "new-id"})
    )
    opts = ImportOptions(mode="holding", apply_upgrade=True)
    async with factory(dev()) as c:
        res = await api.import_solution(c, solution_zip(), opts, poll=0)
    assert json.loads(imp.calls.last.request.content)["HoldingSolution"] is True
    assert json.loads(promote.calls.last.request.content) == {"UniqueName": "ContosoCore"}
    assert res.promoted == "new-id"


@respx.mock
async def test_upgrade_mode_uses_stage_and_upgrade():
    imp = import_routes("StageAndUpgradeAsync")
    async with factory(dev()) as c:
        await api.import_solution(c, solution_zip(), ImportOptions(mode="upgrade"), poll=0)
    assert imp.called


@respx.mock
async def test_set_version_and_publish():
    patch = respx.patch(DEV + f"solutions({SOL_ID})").mock(return_value=httpx.Response(204))
    pub = respx.post(DEV + "PublishAllXml").mock(return_value=httpx.Response(204))
    async with factory(dev()) as c:
        await api.set_version(c, SOL_ID, "1.0.0.9")
        await api.publish_all(c)
        with pytest.raises(SolutionError):
            await api.set_version(c, SOL_ID, "one")
    assert json.loads(patch.calls.last.request.content) == {"version": "1.0.0.9"}
    assert patch.calls.last.request.headers["If-Match"] == "*"
    assert pub.called


# guarded operations


@respx.mock
async def test_import_refused_on_read_only_environment(envs):
    route = respx.post(url__regex=r".*ImportSolutionAsync$")
    with pytest.raises(SolutionGuardError, match="read-only"):
        await ops.import_(
            "uat",
            envs["uat"],
            factory,
            solution_zip(),
            ImportOptions(),
            confirm_name="uat",
            confirm_production=True,
        )
    assert not route.called


@respx.mock
async def test_import_needs_the_typed_name(envs):
    route = respx.post(url__regex=r".*ImportSolutionAsync$")
    with pytest.raises(SolutionGuardError, match="doesn't match"):
        await ops.import_(
            "dev",
            envs["dev"],
            factory,
            solution_zip(),
            ImportOptions(),
            confirm_name="prod",
            confirm_production=False,
        )
    assert not route.called


@respx.mock
async def test_production_needs_the_extra_confirmation(envs):
    route = respx.post(PROD + "PublishAllXml").mock(return_value=httpx.Response(204))
    with pytest.raises(SolutionGuardError, match="Production"):
        await ops.publish(
            "prod", envs["prod"], factory, confirm_name="prod", confirm_production=False
        )
    assert not route.called
    await ops.publish("prod", envs["prod"], factory, confirm_name="prod", confirm_production=True)
    assert route.called
    with open_store("prod") as s:
        run = s.list_runs(1)[0]
    assert (run["kind"], run["status"]) == ("solution_publish", "ok")


@respx.mock
async def test_stage_is_a_dry_run_and_recorded(envs):
    respx.post(DEV + "StageSolution").mock(return_value=stage_response())
    respx.get(DEV + "solutions").mock(return_value=httpx.Response(200, json={"value": []}))
    imp = respx.post(DEV + "ImportSolutionAsync")
    res = await ops.stage("dev", envs["dev"], factory, solution_zip(), "ContosoCore.zip")
    assert res.version_check[0] == "new" and res.ok
    assert not imp.called
    with open_store("dev") as s:
        run = s.list_runs(1)[0]
    assert run["kind"] == "solution_import" and run["status"] == "planned"
    assert json.loads(run["detail"])["dry_run"] is True


@respx.mock
async def test_export_writes_file_and_records_run(envs, tmp_path):
    respx.get(DEV + "solutions").mock(
        return_value=httpx.Response(200, json={"value": [sol_row("ContosoCore", "1.0.0.4")]})
    )
    respx.post(DEV + "ExportSolution").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"zip!").decode()}
        )
    )
    path, sol, size = await ops.export(
        "dev", envs["dev"], factory, "ContosoCore", tmp_path, managed=True
    )
    assert path == tmp_path / "ContosoCore_1_0_0_4_managed.zip"
    assert path.read_bytes() == b"zip!" and size == 4
    with open_store("dev") as s:
        run = s.list_runs(1)[0]
    assert run["kind"] == "solution_export" and run["status"] == "ok"
    assert json.loads(run["detail"])["file"] == str(path)


@respx.mock
async def test_export_version_bump_is_guarded(envs, tmp_path):
    patch = respx.patch(url__regex=r".*/solutions\(.*\)$")
    with pytest.raises(SolutionGuardError, match="read-only"):
        await ops.export(
            "uat",
            envs["uat"],
            factory,
            "ContosoCore",
            tmp_path,
            managed=False,
            bump_to="1.0.0.5",
            confirm_name="uat",
            confirm_production=True,
        )
    assert not patch.called


@respx.mock
async def test_export_version_bump(envs, tmp_path):
    respx.get(DEV + "solutions").mock(
        return_value=httpx.Response(200, json={"value": [sol_row("ContosoCore", "1.0.0.4")]})
    )
    patch = respx.patch(DEV + f"solutions({SOL_ID})").mock(return_value=httpx.Response(204))
    respx.post(DEV + "ExportSolution").mock(
        return_value=httpx.Response(
            200, json={"ExportSolutionFile": base64.b64encode(b"zip!").decode()}
        )
    )
    path, sol, _ = await ops.export(
        "dev",
        envs["dev"],
        factory,
        "ContosoCore",
        tmp_path,
        managed=False,
        bump_to="1.0.0.5",
        confirm_name="dev",
        confirm_production=False,
    )
    assert json.loads(patch.calls.last.request.content) == {"version": "1.0.0.5"}
    assert path.name == "ContosoCore_1_0_0_5.zip" and sol.version == "1.0.0.5"


@respx.mock
async def test_failed_import_is_recorded(envs):
    import_routes(final=31)
    with pytest.raises(ImportFailed):
        await ops.import_(
            "dev",
            envs["dev"],
            factory,
            solution_zip(),
            ImportOptions(),
            confirm_name="dev",
            confirm_production=False,
            poll=0,
        )
    with open_store("dev") as s:
        run = s.list_runs(1)[0]
    assert run["status"] == "failed" and run["rows_failed"] == 1
