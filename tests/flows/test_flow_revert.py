"""Reverting a flow run reverts its job runs in reverse order, as one plan with one
confirmation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import respx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "jobs"))
from revertfixtures import A1, A2, A3, CREATE_JOB, Service, metadata, update_job, write_csv  # noqa: E402

from d365tool.client import DataverseClient  # noqa: E402
from d365tool.config import AuthMode, Profile, save_profiles  # noqa: E402
from d365tool.jobs import runner as jr  # noqa: E402
from d365tool.jobs.flow_runner import (  # noqa: E402
    FlowOptions,
    FlowRun,
    default_launcher,
    execute_flow,
    load_flow,
)
from d365tool.revert.service import Connections, revert_dry_run, revert_for_real  # noqa: E402
from d365tool.revert.status import run_status  # noqa: E402
from d365tool.store import open_store  # noqa: E402

FLOW = """
flow: nightly-accounts
profile: dev
tasks:
  - {name: add, type: job, job: create.yaml}
  - {name: raise, type: job, job: update.yaml, after: [add]}
"""


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


async def nosleep(s: float) -> None:
    pass


def make_client(prof):
    return DataverseClient(prof, token_provider=Tokens(), sleep=nosleep, http2=False)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    save_profiles(
        {"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI, allow_writes=True)}
    )
    (tmp_path / "create.yaml").write_text(CREATE_JOB, encoding="utf-8")
    (tmp_path / "update.yaml").write_text(update_job(), encoding="utf-8")
    (tmp_path / "nightly.yaml").write_text(FLOW, encoding="utf-8")
    write_csv(tmp_path, "new.csv", [{"name": "Contoso N1", "limit": 10}])
    write_csv(tmp_path, "in.csv", [{"accountid": A1, "limit": 1500, "phone": "555-0201"}])
    meta = metadata()
    real = jr.run_job

    async def with_meta(job, *, control=None, resume_from=None, **kw):
        return await real(job, control=control, resume_from=resume_from, metadata=meta, **kw)

    monkeypatch.setattr(jr, "run_job", with_meta)
    fake = Service()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        fake.install(router)
        yield tmp_path, fake, meta


async def test_a_flow_revert_undoes_its_job_runs_in_reverse_order(setup):
    tmp_path, fake, meta = setup
    path = tmp_path / "nightly.yaml"
    rep = await execute_flow(
        load_flow(path),
        FlowRun(
            path=path,
            options=FlowOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
            profile_name="dev",
            launcher=default_launcher(client_factory=make_client),
        ),
    )
    assert rep.status == "succeeded", rep.errors
    assert [e["task"] for e in rep.job_logs] == ["add", "raise"]
    assert rep.revert["available"] is True
    made = [rid for rid in fake.rows if rid not in (A1, A2, A3)]
    assert len(made) == 1 and fake.rows[A1]["creditlimit"] == 1500.0
    client = make_client(Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI,
                                 allow_writes=True))  # fmt: skip
    with open_store("dev") as store:
        c = Connections(client_factory=lambda p: client, stores={"dev": store}, metadata=meta)
        assert run_status(store, store.get_run(rep.run_id))["available"] is True
        dry = await revert_dry_run(store, "dev", rep.run_id, conns=c)
        assert dry["status"] == "planned", dry["errors"]
        assert [line["job"] for line in dry["lines"]] == ["limits", "new-accounts"]
        fake.parts.clear()
        fake.multiple.clear()
        res = await revert_for_real(
            store, "dev", rep.run_id, conns=c, confirmed=True, plan_run=dry["run_id"]
        )
        assert res["status"] == "ok", res["errors"]
        assert [p.method for p in fake.parts] == ["PATCH", "DELETE"]
        assert fake.rows[A1]["creditlimit"] == 1000.0 and made[0] not in fake.rows
        flow_detail = json.loads(store.get_run(rep.run_id)["detail"])
        assert flow_detail["reverted_by"] == res["run_id"]
        for e in rep.job_logs:
            assert json.loads(store.get_run(e["run_id"])["detail"])["reverted_by"] == res["run_id"]
        st = run_status(store, store.get_run(rep.job_logs[0]["run_id"]))
        assert st["available"] is False and st["reverted_by"] == res["run_id"]
    await client.aclose()
