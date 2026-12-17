from __future__ import annotations

import base64
import json

from d365tool.desktop.bridge import PAGE_JS, Api, safe_filename, update_js, zoom_js


def test_save_download_writes_chosen_path(tmp_path):
    asked = []

    def ask(name):
        asked.append(name)
        return str(tmp_path / name)

    api = Api(ask_save_path=ask)
    out = api.save_download("../../etc/query.csv", base64.b64encode(b"a,b\n1,2\n").decode())
    assert asked == ["query.csv"]
    assert (tmp_path / "query.csv").read_bytes() == b"a,b\n1,2\n"
    assert out == str(tmp_path / "query.csv")


def test_save_download_cancelled(tmp_path):
    api = Api(ask_save_path=lambda n: None)
    assert api.save_download("x.csv", base64.b64encode(b"x").decode()) is None
    assert not any(tmp_path.iterdir())


def test_open_external_only_web_links():
    opened = []
    api = Api(ask_save_path=lambda n: None, open_url=opened.append)
    assert api.open_external("https://github.com/x")
    assert not api.open_external("file:///etc/passwd")
    assert not api.open_external("javascript:alert(1)")
    assert opened == ["https://github.com/x"]


def test_dismiss_and_errors_forwarded():
    seen = []
    api = Api(
        ask_save_path=lambda n: None,
        on_dismiss_update=seen.append,
        on_error=seen.append,
        on_install_update=lambda: seen.append("install"),
        on_update_later=lambda: seen.append("later"),
    )
    api.dismiss_update("1.2.3")
    api.report_error("boom")
    api.install_update()
    api.update_later()
    assert seen == ["1.2.3", "boom", "install", "later"]


def test_safe_filename():
    assert safe_filename("a<b>:c?.csv") == "a_b__c_.csv"
    assert safe_filename("..") == "download"
    assert safe_filename(r"C:\x\y.xlsx") == "y.xlsx"


def test_scripts():
    view = {"stage": "offer", "version": "1.2.0", "url": 'https://x/"quoted"'}
    js = update_js(view)
    assert json.dumps(view) in js and "install_update" in js and "update_later" in js
    assert update_js(None).rstrip().endswith("(null);")
    assert zoom_js(1.1) == "document.documentElement.style.zoom = 1.1;"
    assert "save_download" in PAGE_JS and "open_external" in PAGE_JS


def test_api_has_no_public_attributes():
    api = Api(ask_save_path=lambda n: None)
    public = [k for k in vars(api) if not k.startswith("_")]
    assert public == []


def test_pick_project_folder_grants_the_folder(tmp_path):
    from d365tool import projects

    picked = tmp_path / "srv" / "Contoso"
    picked.mkdir(parents=True)
    calls = []

    def ask(kind, filters):
        calls.append((kind, filters))
        return str(picked)

    assert not projects.granted(picked)
    api = Api(ask_save_path=lambda n: None, ask_open_path=ask)
    assert api.pick_project_folder() == str(picked.resolve())
    assert calls == [("folder", [])]
    assert projects.granted(picked / "sub") and projects.allowed_folder(picked)
    assert (
        Api(ask_save_path=lambda n: None, ask_open_path=lambda k, f: None).pick_project_folder()
        is None
    )


def test_reveal_only_listed_project_folders(tmp_path):
    from d365tool import projects

    opened = []
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    listed = tmp_path / "Contoso"
    listed.mkdir()
    projects.Registry().add(listed)
    other = tmp_path / "other"
    other.mkdir()
    api = Api(ask_save_path=lambda n: None, jobs_dir=jobs, open_folder=opened.append)
    assert api.reveal(str(listed)) is True
    assert api.reveal(str(jobs)) is True
    assert api.reveal(str(other)) is False
    assert api.reveal(str(listed / ".." / "other")) is False
    assert api.reveal(str(tmp_path / "missing")) is False
    assert opened == [listed.resolve(), jobs.resolve()]


def test_reveal_files_and_folders_inside_jobs_or_a_project(tmp_path):
    from d365tool import projects

    opened = []
    jobs = tmp_path / "jobs"
    (jobs / "Contoso" / "output" / "Changes").mkdir(parents=True)
    review = jobs / "Contoso" / "output" / "Changes" / "load - review (dry run).xlsx"
    review.write_bytes(b"x")
    listed = tmp_path / "Fabrikam"
    (listed / "out").mkdir(parents=True)
    (listed / "out" / "a.csv").write_text("a\n1\n")
    projects.Registry().add(listed)
    outside = tmp_path / "secret.csv"
    outside.write_text("x")
    logs = tmp_path / "logs"
    (logs / "load" / "7" / "files").mkdir(parents=True)
    preview = logs / "load" / "7" / "files" / "out.csv"
    preview.write_text("a\n")
    api = Api(ask_save_path=lambda n: None, jobs_dir=jobs, logs_dir=logs, open_folder=opened.append)
    assert api.reveal(str(preview)) is True
    opened.clear()
    assert api.reveal(str(review)) is True
    assert api.reveal(str(jobs / "Contoso" / "output")) is True
    assert api.reveal(str(listed / "out" / "a.csv")) is True
    assert api.reveal(str(outside)) is False
    assert api.reveal(str(jobs / ".." / "secret.csv")) is False
    assert api.reveal(str(jobs / "Contoso" / "nope.csv")) is False
    assert opened == [
        review.resolve(),
        (jobs / "Contoso" / "output").resolve(),
        (listed / "out" / "a.csv").resolve(),
    ]
