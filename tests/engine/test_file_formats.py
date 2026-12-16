"""Format numbers on the small JSON files: newer files are read but never rewritten."""

from __future__ import annotations

import json

import pytest

from d365tool import projects
from d365tool.jobs import history
from d365tool.jobs.history import FileHistory
from d365tool.jobs.io import write_text_atomic
from d365tool.store import FileTooNew, NewerDataError, formats
from d365tool.ui import shell


def test_format_helpers(tmp_path):
    p = tmp_path / "x.json"
    assert formats.file_format(p) is None and not formats.is_newer(p, 1)
    p.write_text('{"a": 1}', encoding="utf-8")
    assert formats.file_format(p) == 1
    p.write_text('{"format": 3}', encoding="utf-8")
    assert formats.is_newer(p, 2)
    with pytest.raises(FileTooNew) as ei:
        formats.require_writable(p, 2, "thing")
    assert isinstance(ei.value, NewerDataError) and "v3" in str(ei.value)
    assert formats.stamp({"format": 9, "b": 2}, 1) == {"format": 1, "b": 2}
    assert formats.format_of({"format": True}) == 1


def test_project_list_gets_a_format_and_a_newer_one_is_not_rewritten(tmp_path):
    reg = projects.Registry(tmp_path / "projects.json")
    folder = tmp_path / "p1"
    folder.mkdir()
    reg.add(folder, "One")
    data = json.loads(reg.path.read_text(encoding="utf-8"))
    assert data["format"] == projects.REGISTRY_FORMAT and len(data["projects"]) == 1
    data["format"] = projects.REGISTRY_FORMAT + 1
    data["shared_with"] = ["kept"]
    reg.path.write_text(json.dumps(data), encoding="utf-8")
    before = reg.path.read_text(encoding="utf-8")
    assert [e.name for e in reg.list()] == ["One"]  # still readable
    other = tmp_path / "p2"
    other.mkdir()
    with pytest.raises(FileTooNew):
        reg.add(other, "Two")
    assert reg.path.read_text(encoding="utf-8") == before


def test_ui_state_from_a_newer_version_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path))
    shell.remember_env("dev")
    data = json.loads((tmp_path / shell.UI_STATE_FILE).read_text(encoding="utf-8"))
    assert data["format"] == shell.UI_STATE_FORMAT and data["last_environment"] == "dev"
    path = tmp_path / shell.UI_STATE_FILE
    path.write_text(json.dumps({"format": 99, "last_environment": "dev"}), encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    shell.remember_env("uat")  # a convenience: silently not saved
    with pytest.raises(FileTooNew):
        shell.set_env_type("dev", "Production")
    assert path.read_text(encoding="utf-8") == before


def test_newer_history_index_never_breaks_a_save(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    job = tmp_path / "jobs" / "people.yaml"
    job.parent.mkdir()
    job.write_text("job: a\n", encoding="utf-8")
    write_text_atomic(job, "job: b\n")
    fh = FileHistory(job)
    raw = json.loads(fh.index_path.read_text(encoding="utf-8"))
    assert raw["format"] == history.INDEX_FORMAT
    raw["format"] = history.INDEX_FORMAT + 1
    fh.index_path.write_text(json.dumps(raw), encoding="utf-8")
    before = fh.index_path.read_text(encoding="utf-8")
    write_text_atomic(job, "job: c\n")  # saved; the history is left as it is
    assert job.read_text(encoding="utf-8") == "job: c\n"
    assert fh.index_path.read_text(encoding="utf-8") == before
    assert len(fh.versions()) == 2
    with pytest.raises(FileTooNew):
        fh.tag("latest", "release")
