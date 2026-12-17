"""Script files shared by several jobs: who uses a file, saving it in place with the conflict
check and a version, moving inline code to a file, renaming with the references."""

from __future__ import annotations

from pathlib import Path

import pytest

from d365tool.jobs import history, load_job
from d365tool.jobs.io import JobDocument
from d365tool.scripts import files

CODE = "def process(row, ctx):\n    return {'name': row['name'].upper()}\n"


def job_yaml(name: str, ref: str, step: str = "upper") -> str:
    return f"""job: {name}
sources:
  people: {{type: csv, path: people.csv}}
steps:
  - name: {step}
    script:
      inputs: [people]
      file: {ref}
destinations:
  - {{type: csv, from: {step}, path: out.csv}}
"""


FLOW = """flow: nightly
tasks:
  - name: prepare
    type: script
    file: scripts/build_rows.py
  - name: group
    type: sequence
    tasks:
      - name: inner
        type: script
        file: ../other/elsewhere.py
"""


@pytest.fixture
def project(tmp_path: Path) -> Path:
    home = tmp_path / "proj"
    (home / "scripts").mkdir(parents=True)
    (home / "sub").mkdir()
    (home / "scripts" / "build_rows.py").write_text(CODE, encoding="utf-8")
    (home / "a.yaml").write_text(job_yaml("contoso-a", "scripts/build_rows.py"), encoding="utf-8")
    (home / "sub" / "b.yaml").write_text(
        job_yaml("contoso-b", "../scripts/build_rows.py", "shape"), encoding="utf-8"
    )
    (home / "c.yaml").write_text(job_yaml("contoso-c", "scripts/other.py"), encoding="utf-8")
    (home / "nightly.flow.yaml").write_text(FLOW, encoding="utf-8")
    (home / "logs").mkdir()
    (home / "logs" / "ignored.yaml").write_text(job_yaml("x", "scripts/build_rows.py"))
    return home


def test_users_resolve_paths_relative_to_each_job(project: Path):
    target = project / "scripts" / "build_rows.py"
    uses = files.users(project, target)
    assert sorted((u.name, u.step, u.kind) for u in uses) == [
        ("contoso-a", "upper", "job"),
        ("contoso-b", "shape", "job"),
        ("nightly", "prepare", "flow"),
    ]
    assert {u.ref for u in uses} == {"scripts/build_rows.py", "../scripts/build_rows.py"}
    assert files.describe_users(uses) == "used by 2 jobs and 1 flow"
    assert files.describe_users([]) == "used by 0 jobs"
    assert files.describe_users(uses[:1]) == "used by 1 job"


def test_list_scripts_with_their_jobs(project: Path):
    (project / "scripts" / "notes.txt").write_text("not a script")
    (project / "scripts" / "lib").mkdir()
    (project / "scripts" / "lib" / "helper.cs").write_text("// c#")
    listed = {s.rel: s for s in files.list_scripts(project)}
    assert set(listed) == {"scripts/build_rows.py", "scripts/lib/helper.cs"}
    assert len(listed["scripts/build_rows.py"].jobs) == 3
    assert listed["scripts/lib/helper.cs"].language == "csharp"
    assert listed["scripts/lib/helper.cs"].uses == []


def test_save_shared_file_keeps_file_and_records_a_version(project: Path):
    target = project / "scripts" / "build_rows.py"
    text, h = files.read_script(target)
    new = CODE.replace("upper()", "title()")
    res = files.save_script(target, new, base=h)
    assert res.changed and res.version == "v2" and res.versions == 2
    assert target.read_text(encoding="utf-8") == new
    versions = history.FileHistory(target).versions()
    assert [v.source for v in versions] == ["original", "save"]
    assert history.FileHistory(target).text(versions[0]) == CODE
    for job in ("a.yaml", "sub/b.yaml"):
        assert "file:" in (project / job).read_text()
        assert load_job(project / job).steps[0].script.file
    again = files.save_script(target, new, base=res.hash)
    assert not again.changed


def test_save_refuses_when_the_file_changed_on_disk(project: Path):
    target = project / "scripts" / "build_rows.py"
    _, h = files.read_script(target)
    target.write_text(CODE + "# changed elsewhere\n", encoding="utf-8")
    with pytest.raises(files.ScriptConflict) as e:
        files.save_script(target, CODE + "# mine\n", base=h)
    assert "changed on disk" in str(e.value)
    assert e.value.current_hash == files.text_hash(CODE + "# changed elsewhere\n")
    assert target.read_text().endswith("# changed elsewhere\n")
    res = files.save_script(target, CODE + "# mine\n", base=h, force=True)
    assert res.changed and target.read_text().endswith("# mine\n")
    srcs = [history.FileHistory(target).text(v) for v in history.FileHistory(target).versions()]
    assert any(s.endswith("# changed elsewhere\n") for s in srcs)


