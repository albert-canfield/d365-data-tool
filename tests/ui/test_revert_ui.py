"""Revert a run from the app: offered on a real run's page, a dry run of the revert first
(with its workbook), the revert written only through the confirmation, refused on a
read-only environment; run history marks both runs."""

from __future__ import annotations

import asyncio
import re
import sys
import time
from pathlib import Path

import pytest
from conftest import TOKEN

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "jobs"))
from engine.conftest import FakeTokens  # noqa: E402
from revertfixtures import A1, A2, Service, metadata, update_job, write_csv  # noqa: E402

from d365tool.client import DataverseClient  # noqa: E402
from d365tool.config import AuthMode, Profile, save_profiles  # noqa: E402
from d365tool.jobs import load_job  # noqa: E402
from d365tool.jobs.runner import RunOptions, run_job  # noqa: E402
from d365tool.store import open_store  # noqa: E402

H = {"X-CSRF-Token": TOKEN}
URL = "https://org.crm.dynamics.com"


def profile(writes: bool) -> None:
    save_profiles({"dev": Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=writes)})


@pytest.fixture
def fake(offline):
    dv = Service()
    dv.install(offline)
    return dv


def real_run(tmp_path) -> int:
    rows = [
        {"accountid": A1, "limit": 1500, "phone": "555-0201"},
        {"accountid": A2, "limit": 2500, "phone": "555-0202"},
    ]
    write_csv(tmp_path, "in.csv", rows)
    meta = metadata()
    prof = Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=True)

    async def go() -> int:
        with open_store("dev") as store:
            for e in meta.list_entities():
                store.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())
            async with DataverseClient(prof, token_provider=FakeTokens(), http2=False) as c:
                rep = await run_job(
                    load_job(update_job()),
                    profile_name="dev",
                    profile=prof,
                    store=store,
                    client=c,
                    options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs"),
                    metadata=meta,
                )
        assert rep.status == "ok", rep.errors
        return rep.run_id

    return asyncio.run(go())


def wait(client, run_id: int, html: str, timeout: float = 20) -> str:
    tid = re.search(r'id="revert-([0-9a-f]+)"', html).group(1)
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/runs/{run_id}/revert/task/{tid}?profile=dev")
        assert r.status_code == 200
        if 'hx-trigger="every 1s"' not in r.text:
            return r.text
        time.sleep(0.05)
    raise AssertionError("revert did not finish")


def text(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def test_revert_from_the_run_page_with_a_dry_run_and_a_confirmation(client, tmp_path, fake):
    profile(True)
    run_id = real_run(tmp_path)
    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert f'href="/runs/{run_id}/revert?profile=dev"' in page and "Revert this run" in page

    r = client.get(f"/runs/{run_id}/revert?profile=dev")
    assert r.status_code == 200 and "A dry run of the revert comes first" in r.text
    html = wait(client, run_id, r.text)
    assert "Dry run of the revert" in html and "Nothing was written." in html
    assert "<code>account</code>" in html and URL in html
    assert "/revert/workbook?profile=dev" in html
    assert 'role="alertdialog"' in html and 'name="confirm" value="1"' in html
    assert fake.rows[A1]["creditlimit"] == 1500.0
    dry = int(re.search(r'name="plan" value="(\d+)"', html).group(1))
    wb = client.get(f"/runs/{dry}/revert/workbook?profile=dev")
    assert wb.status_code == 200 and wb.content[:2] == b"PK"

    assert client.post(f"/runs/{run_id}/revert/confirm?profile=dev",
                       data={"confirm": "1", "plan": str(dry)}).status_code == 403  # fmt: skip
    r = client.post(
        f"/runs/{run_id}/revert/confirm?profile=dev", headers=H, data={"plan": str(dry)}
    )
    assert "Confirm first" in r.text and fake.rows[A1]["creditlimit"] == 1500.0

    r = client.post(
        f"/runs/{run_id}/revert/confirm?profile=dev",
        headers=H,
        data={"confirm": "1", "plan": str(dry)},
    )
    html = wait(client, run_id, r.text)
    assert "Revert, written for real" in html and "Restored 2" in text(html), html
    assert fake.rows[A1]["creditlimit"] == 1000.0 and fake.rows[A2]["creditlimit"] == 2000.0
    rev = int(re.search(r"Open run (\d+)", html).group(1))

    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert f'Reverted by run <a href="/runs/{rev}?profile=dev">{rev}</a>' in page
    assert "Revert this run" not in page
    page = client.get(f"/runs/{rev}?profile=dev").text
    assert f'Reverts run <a href="/runs/{run_id}?profile=dev">{run_id}</a>' in page
    assert "Revert this revert" in page
    runs = client.get("/runs?profile=dev").text
    assert f'reverted by run <a href="/runs/{rev}?profile=dev">{rev}</a>' in runs
    assert f'reverts run <a href="/runs/{run_id}?profile=dev">{run_id}</a>' in runs


def test_a_read_only_environment_gets_only_the_dry_run(client, tmp_path, fake):
    profile(True)
    run_id = real_run(tmp_path)
    profile(False)
    html = wait(client, run_id, client.get(f"/runs/{run_id}/revert?profile=dev").text)
    assert "Nothing was written." in html and "read-only" in html
    assert 'name="confirm" value="1"' not in html
    dry = int(re.search(r"/runs/(\d+)/revert/workbook", html).group(1))
    r = client.post(
        f"/runs/{run_id}/revert/confirm?profile=dev",
        headers=H,
        data={"confirm": "1", "plan": str(dry)},
    )
    html = wait(client, run_id, r.text)
    assert "refused" in html and "read-only" in html
    assert fake.rows[A1]["creditlimit"] == 1500.0


def test_a_dry_run_page_offers_no_revert(client, tmp_path, fake):
    profile(True)
    write_csv(tmp_path, "in.csv", [{"accountid": A1, "limit": 1500, "phone": "x"}])
    meta = metadata()
    prof = Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=True)

    async def go() -> int:
        with open_store("dev") as store:
            async with DataverseClient(prof, token_provider=FakeTokens(), http2=False) as c:
                rep = await run_job(
                    load_job(update_job()), profile_name="dev", profile=prof, store=store,
                    client=c, metadata=meta,
                    options=RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", dry_run=True),
                )  # fmt: skip
        return rep.run_id

    run_id = asyncio.run(go())
    page = client.get(f"/runs/{run_id}?profile=dev").text
    assert "Revert this run" not in page
