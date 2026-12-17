"""Writes through a profile with Run as (connection-level impersonation)."""

from __future__ import annotations

import csv
import json

import httpx
import pytest
import respx

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile, RunAs
from d365tool.write import WriteSpec, execute_plan, plan_write

from .batchfake import BatchFake
from .conftest import BASE, FakeTokens
from .featuremeta import metadata as feature_metadata

APP = "bbbbbbbb-0000-0000-0000-000000000002"
OID = "cccccccc-0000-0000-0000-000000000003"
U1 = "b1b1b1b1-0000-0000-0000-000000000001"
ME = "b1b1b1b1-0000-0000-0000-0000000000ff"
C1 = "c1c1c1c1-0000-0000-0000-000000000001"


@pytest.fixture
def profile() -> Profile:
    return Profile(
        url="https://org.crm.dynamics.com",
        auth=AuthMode.AZCLI,
        allow_writes=True,
        impersonate=RunAs(id=APP, name="Integration - Data Tools", object_id=OID),
    )


@pytest.fixture
def client(profile):
    return DataverseClient(profile, token_provider=FakeTokens(), http2=False)


def ids_response(request: httpx.Request) -> httpx.Response:
    n = len(json.loads(request.content)["Targets"])
    return httpx.Response(
        200, json={"Ids": [f"99999999-0000-0000-0000-00000000000{i}" for i in range(n)]}
    )


async def run(store, client, profile, rows, tmp_path, **kw):
    s = WriteSpec.model_validate({"entity": "contact", **kw})
    meta = feature_metadata()
    p = await plan_write(rows, s, store=store, profile_name="dev", client=client, metadata=meta)
    return p, await execute_plan(
        p.id,
        client=client,
        store=store,
        profile_name="dev",
        profile=profile,
        log_root=tmp_path / "logs",
    )


async def test_writes_act_as_the_profiles_run_as_user(store, client, profile, tmp_path):
    with respx.mock(assert_all_mocked=True) as router:
        sent = router.post(BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple").mock(
            side_effect=ids_response
        )
        async with client:
            p, result = await run(
                store, client, profile, [{"lastname": "Contoso"}], tmp_path, action="create"
            )
    assert p.caller is None
    assert sent.calls.last.request.headers["CallerObjectId"] == OID
    assert result.acting_as == {"id": APP, "name": "Integration - Data Tools"}
    stored = json.loads(store.get_write_run(result.run_id)["summary_json"])
    assert stored["acting_as"]["name"] == "Integration - Data Tools"
    with next((tmp_path / "logs").glob("**/summary.csv")).open(encoding="utf-8") as fh:
        [summary] = list(csv.DictReader(fh))
    assert "Integration - Data Tools" in summary["impersonated_user"]
    log = next((tmp_path / "logs").glob("**/run.log")).read_text()
    assert "writing as Integration - Data Tools" in log


async def test_batch_parts_carry_the_run_as_header(store, client, profile, tmp_path):
    batch = BatchFake()
    with respx.mock(assert_all_mocked=True) as router:
        router.post(BASE + "$batch").mock(side_effect=batch)
        async with client:
            await run(
                store,
                client,
                profile,
                [{"contactid": C1}],
                tmp_path,
                action="delete",
                match={"primary_key": "contactid"},
            )
    [part] = batch.of("DELETE")
    assert part.headers["CallerObjectId"] == OID


async def test_a_destinations_own_impersonate_wins(store, client, profile, tmp_path):
    batch = BatchFake()
    with respx.mock(assert_all_mocked=True) as router:
        router.get(BASE + "systemusers").respond(
            200, json={"value": [{"systemuserid": U1, "fullname": "Ana Lopez"}]}
        )
        who = router.get(BASE + "WhoAmI").respond(200, json={"UserId": ME})
        router.get(
            url__regex=r".*/systemusers\(" + ME + r"\)/Microsoft\.Dynamics\.CRM\."
            r"RetrieveUserPrivilegeByPrivilegeName.*"
        ).respond(200, json={"RolePrivileges": [{"Depth": "Global"}]})
        outer = router.post(BASE + "$batch").mock(side_effect=batch)
        async with client:
            _, result = await run(
                store,
                client,
                profile,
                [{"contactid": C1}],
                tmp_path,
                action="delete",
                match={"primary_key": "contactid"},
                options={"impersonate": U1},
            )
    # The privilege check is about the signed-in user, not the Run as user.
    assert "CallerObjectId" not in who.calls.last.request.headers
    [part] = batch.of("DELETE")
    assert part.headers["MSCRMCallerID"] == U1 and "CallerObjectId" not in part.headers
    assert "CallerObjectId" not in outer.calls.last.request.headers
    assert result.acting_as == {"id": U1, "name": "Ana Lopez"}
