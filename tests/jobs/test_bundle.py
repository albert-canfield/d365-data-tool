from __future__ import annotations

import io
import json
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
    with pytest.raises(BundleError, match="only YAML"):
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
