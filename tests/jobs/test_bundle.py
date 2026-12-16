from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile

import pytest

from d365tool.jobs.bundle import (
    MANIFEST,
    BundleError,
    bundle_name,
    export_bundle,
    import_bundle,
    read_manifest,
    secret_keys,
)
from d365tool.jobs.history import FileHistory

JOB = "# people\njob: contoso-people\nsources: {}\n"
FLOW = "flow: contoso-nightly\ntasks: []\n"
ENV = "profile: dev\nparams:\n  notify: ops@contoso.example\n"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    files = {
        "people.yaml": JOB,
        "flows/nightly.flow.yaml": FLOW,
        "environments/dev.yaml": ENV,
        "scripts/tidy.py": "def process(row, ctx):\n    return row\n",
        "data/people.csv": "a\n1\n",
        ".drafts/x.yaml": "job: draft\n",
        "logs/run.yaml": "x: 1\n",
        "people.yaml.bak": "old\n",
        "connections.yaml": "connections: {}\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return root


def test_export_takes_jobs_flows_environments_and_scripts(project):
    res = export_bundle(project, "1.2.0", name="contoso-jobs")
    m = res.manifest
    assert m["version"] == "1.2.0" and m["name"] == "contoso-jobs" and m["format"] == 1
    paths = {f["path"]: f["kind"] for f in m["files"]}
    assert paths == {
        "environments/dev.yaml": "environment",
        "flows/nightly.flow.yaml": "flow",
        "people.yaml": "job",
        "scripts/tidy.py": "script",
    }
    zf = zipfile.ZipFile(io.BytesIO(res.data))
    assert json.loads(zf.read(MANIFEST))["files"] == m["files"]
    assert zf.read("files/people.yaml").decode() == JOB
    assert bundle_name(m) == "contoso-jobs-1.2.0.zip"
    with pytest.raises(BundleError, match="MAJOR.MINOR.PATCH"):
        export_bundle(project, "1.2")


def test_literal_secrets_are_left_out(project):
    (project / "api.yaml").write_text(
        "job: api\nsources:\n  web:\n    type: http\n    password: hunter2\n", encoding="utf-8"
    )
    (project / "ok.yaml").write_text(
        "job: ok\nsecret_ref: keychain:d365tool/x\ntoken: ${TOKEN}\nclient_secret: 'env:CS'\n",
        encoding="utf-8",
    )
    res = export_bundle(project, "1.0.0")
    paths = {f["path"] for f in res.manifest["files"]}
    assert "api.yaml" not in paths and "ok.yaml" in paths
    assert any("api.yaml" in s and "password" in s for s in res.skipped)
    assert secret_keys("api_key: abc\nuse_token: true\nkey_name: x\n") == ["api_key"]


def test_import_round_trip_records_versions(project, tmp_path):
    data = export_bundle(project, "1.0.0").data
    target = tmp_path / "other"
    target.mkdir()
    (target / "people.yaml").write_text("job: contoso-people\ndescription: local\n", "utf-8")
    preview = import_bundle(data, target, dry_run=True)
    assert preview.replaced == ["people.yaml"] and len(preview.created) == 3
    assert (target / "people.yaml").read_text().endswith("local\n")
    res = import_bundle(data, target)
    assert (target / "people.yaml").read_text() == JOB
    assert (target / "scripts" / "tidy.py").is_file()
    vs = FileHistory(target / "people.yaml").versions()
    assert [v.source for v in vs] == ["original", "bundle"] and "1.0.0" in (vs[-1].note or "")
    again = import_bundle(data, target)
    assert len(again.unchanged) == 4 and not again.created and not again.replaced
    assert res.manifest["version"] == "1.0.0"


def _zip(manifest, files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(MANIFEST, json.dumps(manifest))
        for name, body in files.items():
            zf.writestr(name, body)
    return buf.getvalue()


def test_import_refuses_tampered_and_unsafe_bundles(tmp_path):
    import hashlib

    body = b"job: x\n"
    h = hashlib.sha256(body).hexdigest()

    def manifest(path, sha=h):
        return {"format": 1, "version": "1.0.0", "files": [{"path": path, "sha256": sha}]}

    with pytest.raises(BundleError, match="hash"):
        read_manifest(_zip(manifest("a.yaml", "0" * 64), {"files/a.yaml": body}))
    for bad in ("../evil.yaml", "/abs.yaml", "C:/x.yaml", ".git/config.yaml", "a\\b.yaml"):
        with pytest.raises(BundleError, match="unsafe"):
            read_manifest(_zip(manifest(bad), {f"files/{bad}": body}))
    with pytest.raises(BundleError, match="never imported"):
        read_manifest(_zip(manifest("profiles.yaml"), {"files/profiles.yaml": body}))
    with pytest.raises(BundleError, match=r"excluded type \(\.sh\)"):
        read_manifest(_zip(manifest("run.sh"), {"files/run.sh": body}))
    with pytest.raises(BundleError, match="not in the zip"):
        read_manifest(_zip(manifest("a.yaml"), {}))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("files/a.yaml", body)
    with pytest.raises(BundleError, match="no d365-bundle.json"):
        read_manifest(buf.getvalue())
    with pytest.raises(BundleError, match="Not a bundle"):
        read_manifest(b"not a zip")
    secret = b"job: x\npassword: hunter2\n"
    sh = hashlib.sha256(secret).hexdigest()
    with pytest.raises(BundleError, match="literal secret"):
        read_manifest(_zip(manifest("a.yaml", sh), {"files/a.yaml": secret}))


def _write(root, rel, body):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, bytes):
        p.write_bytes(body)
    else:
        p.write_text(body, encoding="utf-8")
    return p


def test_data_files_and_docs_go_in_with_their_role_and_hash(project):
    _write(project, "README.md", "# Contoso loads\n")
    _write(project, "prices.csv", "sku,price\nA1,9.99\n")
    _write(project, "input/rates.xlsx", b"PK\x03\x04binary\xff\x00")
    _write(project, "logs/2024/out.csv", "x\n")
    _write(project, ".hidden.csv", "x\n")
    res = export_bundle(project, "1.0.0", data=["*.csv", "README.md", "**/*.xlsx"])
    roles = {f["path"]: f["role"] for f in res.manifest["files"]}
    assert roles == {
        "environments/dev.yaml": "env",
        "flows/nightly.flow.yaml": "flow",
        "people.yaml": "job",
        "scripts/tidy.py": "script",
        "prices.csv": "data",
        "README.md": "doc",
        "input/rates.xlsx": "data",
    }
    zf = zipfile.ZipFile(io.BytesIO(res.data))
    for f in res.manifest["files"]:
        assert hashlib.sha256(zf.read(f"files/{f['path']}")).hexdigest() == f["sha256"]
    assert zf.read("files/input/rates.xlsx") == b"PK\x03\x04binary\xff\x00"
    # `*.csv` matches the hidden file at the top; it is left out with the reason.
    assert any(s.startswith(".hidden.csv: a hidden file") for s in res.skipped)
    deep = export_bundle(project, "1.0.0", data=["**/*.csv"])
    assert "data/people.csv" in {f["path"] for f in deep.manifest["files"]}
    assert any("logs/" in s and "never bundled" in s for s in deep.skipped)
    none = export_bundle(project, "1.0.0", data=["*.parquet"])
    assert none.skipped == ["*.parquet: matched no files"]


def test_file_takes_any_type_and_says_why_it_refuses(project):
    _write(project, "README.md", "# Contoso loads\n")
    _write(project, "prices.csv", "sku,price\n")
    res = export_bundle(project, "1.0.0", only=["README.md", "prices.csv", "people.yaml"])
    assert {f["path"] for f in res.manifest["files"]} == {"README.md", "prices.csv", "people.yaml"}
    _write(project, "big.csv", "x" * 2048)
    _write(project, "cache.sqlite", b"SQLite")
    _write(project, "keys.json", '{"client_secret": "abc123",\n "token": null}\n')
    _write(project, "id.txt", "-----BEGIN RSA PRIVATE KEY-----\nMII\n")
    cases = {
        "../outside.csv": "outside the jobs folder",
        "nope.csv": "no such file in the jobs folder",
        "cache.sqlite": r"excluded type \(\.sqlite\)",
        "big.csv": r"larger than the 1\.0 KB size limit \(2\.0 KB\)",
        "keys.json": r"holds a literal secret \(client_secret\)",
        "id.txt": "secret-like content",
        ".drafts/x.yaml": r"in a hidden folder \(\.drafts/\)",
        "logs/run.yaml": "in logs/",
        "connections.yaml": "a settings or credentials file",
        "data": "a folder, not a file",
    }
    for rel, why in cases.items():
        with pytest.raises(BundleError, match=rf"Can't bundle {re.escape(rel)}: {why}"):
            export_bundle(project, "1.0.0", only=[rel], max_file_bytes=1024)
    # A path named with --data is refused the same way; a pattern skips with a note.
    with pytest.raises(BundleError, match="big.csv: larger than"):
        export_bundle(project, "1.0.0", data=["big.csv"], max_file_bytes=1024)
    res = export_bundle(project, "1.0.0", data=["*.csv", "*.json"], max_file_bytes=1024)
    assert any(s.startswith("big.csv: larger than") for s in res.skipped)
    assert any(s.startswith("keys.json: holds a literal secret") for s in res.skipped)
    with pytest.raises(BundleError, match="outside the jobs folder"):
        export_bundle(project, "1.0.0", data=["../*.csv"])


def test_data_files_listed_for_the_export_dialog(project):
    from d365tool.jobs.bundle import data_files

    _write(project, "README.md", "# Contoso\n")
    _write(project, "big.parquet", b"x" * 2048)
    _write(project, "logs/out.csv", "x\n")
    files = {f.path: f for f in data_files(project, max_file_bytes=1024)}
    assert set(files) == {"README.md", "big.parquet", "data/people.csv"}
    assert files["README.md"].role == "doc" and files["data/people.csv"].role == "data"
    assert files["big.parquet"].refused.startswith("larger than")
    assert files["data/people.csv"].size_label == "4 bytes"


def test_import_restores_data_files_and_keeps_ones_that_differ(project, tmp_path):
    _write(project, "prices.csv", "sku,price\nA1,9.99\n")
    _write(project, "README.md", "# Contoso\n")
    _write(project, "input/rates.xlsx", b"PK\x03\x04\xff")
    data = export_bundle(project, "1.0.0", data=["*.csv", "*.md", "input/*.xlsx"]).data
    target = tmp_path / "dest"
    _write(target, "prices.csv", "sku,price\nA1,1.00\n")
    _write(target, "README.md", "# Contoso\n")
    _write(target, "people.yaml", "job: contoso-people\ndescription: local\n")
    pre = import_bundle(data, target, dry_run=True)
    assert pre.data_created == ["input/rates.xlsx"] and pre.data_kept == ["prices.csv"]
    assert pre.data_unchanged == ["README.md"] and pre.replaced == ["people.yaml"]
    assert "prices.csv" not in pre.created + pre.replaced
    assert not (target / "input").exists()
    res = import_bundle(data, target)
    assert (target / "input/rates.xlsx").read_bytes() == b"PK\x03\x04\xff"
    assert (target / "prices.csv").read_text(encoding="utf-8").endswith("1.00\n")
    assert res.data_kept == ["prices.csv"]
    sources = [v.source for v in FileHistory(target / "people.yaml").versions()]
    assert sources == ["original", "bundle"]
    over = import_bundle(data, target, overwrite_data=True)
    assert over.data_replaced == ["prices.csv"]
    assert (target / "prices.csv").read_text(encoding="utf-8").endswith("9.99\n")
    assert not FileHistory(target / "prices.csv").versions()


def test_import_refuses_unsafe_data_files(tmp_path):
    def one(path, body):
        sha = hashlib.sha256(body).hexdigest()
        m = {"format": 1, "version": "1.0.0", "files": [{"path": path, "sha256": sha}]}
        return _zip(m, {f"files/{path}": body})

    assert read_manifest(one("in/prices.csv", b"a,b\n"))[1] == {"in/prices.csv": b"a,b\n"}
    with pytest.raises(BundleError, match=r"excluded type \(\.exe\)"):
        read_manifest(one("tool.exe", b"MZ"))
    with pytest.raises(BundleError, match="in logs/"):
        read_manifest(one("logs/out.csv", b"x"))
    with pytest.raises(BundleError, match="private key"):
        read_manifest(one("id.txt", b"-----BEGIN PRIVATE KEY-----\n"))
    with pytest.raises(BundleError, match="literal secret"):
        read_manifest(one("app.json", b'{"api_key": "abc"}'))
    target = tmp_path / "t"
    _write(target, "in", "a file where a folder goes\n")
    with pytest.raises(BundleError, match="in is a file"):
        import_bundle(one("in/prices.csv", b"a,b\n"), target)
