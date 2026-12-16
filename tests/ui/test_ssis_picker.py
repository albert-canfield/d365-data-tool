"""Import SSIS panel: search (fuzzy, confined, capped), extra folders, uploads (folder,
zip, ispac), preview, import with control flows, CSRF, and the desktop file pickers."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TOKEN

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "importers"))

from ssis_fixtures import build_package  # noqa: E402

from d365tool.desktop import app as desktop_app  # noqa: E402
from d365tool.desktop.bridge import Api  # noqa: E402
from d365tool.ui import ssisimport  # noqa: E402

H = {"X-CSRF-Token": TOKEN}


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


def put(base: Path, rel: str, text: str = "") -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text or build_package(), encoding="utf-8")
    return p


@pytest.fixture
def project(jobs_dir):
    put(jobs_dir, "legacy/Contoso.slnx", "<Solution />")
    put(jobs_dir, "legacy/Prices/Prices.dtproj", "<Project />")
    put(jobs_dir, "legacy/Prices/Load Prices.dtsx")
    put(jobs_dir, "legacy/Prices/notes.txt", "not ssis")
    put(jobs_dir, "legacy/bin/Old.dtsx")
    put(jobs_dir, ".hidden/Secret.dtsx")
    return jobs_dir


def found(client, q="", **kw):
    r = client.get("/jobs/ssis/search", params={"q": q, **kw})
    assert r.status_code == 200
    return r.json()


def test_search_lists_solutions_first_and_folders(client, project):
    data = found(client)
    refs = [r["ref"] for r in data["results"]]
    assert refs[0] == "jobs:legacy/Contoso.slnx"
    assert refs.index("jobs:legacy/Prices/Prices.dtproj") < refs.index(
        "jobs:legacy/Prices/Load Prices.dtsx"
    )
    assert "jobs:legacy/Prices" in refs  # a folder holding a project
    assert not any("bin" in r or "hidden" in r or r.endswith(".txt") for r in refs)
    first = data["results"][0]
    assert first["icon"] == "layers" and first["folder"] == "legacy" and first["modified"]


def test_search_is_fuzzy(client, project):
    assert [r["name"] for r in found(client, "ldprc")["results"]][0] == "Load Prices.dtsx"
    assert [r["name"] for r in found(client, "prices dtproj")["results"]] == ["Prices.dtproj"]
    assert found(client, "zzzq")["results"] == []


def test_search_is_confined_and_capped(client, project, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    put(outside, "Escape.dtsx")
    (project / "link-dir").symlink_to(outside, target_is_directory=True)
    (project / "legacy" / "Linked.dtsx").symlink_to(outside / "Escape.dtsx")
    names = [r["name"] for r in found(client, "", refresh="1")["results"]]
    assert "Escape.dtsx" not in names and "Linked.dtsx" not in names
    for ref in ("jobs:../outside/Escape.dtsx", "jobs:legacy/Linked.dtsx", "jobs:/etc/passwd"):
        r = client.post("/jobs/ssis/preview", data={"ref": ref}, headers=H)
        assert "must stay inside" in r.text, (ref, r.text)
    r = client.post("/jobs/ssis/preview", data={"ref": "rdeadbeef:x.dtsx"}, headers=H)
    assert "not one of the folders searched" in r.text
    r = client.post("/jobs/ssis/preview", data={"ref": "jobs:legacy/Prices/notes.txt"}, headers=H)
    assert "expected a" in r.text
    monkeypatch.setattr(ssisimport, "MAX_INDEX", 2)
    data = found(client, "", refresh="1")
    assert data["truncated"] and len(data["results"]) <= 2


def test_extra_folders(client, project, tmp_path):
    docs = tmp_path / "docs"
    put(docs, "Archive/Contoso Archive.dtproj", "<Project />")
    r = client.post("/jobs/ssis/roots", data={"path": str(docs)}, headers=H)
    assert r.status_code == 200 and str(docs) in r.text
    hits = found(client, "archive", refresh="1")["results"]
    hit = next(h for h in hits if h["name"] == "Contoso Archive.dtproj")
    assert hit["ref"].startswith("r")
    assert hit["folder"].endswith("docs/Archive")
    for bad, msg in (("relative/x", "full path"), ("/", "whole drive"), ("", "type a folder")):
        r = client.post("/jobs/ssis/roots", data={"path": bad}, headers=H)
        assert msg in r.text
    rid = hit["ref"].split(":")[0]
    client.post("/jobs/ssis/roots", data={"remove": rid}, headers=H)
    assert not found(client, "archive", refresh="1")["results"]


def test_page_renders_picker_with_suggestions(client, project):
    t = client.get("/jobs?import=ssis").text
    assert 'id="import-ssis" open' in t and 'role="combobox"' in t
    assert 'data-ref="jobs:legacy/Contoso.slnx"' in t
    assert "webkitdirectory" in t and "/static/ssis-picker.js" in t and "Folders searched: 1" in t


def test_preview_and_import_with_recent_first(client, jobs_dir):
    put(jobs_dir, "legacy/Mini.dtsx")
    put(jobs_dir, "legacy/Other.dtsx")
    r = client.post("/jobs/ssis/preview", data={"ref": "jobs:legacy/Mini.dtsx"}, headers=H)
    assert r.status_code == 200, r.text
    assert "ssis-preview" in r.text and "Mini" in r.text
    assert '<span class="v">1</span><span class="k">package</span>' in r.text
    assert 'name="ref" value="jobs:legacy/Mini.dtsx"' in r.text and "imported/mini/" in r.text
    r = client.post("/jobs/import-ssis", data={"ref": "jobs:legacy/Mini.dtsx"}, headers=H)
    assert "Imported <strong>Mini</strong> into <code>imported/mini</code>: 3 jobs" in r.text
    assert "/jobs/edit?job=imported/mini/load-prices.yaml" in r.text
    flows = list((jobs_dir / "imported" / "mini").rglob("*.yaml"))
    if any("flow:" in p.read_text() for p in flows):
        assert "/flows/edit?flow=imported/mini/" in r.text and "Control flows" in r.text
    data = found(client)
    assert data["results"][0]["ref"] == "jobs:legacy/Mini.dtsx" and data["results"][0]["recent"]


def test_upload_a_folder_keeps_its_structure(client, jobs_dir):
    files = [
        ("files", ("Mini.dtsx", build_package().encode(), "application/xml")),
        ("files", ("._Mini.dtsx", b"junk", "application/octet-stream")),
    ]
    data = {"paths": ["Contoso/Packages/Mini.dtsx", "Contoso/Packages/._Mini.dtsx"]}
    r = client.post("/jobs/ssis/upload", files=files, data=data, headers=H)
    assert r.status_code == 200 and "ssis-preview" in r.text, r.text
    staged = jobs_dir / ".ssis-uploads" / "Contoso" / "Packages" / "Mini.dtsx"
    assert staged.exists() and not staged.with_name("._Mini.dtsx").exists()
    assert 'value="jobs:.ssis-uploads/Contoso"' in r.text


def test_upload_rejects_other_files_and_unsafe_paths(client, jobs_dir, tmp_path):
    r = client.post(
        "/jobs/ssis/upload",
        files=[("files", ("run.exe", b"MZ", "application/octet-stream"))],
        headers=H,
    )
    assert "not an SSIS project file" in r.text
    r = client.post(
        "/jobs/ssis/upload",
        files=[("files", ("x.dtsx", b"<x/>", "application/xml"))],
        data={"paths": ["../../escape.dtsx"]},
        headers=H,
    )
    assert "unsafe path" in r.text and not (tmp_path / "escape.dtsx").exists()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.dtsx", "x")
    r = client.post(
        "/jobs/ssis/upload", files=[("files", ("evil.zip", buf.getvalue(), "application/zip"))],
        headers=H,
    )  # fmt: skip
    assert "unsafe path" in r.text


def test_upload_zip_and_ispac(client, jobs_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Contoso/Mini.dtsx", build_package())
        zf.writestr("__MACOSX/Contoso/._Mini.dtsx", "junk")
    r = client.post(
        "/jobs/ssis/upload", files=[("files", ("Contoso.zip", buf.getvalue(), "application/zip"))],
        headers=H,
    )  # fmt: skip
    assert "ssis-preview" in r.text, r.text
    assert not (jobs_dir / ".ssis-uploads" / "Contoso" / "__MACOSX").exists()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Load%20Prices.dtsx", build_package())
        zf.writestr("@Project.manifest", "<x/>")
    put(jobs_dir, "deploy/Prices.ispac", "")
    (jobs_dir / "deploy" / "Prices.ispac").write_bytes(buf.getvalue())
    assert found(client, "prices")["results"][0]["kind"] == "ispac"
    r = client.post("/jobs/ssis/preview", data={"ref": "jobs:deploy/Prices.ispac"}, headers=H)
    assert "ssis-preview" in r.text, r.text
    assert (jobs_dir / ".ssis-uploads" / "Prices" / "Load Prices.dtsx").exists()


def test_csrf_is_required(client, project):
    for url, data in (
        ("/jobs/ssis/preview", {"ref": "jobs:legacy/Contoso.slnx"}),
        ("/jobs/ssis/upload", {}),
        ("/jobs/ssis/roots", {"path": "/tmp"}),
        ("/jobs/import-ssis", {"ref": "jobs:legacy/Contoso.slnx"}),
    ):
        assert client.post(url, data=data).status_code == 403, url
    ok = client.post("/jobs/ssis/preview", data={"ref": "jobs:x.dtsx", "csrf": TOKEN})
    assert ok.status_code == 200


def test_bridge_pickers_stage_into_the_jobs_folder(tmp_path):
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    src = tmp_path / "Projects" / "Contoso"
    put(src, "Contoso.dtproj", "<Project />")
    put(src, "Mini.dtsx")
    put(src, "bin/Debug/Old.dtsx")
    put(src, "readme.md", "x")
    asked = []

    def ask(kind, filters):
        asked.append((kind, filters))
        return str(src) if kind == "folder" else str(src / "Contoso.dtproj")

    api = Api(ask_save_path=lambda n: None, ask_open_path=ask, jobs_dir=jobs)
    assert api.stage_ssis(str(src / "Mini.dtsx")) == {"error": "Pick the file again with Browse."}
    path = api.pick_file(["*.dtproj", "*.dtsx", "../bad", "*;rm"])
    assert path == str((src / "Contoso.dtproj").resolve())
    assert asked[0] == ("file", ["*.dtproj", "*.dtsx"])
    staged = api.stage_ssis(path)
    assert staged == {"ref": "jobs:.ssis-uploads/Contoso/Contoso.dtproj", "name": "Contoso.dtproj"}
    copy = jobs / ".ssis-uploads" / "Contoso"
    assert (copy / "Mini.dtsx").exists() and not (copy / "readme.md").exists()
    assert not (copy / "bin").exists()
    folder = api.pick_folder()
    # the same files again: the earlier copy is reused
    assert api.stage_ssis(folder)["ref"] == "jobs:.ssis-uploads/Contoso"
    put(src, "Extra.dtsx")
    assert api.stage_ssis(api.pick_folder())["ref"] == "jobs:.ssis-uploads/Contoso-2"
    assert Api(ask_save_path=lambda n: None).pick_file() is None


def test_desktop_open_dialog_uses_webview():
    calls = []
    fake_webview = SimpleNamespace(FileDialog=SimpleNamespace(OPEN=10, FOLDER=20))

    class Window:
        def create_file_dialog(self, kind, **kw):
            calls.append((kind, kw))
            return ("/x/Contoso.dtproj",) if kind == 10 else "/x"

    w = Window()
    assert desktop_app._open_dialog(w, fake_webview, "file", ["*.dtproj"]) == "/x/Contoso.dtproj"
    assert calls[0] == (
        10,
        {"allow_multiple": False, "file_types": ("SSIS files (*.dtproj)", "All files (*.*)")},
    )
    assert desktop_app._open_dialog(w, fake_webview, "folder", []) == "/x"


def zip_bytes(members: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            zf.writestr(info, data)
    return buf.getvalue()


def upload_zip(client, name: str, data: bytes):
    return client.post(
        "/jobs/ssis/upload", files=[("files", (name, data, "application/zip"))], headers=H
    )


def staged_files(jobs_dir: Path, name: str) -> list[str]:
    root = jobs_dir / ".ssis-uploads" / name
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_mac_zip_imports_without_junk(client, jobs_dir):
    pkg = build_package()
    data = zip_bytes(
        {
            "Price Increase/Mini.dtsx": pkg,
            "Price Increase/._Mini.dtsx": b"\x00\x05\x16\x07",
            "Price Increase/.DS_Store": b"junk",
            "__MACOSX/Price Increase/._Mini.dtsx": b"junk",
        }
    )
    r = upload_zip(client, "Price Increase.zip", data)
    assert "ssis-preview" in r.text, r.text
    assert staged_files(jobs_dir, "Price-Increase") == [
        ".upload.sha256",
        "Price Increase/Mini.dtsx",
    ]
    ref = "jobs:.ssis-uploads/Price-Increase"
    r = client.post("/jobs/import-ssis", data={"ref": ref}, headers=H)
    assert "Imported" in r.text and "3 jobs" in r.text, r.text


def test_windows_zip_imports_without_junk(client, jobs_dir):
    data = zip_bytes(
        {
            "Price Increase\\Packages\\Mini.dtsx": build_package(),
            "Price Increase\\Thumbs.db": b"junk",
            "Price Increase\\desktop.ini": b"junk",
        }
    )
    r = upload_zip(client, "PriceIncrease.zip", data)
    assert "ssis-preview" in r.text, r.text
    assert staged_files(jobs_dir, "PriceIncrease") == [
        ".upload.sha256",
        "Price Increase/Packages/Mini.dtsx",
    ]


@pytest.mark.parametrize(
    "name", ["../evil.dtsx", "/abs/evil.dtsx", "C:\\evil.dtsx", "a\\..\\..\\e.dtsx"]
)
def test_unsafe_archive_and_upload_names(client, jobs_dir, tmp_path, name):
    r = upload_zip(client, "evil.zip", zip_bytes({name: "x"}))
    assert "unsafe path" in r.text
    r = client.post(
        "/jobs/ssis/upload",
        files=[("files", ("evil.dtsx", b"<x/>", "application/xml"))],
        data={"paths": [name]},
        headers=H,
    )
    assert "unsafe path" in r.text
    assert not (tmp_path / "evil.dtsx").exists() and not (jobs_dir.parent / "evil.dtsx").exists()
    assert not (jobs_dir / ".ssis-uploads").exists() or not any(
        (jobs_dir / ".ssis-uploads").iterdir()
    )


def test_same_upload_is_reused_and_bad_ones_dropped(client, jobs_dir):
    data = zip_bytes({"Contoso/Mini.dtsx": build_package()})
    upload_zip(client, "Contoso.zip", data)
    upload_zip(client, "Contoso.zip", data)
    assert [p.name for p in (jobs_dir / ".ssis-uploads").iterdir()] == ["Contoso"]
    upload_zip(client, "Contoso.zip", zip_bytes({"Contoso/Mini.dtsx": build_package() + " "}))
    assert sorted(p.name for p in (jobs_dir / ".ssis-uploads").iterdir()) == [
        "Contoso",
        "Contoso-2",
    ]
    r = upload_zip(client, "Broken.zip", zip_bytes({"Broken/Bad.dtsx": "<not xml"}))
    assert "msg err" in r.text
    assert not (jobs_dir / ".ssis-uploads" / "Broken").exists()


def test_failed_import_drops_its_upload(client, jobs_dir, monkeypatch):
    from d365tool.importers import ssis as importer

    upload_zip(client, "Contoso.zip", zip_bytes({"Contoso/Mini.dtsx": build_package()}))

    def boom(src, out, *args, **kw):
        raise importer.SsisParseError("cannot convert")

    monkeypatch.setattr(importer, "import_ssis", boom)
    r = client.post("/jobs/import-ssis", data={"ref": "jobs:.ssis-uploads/Contoso"}, headers=H)
    assert "cannot convert" in r.text
    assert not (jobs_dir / ".ssis-uploads" / "Contoso").exists()


def test_successful_import_keeps_upload_as_source_and_cleanup(client, jobs_dir):
    upload_zip(client, "Contoso.zip", zip_bytes({"Contoso/Mini.dtsx": build_package()}))
    upload_zip(client, "Other.zip", zip_bytes({"Other/Mini.dtsx": build_package()}))
    r = client.post("/jobs/import-ssis", data={"ref": "jobs:.ssis-uploads/Contoso"}, headers=H)
    assert "Imported" in r.text
    assert (jobs_dir / ".ssis-uploads" / "Contoso" / ".imported.json").exists()
    assert found(client)["results"][0]["ref"] == "jobs:.ssis-uploads/Contoso"
    t = client.get("/jobs/ssis/uploads").text
    assert "<code>imported/contoso</code>" in t and "not imported" in t
    assert "Remove 2 upload folders" in t and 'name="name" value="Other"' in t
    assert client.post("/jobs/ssis/uploads/clean", data={"name": ["Other"]}).status_code == 403
    r = client.post("/jobs/ssis/uploads/clean", data={"name": ["Other", "../x"]}, headers=H)
    assert "Removed 1 upload folder" in r.text
    assert [p.name for p in (jobs_dir / ".ssis-uploads").iterdir()] == ["Contoso"]
    assert (jobs_dir / "imported" / "contoso").is_dir()
