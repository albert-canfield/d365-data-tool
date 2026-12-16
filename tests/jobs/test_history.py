from __future__ import annotations

import gzip
import json

import pytest

from d365tool.jobs import history
from d365tool.jobs.history import FileHistory, HistoryError
from d365tool.jobs.io import JobDocument, write_text_atomic

V1 = "# people\njob: contoso-people\nsources: {}\n"
V2 = "# people\njob: contoso-people\ndescription: two\nsources: {}\n"
V3 = "# people\njob: contoso-people\ndescription: three\nsources: {}\n"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("D365TOOL_HISTORY_KEEP", raising=False)
    monkeypatch.delenv("D365TOOL_HISTORY", raising=False)


@pytest.fixture
def job(tmp_path):
    p = tmp_path / "jobs" / "people.yaml"
    p.parent.mkdir()
    p.write_text(V1, encoding="utf-8", newline="\n")
    return p


def test_a_save_keeps_the_replaced_and_the_new_content(job):
    with history.source("designer"):
        write_text_atomic(job, V2)
    fh = FileHistory(job)
    vs = fh.versions()
    assert [(v.id, v.source) for v in vs] == [(1, "original"), (2, "designer")]
    assert fh.text(vs[0]) == V1 and fh.text(vs[1]) == V2
    assert vs[1].hash == fh.current_hash() and vs[0].size == len(V1)
    assert (job.parent / ".d365-history" / "people.yaml.json").is_file()
    blobs = list((job.parent / ".d365-history" / "blobs").glob("*.gz"))
    assert len(blobs) == 2 and gzip.decompress(blobs[0].read_bytes()).decode() in (V1, V2)


def test_creating_a_file_or_saving_the_same_text_adds_nothing(tmp_path):
    p = tmp_path / "new.yaml"
    write_text_atomic(p, V1)
    assert not (tmp_path / ".d365-history").exists()
    write_text_atomic(p, V1)
    assert FileHistory(p).versions() == []


def test_external_edits_are_kept_at_the_next_save(job):
    write_text_atomic(job, V2)
    job.write_text(V3, encoding="utf-8")  # another program
    with history.source("code"):
        write_text_atomic(job, V1)
    vs = FileHistory(job).versions()
    assert [v.source for v in vs] == ["original", "save", "external", "code"]
    assert FileHistory(job).text(vs[2]) == V3


def test_job_document_saves_are_recorded_and_drafts_are_not(tmp_path, job):
    doc = JobDocument.open(job)
    doc.doc["description"] = "via ruamel"
    with history.source("mapping", "columns"):
        doc.save()
    v = FileHistory(job).versions()[-1]
    assert v.source == "mapping" and v.note == "columns" and v.source_label == "Mapping editor"
    draft = tmp_path / "jobs" / ".drafts" / "x.yaml"
    write_text_atomic(draft, V1)
    write_text_atomic(draft, V2)
    assert not (draft.parent / ".d365-history").exists()
    assert not history.tracked(tmp_path / "data.csv")


def test_lookup_by_number_tag_hash_and_previous(job):
    for t in (V2, V3):
        write_text_atomic(job, t)
    fh = FileHistory(job)
    assert fh.get("v2").id == 2 and fh.get(3).id == 3 and fh.get("latest").id == 3
    assert fh.previous().id == 2
    fh.tag("v2", "release-1", "signed off")
    assert fh.get("RELEASE-1").id == 2 and fh.get("release-1").note == "signed off"
    assert fh.get(fh.get(1).hash[:8]).id == 1
    with pytest.raises(HistoryError, match="no version"):
        fh.get("v99")
    with pytest.raises(HistoryError, match="already has the tag"):
        fh.tag("v3", "release-1")
    with pytest.raises(HistoryError, match="version number"):
        fh.tag("v3", "v4")
    assert fh.tag("v2", "").tag is None


def test_pruning_keeps_tags_and_the_newest(job, monkeypatch):
    monkeypatch.setenv("D365TOOL_HISTORY_KEEP", "3")
    fh = FileHistory(job)
    write_text_atomic(job, V2)
    fh.tag("v1", "first")
    for i in range(6):
        write_text_atomic(job, V1 + f"# {i}\n")
    vs = fh.versions()
    assert vs[0].tag == "first" and len([v for v in vs if not v.tag]) == 3
    assert vs[-1].hash == fh.current_hash()
    used = {v.hash for v in vs}
    blobs = {p.name[:-3] for p in (job.parent / ".d365-history" / "blobs").glob("*.gz")}
    assert blobs == used
    assert fh.prune(1) == 2 and len(fh.versions()) == 2


def test_restore_is_recorded_as_a_new_version(job):
    write_text_atomic(job, V2)
    v = history.restore(job, "v1")
    assert job.read_text() == V1 and v.source == "restore" and v.note == "from v1"
    assert (job.parent / "people.yaml.bak").read_text() == V2
    with pytest.raises(HistoryError, match="already has the content"):
        history.restore(job, "v1")


def test_diffs(job):
    write_text_atomic(job, V2)
    text = history.unified(job)
    assert "-sources: {}" not in text and "+description: two" in text and "(v1)" in text
    assert "(current)" in text
    assert history.unified(job, "v2", "v1").count("-description: two") == 1
    rows = history.side_by_side(V1, V2)
    assert [r.kind for r in rows] == ["same", "same", "add", "same"]
    assert history.side_by_side(V1, V1) == []
    long_a = "".join(f"k{i}: {i}\n" for i in range(40))
    long_b = long_a.replace("k20: 20", "k20: changed")
    rows = history.side_by_side(long_a, long_b)
    assert any(r.kind == "gap" for r in rows)
    change = next(r for r in rows if r.kind == "change")
    assert change.left == "k20: 20" and change.right == "k20: changed" and change.left_no == 21


def test_settings_and_switch_off(job, monkeypatch):
    assert history.load_settings().keep == 100
    history.save_settings(history.Settings(keep=7))
    assert history.load_settings().keep == 7
    assert json.loads(history.settings_path().read_text())["keep"] == 7
    monkeypatch.setenv("D365TOOL_HISTORY", "off")
    write_text_atomic(job, V2)
    assert FileHistory(job).versions() == []


def test_tracking_context_records_plain_writes(job):
    with history.tracking(job, "import"):
        job.write_text(V3, encoding="utf-8")
    assert [v.source for v in FileHistory(job).versions()] == ["original", "import"]


def test_a_broken_index_never_breaks_a_save(job):
    folder = job.parent / ".d365-history"
    folder.mkdir()
    (folder / "people.yaml.json").write_text("{not json", encoding="utf-8")
    write_text_atomic(job, V2)
    assert job.read_text() == V2