def test_save_keeps_crlf_and_bom(tmp_path: Path):
    p = tmp_path / "x.py"
    p.write_bytes(b"\xef\xbb\xbfdef process(row, ctx):\r\n    return row\r\n")
    text, h = files.read_script(p)
    assert text == "def process(row, ctx):\n    return row\n"
    files.save_script(p, text + "# more", base=h)
    raw = p.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n# more\r\n" in raw


def test_save_refuses_a_missing_file_unless_created(tmp_path: Path):
    with pytest.raises(files.ScriptFileError):
        files.save_script(tmp_path / "gone.py", CODE)
    files.save_script(tmp_path / "new.py", CODE, create=True)
    assert (tmp_path / "new.py").read_text() == CODE


def test_move_inline_code_to_a_file(tmp_path: Path):
    home = tmp_path / "proj"
    (home / "jobs").mkdir(parents=True)
    job = home / "jobs" / "j.yaml"
    job.write_text(
        "job: contoso\nsources:\n  people: {type: csv, path: p.csv}\nsteps:\n  - name: s\n"
        "    script:\n      inputs: [people]\n      code: |\n        def process(row, ctx):\n"
        "            return row\n",
        encoding="utf-8",
    )
    doc = JobDocument.open(job)
    target = files.unique_script_path(home, "s")
    assert target == home / "scripts" / "s.py"
    ref = files.move_to_file(doc, 0, job, target)
    doc.save()
    assert ref == "../scripts/s.py"
    assert target.read_text() == "def process(row, ctx):\n    return row\n"
    spec = load_job(job).steps[0].script
    assert spec.file == "../scripts/s.py" and spec.code is None
    assert files.unique_script_path(home, "s").name == "s_2.py"
    with pytest.raises(files.ScriptFileError, match="no inline code"):
        files.move_to_file(JobDocument.open(job), 0, job, home / "scripts" / "t.py")


def test_rename_updates_references_after_confirmation(project: Path):
    old = project / "scripts" / "build_rows.py"
    files.save_script(old, CODE + "# v2\n", base=files.read_script(old)[1])
    new = project / "scripts" / "shared" / "rows.py"
    res = files.rename_script(project, old, new)
    assert not old.exists() and new.read_text().endswith("# v2\n")
    assert sorted(p.name for p in res.updated) == ["a.yaml", "b.yaml", "nightly.flow.yaml"]
    assert res.references == 3
    assert load_job(project / "a.yaml").steps[0].script.file == "scripts/shared/rows.py"
    assert load_job(project / "sub" / "b.yaml").steps[0].script.file == "../scripts/shared/rows.py"
    flow = (project / "nightly.flow.yaml").read_text()
    assert "file: scripts/shared/rows.py" in flow and "file: ../other/elsewhere.py" in flow
    assert load_job(project / "c.yaml").steps[0].script.file == "scripts/other.py"
    # each changed job keeps its previous content as a version
    assert history.FileHistory(project / "a.yaml").versions()[0].source == "original"
    # the script's history moved with it
    moved = history.FileHistory(new).versions()
    assert len(moved) == 2 and history.FileHistory(new).text(moved[0]) == CODE
    assert history.FileHistory(old).versions() == []


def test_rename_without_updating_leaves_jobs_alone(project: Path):
    old = project / "scripts" / "build_rows.py"
    files.rename_script(project, old, project / "scripts" / "renamed.py", update=False)
    assert load_job(project / "a.yaml").steps[0].script.file == "scripts/build_rows.py"


def test_rename_refusals(project: Path):
    old = project / "scripts" / "build_rows.py"
    (project / "scripts" / "taken.py").write_text("x")
    with pytest.raises(files.ScriptFileError, match="already exists"):
        files.rename_script(project, old, project / "scripts" / "taken.py")
    with pytest.raises(files.ScriptFileError, match="file type"):
        files.rename_script(project, old, project / "scripts" / "rows.cs")


@pytest.mark.parametrize(
    "rel",
    ["../x.py", "/etc/x.py", "scripts/x.txt", "", "C:/x.py", "~/x.py", "scripts/$bad.py"],
)
def test_safe_rel_refuses_paths_outside_or_odd(project: Path, rel: str):
    with pytest.raises(files.ScriptFileError):
        files.safe_rel(project, rel)


def test_safe_rel_refuses_symlinks(project: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text(CODE)
    (project / "linked").symlink_to(outside)
    with pytest.raises(files.ScriptFileError):
        files.safe_rel(project, "linked/x.py")
    assert files.safe_rel(project, "scripts/build_rows.py", must_exist=True).is_file()
    with pytest.raises(files.ScriptFileError, match="no script file"):
        files.safe_rel(project, "scripts/missing.py", must_exist=True)


def test_new_script(project: Path):
    p = files.new_script(project, "scripts/fresh.py", CODE)
    assert p.read_text() == CODE
    with pytest.raises(files.ScriptFileError, match="already exists"):
        files.new_script(project, "scripts/fresh.py", CODE)
