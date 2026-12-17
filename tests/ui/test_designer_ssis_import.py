from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest
from conftest import TOKEN

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

from ssis_fixtures import build_package  # noqa: E402

from d365tool.jobs import load_job  # noqa: E402

H = {"X-CSRF-Token": TOKEN}


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


def test_jobs_page_opens_the_import_panel(client, jobs_dir):
    (jobs_dir / "legacy").mkdir()
    (jobs_dir / "legacy" / "Mini.dtsx").write_text(build_package(), encoding="utf-8")
    r = client.get("/jobs?import=ssis")
    assert r.status_code == 200
    assert '<details class="card ssisimport" id="import-ssis" open>' in r.text
    assert 'data-ref="jobs:legacy/Mini.dtsx"' in r.text and 'role="combobox"' in r.text
    assert "open>" not in client.get("/jobs").text.split('id="import-ssis"')[1][:5]


def test_import_from_a_path_inside_the_jobs_folder(client, jobs_dir):
    (jobs_dir / "legacy").mkdir()
    (jobs_dir / "legacy" / "Mini.dtsx").write_text(build_package(), encoding="utf-8")
    r = client.post("/jobs/import-ssis", data={"path": "legacy/Mini.dtsx"}, headers=H)
    assert r.status_code == 200, r.text
    assert "Imported <strong>Mini</strong> into <code>imported/mini</code>: 3 jobs" in r.text
    assert "/jobs/edit?job=imported/mini/load-prices.yaml" in r.text
    assert load_job(jobs_dir / "imported" / "mini" / "load-prices.yaml").job == "load-prices"
    assert (jobs_dir / "imported" / "mini" / "report.md").exists()
    again = client.post("/jobs/import-ssis", data={"path": "legacy"}, headers=H)
    assert "into <code>imported/legacy</code>" in again.text
    listing = client.get("/jobs?folder=imported/mini")
    assert "imported/mini/load-prices.yaml" in listing.text


def test_import_from_an_uploaded_zip(client, jobs_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Contoso/Mini.dtsx", build_package())
    files = {"zip": ("Contoso.zip", buf.getvalue(), "application/zip")}
    r = client.post("/jobs/import-ssis", files=files, headers=H)
    assert r.status_code == 200, r.text
    assert "into <code>imported/contoso</code>" in r.text
    assert (jobs_dir / ".ssis-uploads" / "Contoso" / "Contoso" / "Mini.dtsx").exists()


def test_import_refusals(client, jobs_dir, tmp_path):
    outside = tmp_path / "outside.dtsx"
    outside.write_text(build_package(), encoding="utf-8")
    r = client.post("/jobs/import-ssis", data={"path": "../outside.dtsx"}, headers=H)
    assert "must stay inside the jobs folder" in r.text
    r = client.post("/jobs/import-ssis", data={"path": ""}, headers=H)
    assert "pick a project" in r.text
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../evil.dtsx", "x")
    r = client.post("/jobs/import-ssis", files={"zip": ("evil.zip", buf.getvalue())}, headers=H)
    assert "unsafe path" in r.text
    assert not (tmp_path / "evil.dtsx").exists()
    r = client.post("/jobs/import-ssis", data={"path": "legacy/x.dtsx"})
    assert r.status_code == 403
