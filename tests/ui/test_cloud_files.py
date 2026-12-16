"""Cloud-only (iCloud / OneDrive) job files: listed without reading, opened with a waiting page."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cloud_fixtures import pretend_dataless
from conftest import TOKEN

from d365tool import oscompat
from d365tool.projects import counts
from d365tool.ui import cloud
from d365tool.ui.workspace import Workspace

JOB = "job: contoso-load\nprofile: dev\nsources: {}\nsteps: []\ndestinations: []\n"
CSV_JOB = """\
job: contoso-csv
profile: dev
sources:
  input: {type: csv, path: data/people.csv}
destinations:
- {type: csv, from: input, path: out/x.csv}
"""


def _job(jobs: Path, name: str, text: str = JOB) -> Path:
    p = jobs / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# oscompat


def test_is_dataless_reads_the_macos_flag(monkeypatch, tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("x", encoding="utf-8")
    real = os.lstat

    def fake_lstat(path, *a, **kw):
        st = real(path, *a, **kw)
        return SimpleNamespace(st_flags=oscompat.SF_DATALESS, st_mode=st.st_mode)

    monkeypatch.setattr(oscompat.sys, "platform", "darwin")
    monkeypatch.setattr(oscompat.os, "lstat", fake_lstat)
    assert oscompat.is_dataless(p)
    monkeypatch.setattr(oscompat.os, "lstat", lambda *a, **kw: SimpleNamespace(st_flags=0))
    assert not oscompat.is_dataless(p)


def test_is_dataless_reads_the_onedrive_attribute(monkeypatch, tmp_path):
    monkeypatch.setattr(oscompat.sys, "platform", "win32")
    attrs = oscompat.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    monkeypatch.setattr(
        oscompat.os, "lstat", lambda *a, **kw: SimpleNamespace(st_file_attributes=attrs)
    )
    assert oscompat.is_dataless(tmp_path)


def test_is_dataless_is_false_for_ordinary_and_missing_files(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("x", encoding="utf-8")
    assert not oscompat.is_dataless(p)
    assert not oscompat.is_dataless(tmp_path / "missing.yaml")
    assert not oscompat.is_dataless("\x00bad")
    if sys.platform not in ("darwin", "win32"):
        assert not oscompat.is_dataless(tmp_path)


def test_request_download_runs_once_per_path_in_the_background(monkeypatch, tmp_path):
    started: list[str] = []
    gate = threading.Event()

    def fake_download(path: str) -> None:
        started.append(path)
        gate.wait(5)
        oscompat._download_slots.release()

    monkeypatch.setattr(oscompat, "_download", fake_download)
    monkeypatch.setattr(oscompat, "_download_requested", {})
    t0 = time.monotonic()
    assert oscompat.request_download(tmp_path / "a.yaml")
    assert not oscompat.request_download(tmp_path / "a.yaml")  # asked a moment ago
    assert oscompat.request_download(tmp_path / "a.yaml", force=True)
    assert time.monotonic() - t0 < 1  # never waits for the download
    gate.set()
    for _ in range(100):
        if len(started) == 2:
            break
        time.sleep(0.01)
    assert started == [str(tmp_path / "a.yaml")] * 2


def test_materialise_reads_cloud_only_files_of_a_folder(monkeypatch, tmp_path):
    (tmp_path / "sub").mkdir()
    a, b = tmp_path / "a.yaml", tmp_path / "sub" / "b.yaml"
    for p in (a, b):
        p.write_text("x", encoding="utf-8")
    read: list[str] = []
    monkeypatch.setattr(oscompat, "is_dataless", lambda p: str(p) == str(b))
    monkeypatch.setattr(oscompat, "_read_one_byte", read.append)
    oscompat._materialise(str(tmp_path))
    assert read == [str(b)]


def test_wait_until_local_gives_up_after_the_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(oscompat, "is_dataless", lambda p: True)
    monkeypatch.setattr(oscompat, "request_download", lambda p, **kw: True)
    t0 = time.monotonic()
    assert not oscompat.wait_until_local(tmp_path, timeout=0.2, poll=0.05)
    assert time.monotonic() - t0 < 1
    monkeypatch.setattr(oscompat, "is_dataless", lambda p: False)
    assert oscompat.wait_until_local(tmp_path, timeout=0.2)


# the jobs list


def test_listing_never_reads_a_cloud_only_file(monkeypatch, tmp_path):
    jobs = tmp_path / "jobs"
    _job(jobs, "local.yaml")
    cloudy = _job(jobs, "cloudy.yaml")
    requested = pretend_dataless(monkeypatch, {cloudy})
    real = Path.read_text

    def guarded(self, *a, **kw):
        assert self != cloudy, "a cloud-only file was read"
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", guarded)
    entries = {e.ref: e for e in Workspace(jobs).jobs()}
    assert entries["local.yaml"].name == "contoso-load"
    assert not entries["local.yaml"].cloud
    assert entries["cloudy.yaml"].cloud and entries["cloudy.yaml"].name == "cloudy"
    assert "downloading" in (entries["cloudy.yaml"].error or "")
    assert str(jobs.resolve()) in requested
    assert [e.ref for e in Workspace(jobs).flows()] == []


def test_listing_skips_a_cloud_only_folder_and_asks_for_it(monkeypatch, tmp_path):
    jobs = tmp_path / "jobs"
    _job(jobs, "sub/inside.yaml")
    requested = pretend_dataless(monkeypatch, {jobs / "sub"})
    assert Workspace(jobs).jobs() == []
    assert str(jobs.resolve() / "sub") in requested


def test_listing_reuses_parsed_files_until_they_change(monkeypatch, tmp_path):
    jobs = tmp_path / "jobs"
    p = _job(jobs, "a.yaml")
    ws = Workspace(jobs)
    assert ws.jobs()[0].name == "contoso-load"
    calls = []
    real = Path.read_text
    monkeypatch.setattr(
        Path, "read_text", lambda self, *a, **kw: calls.append(self) or real(self, *a, **kw)
    )
    ws.jobs()
    assert calls == []
    p.write_text(JOB.replace("contoso-load", "contoso-renamed-load"), encoding="utf-8")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 10**9))
    assert ws.jobs()[0].name == "contoso-renamed-load"


def test_project_counts_skip_cloud_only_files(monkeypatch, tmp_path):
    _job(tmp_path, "a.yaml")
    b = _job(tmp_path, "b.yaml")
    pretend_dataless(monkeypatch, {b})
    assert counts(tmp_path) == {"jobs": 1, "flows": 0}


def test_jobs_page_shows_the_badge_and_refreshes(client, jobs_dir, monkeypatch):
    _job(jobs_dir, "local.yaml")
    cloudy = _job(jobs_dir, "cloudy.yaml")
    pretend_dataless(monkeypatch, {cloudy})
    r = client.get("/jobs")
    assert r.status_code == 200
    assert "downloading" in r.text
    assert 'hx-trigger="every 5s"' in r.text
    assert 'class="badge on"' in r.text


# opening


def test_opening_a_cloud_only_job_shows_a_waiting_page(client, jobs_dir, monkeypatch):
    cloudy = _job(jobs_dir, "cloudy.yaml")
    requested = pretend_dataless(monkeypatch, {cloudy})
    r = client.get("/jobs/edit", params={"job": "cloudy.yaml"})
    assert r.status_code == 503
    assert "Still downloading" in r.text and "cloudy.yaml" in r.text
    token = r.text.split("/cloud/status/")[1].split('"')[0]
    assert str(cloudy) in requested

    s = client.get(f"/cloud/status/{token}")
    assert s.status_code == 200 and "HX-Refresh" not in s.headers
    pretend_dataless(monkeypatch, set())
    s = client.get(f"/cloud/status/{token}")
    assert s.headers.get("HX-Refresh") == "true"
    assert client.get("/jobs/edit", params={"job": "cloudy.yaml"}).status_code == 200


def test_a_fragment_retries_itself_with_a_counter(client, jobs_dir, monkeypatch):
    cloudy = _job(jobs_dir, "cloudy.yaml")
    pretend_dataless(monkeypatch, {cloudy})
    r = client.get(
        "/jobs/node/form", params={"job": "cloudy.yaml", "node": "job"}, headers={"HX-Request": "1"}
    )
    assert r.status_code == 200
    assert 'hx-trigger="load delay:3s"' in r.text
    assert "/jobs/node/form?job=cloudy.yaml" in r.text.replace("&amp;", "&")
    assert '"X-Cloud-Wait": "1"' in r.text
    r = client.get(
        "/jobs/node/form",
        params={"job": "cloudy.yaml", "node": "job"},
        headers={"HX-Request": "1", "X-Cloud-Wait": "999"},
    )
    assert "hx-get" not in r.text and "has not downloaded" in r.text


def test_a_form_post_on_a_cloud_only_job_is_not_replayed(client, jobs_dir, monkeypatch):
    cloudy = _job(jobs_dir, "cloudy.yaml")
    pretend_dataless(monkeypatch, {cloudy})
    r = client.post(
        "/jobs/rename",
        params={"job": "cloudy.yaml"},
        data={"csrf": TOKEN, "name": "x"},
        headers={"HX-Request": "1"},
    )
    assert r.status_code == 200
    assert "/cloud/status/" in r.text and "/jobs/rename" not in r.text
    assert cloudy.read_text(encoding="utf-8") == JOB


def test_code_view_and_history_wait_for_the_file(client, jobs_dir, monkeypatch):
    cloudy = _job(jobs_dir, "cloudy.yaml")
    pretend_dataless(monkeypatch, {cloudy})
    assert client.get("/jobs/code", params={"job": "cloudy.yaml"}).status_code == 503
    r = client.get(
        "/jobs/code/text", params={"job": "cloudy.yaml"}, headers={"Accept": "application/json"}
    )
    assert r.status_code == 503 and r.json()["downloading"] is True


def test_a_cloud_only_history_blocks_editing_until_it_arrives(client, jobs_dir, monkeypatch):
    _job(jobs_dir, "a.yaml")
    index = jobs_dir / ".d365-history" / "a.yaml.json"
    index.parent.mkdir()
    index.write_text("{}", encoding="utf-8")
    pretend_dataless(monkeypatch, {index})
    assert client.get("/jobs/edit", params={"job": "a.yaml"}).status_code == 503


def test_validate_reports_a_cloud_only_data_file(client, jobs_dir, monkeypatch):
    _job(jobs_dir, "a.yaml", CSV_JOB)
    data = jobs_dir / "data" / "people.csv"
    data.parent.mkdir()
    data.write_text("a\n1\n", encoding="utf-8")
    pretend_dataless(monkeypatch, {data})
    r = client.post(
        "/jobs/validate", params={"job": "a.yaml"}, data={"csrf": TOKEN, "offline": "1"}
    )
    assert r.status_code == 200
    assert "people.csv is still downloading" in r.text


def test_preview_of_a_cloud_only_data_file_says_so(client, jobs_dir, monkeypatch):
    _job(jobs_dir, "a.yaml", CSV_JOB)
    data = jobs_dir / "data" / "people.csv"
    data.parent.mkdir()
    data.write_text("a\n1\n", encoding="utf-8")
    pretend_dataless(monkeypatch, {data})
    r = client.post(
        "/jobs/preview", params={"job": "a.yaml", "node": "source:input"}, data={"csrf": TOKEN}
    )
    assert r.status_code == 200
    assert "still downloading" in r.text


def test_cloud_status_for_an_unknown_token(client):
    r = client.get("/cloud/status/nope")
    assert r.status_code == 200 and "Reload" in r.text


def test_cloud_status_gives_up(monkeypatch, tmp_path):
    p = tmp_path / "a.yaml"
    pretend_dataless(monkeypatch, {p})
    token = cloud._token_for(p)
    with cloud._lock:
        cloud._pending[token] = (str(p), time.monotonic() - cloud.GIVE_UP_SECONDS - 1)
    from starlette.testclient import TestClient

    from d365tool.ui.app import create_app

    with pytest.MonkeyPatch.context():
        c = TestClient(create_app(jobs_dir=tmp_path, token=TOKEN))
        r = c.get(f"/cloud/status/{token}")
    assert r.status_code == 286 and "Still not downloaded" in r.text
