from __future__ import annotations

import json

import pytest
import respx
from conftest import open_mcp
from engine.fixtures import mock_contact_metadata
from mcp.client import Client

from d365tool.config import McpGroups
from d365tool.store import open_mcp_store

BASE = "https://org.crm.dynamics.com/api/data/v9.2/"
AUTHORING = {
    "list_examples",
    "get_job",
    "get_flow",
    "create_job",
    "update_job",
    "create_flow",
    "update_flow",
}

JOB = """\
# Copies people to a file
job: contoso-people
sources:
  people:
    type: csv
    path: data/people.csv   # input
steps:
  - name: tidy
    sql: SELECT lastname FROM people
destinations:
  - type: csv
    from: tidy
    path: out/people.csv
"""

FLOW = """\
# Runs the people job
flow: contoso-nightly
vars:
  loaded: {type: int, default: 0}
tasks:
  - name: wait_a_bit
    type: wait
    seconds: 0
"""


@pytest.fixture(autouse=True)
def router():
    with respx.mock(assert_all_called=False) as r:
        yield r


@pytest.fixture
def jobs(ctx, tmp_path):
    d = tmp_path / "jobs"
    (d / "data").mkdir(parents=True)
    (d / "data" / "people.csv").write_text("lastname\nLovelace\n")
    ctx.jobs_dir = d
    open_mcp(dev=McpGroups(read=True, authoring=True))
    return d


async def call(server, name, args=None):
    async with Client(server) as c:
        return await c.call_tool(name, args or {})


def ok(res):
    assert not res.is_error, res.content[0].text
    sc = res.structured_content
    return sc.get("result", sc) if sc is not None and list(sc) == ["result"] else sc


def refused(res) -> str:
    assert res.is_error
    return res.content[0].text


def last_audit():
    with open_mcp_store() as s:
        return s.list_mcp_audit(1)[0]


async def test_group_switch_gates_tools(server, jobs):
    async with Client(server) as c:
        assert AUTHORING <= {t.name for t in (await c.list_tools()).tools}
        open_mcp(dev=McpGroups(read=True))
        assert not AUTHORING & {t.name for t in (await c.list_tools()).tools}
        res = await c.call_tool("create_job", {"name": "x", "yaml": JOB})
    assert "Jobs authoring tools are off" in refused(res)
    assert last_audit()["outcome"] == "refused"
    assert not (jobs / "x.yaml").exists()


async def test_group_is_off_by_default(profiles, server):
    async with Client(server) as c:
        assert not AUTHORING & {t.name for t in (await c.list_tools()).tools}


async def test_create_job_saves_and_returns_diff(server, jobs):
    out = ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    assert out["saved"] and out["created"] and out["ref"] == "contoso-people.yaml"
    assert "+job: contoso-people" in out["diff"] and out["diff"].startswith("--- /dev/null")
    saved = (jobs / "contoso-people.yaml").read_text()
    assert "# Copies people to a file" in saved and "# input" in saved
    assert not (jobs / "contoso-people.yaml.bak").exists()
    row = last_audit()
    assert row["tool"] == "create_job" and row["outcome"] == "ok"
    assert "yaml" in row["args_json"]


async def test_create_sets_missing_name_key(server, jobs):
    text = JOB.replace("job: contoso-people\n", "")
    out = ok(await call(server, "create_job", {"name": "People load", "yaml": text}))
    assert out["ref"] == "People-load.yaml"
    assert "job: People load" in (jobs / "People-load.yaml").read_text()


async def test_create_refuses_existing_file(server, jobs):
    ok(await call(server, "create_job", {"name": "a", "yaml": JOB.replace("people\n", "a\n", 1)}))
    msg = refused(await call(server, "create_job", {"name": "a", "yaml": JOB}))
    assert "already exists" in msg


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("job: x\nsources: [", "yaml"),
        ("- just\n- a list\n", "mapping"),
        ("job: x\nbogus_key: 1\n", "bogus_key"),
        ("job: x\nsources:\n  a: {type: csv}\n", "sources.a"),
        (
            "job: x\nsources:\n  a: {type: csv, path: data/people.csv}\n"
            "steps:\n  - {name: s, sql: SELECT nope FROM a}\n",
            "nope",
        ),
        ("flow: x\ntasks: []\n", "flow"),
    ],
)
async def test_invalid_content_is_refused_with_findings(server, jobs, text, needle):
    msg = refused(await call(server, "create_job", {"name": "bad", "yaml": text}))
    assert "Not saved" in msg and needle in msg
    assert not list(jobs.glob("bad*"))
    assert last_audit()["outcome"] == "error"


async def test_empty_yaml_refused(server, jobs):
    assert "empty" in refused(await call(server, "create_job", {"name": "e", "yaml": "  \n"}))


async def test_update_keeps_comments_makes_backup_and_diff(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    new = JOB.replace("SELECT lastname FROM people", "SELECT lastname FROM people WHERE 1 = 1")
    # The client sends the text without comments, as many do.
    bare = "\n".join(line.split("#")[0].rstrip() for line in new.splitlines()) + "\n"
    out = ok(await call(server, "update_job", {"name": "contoso-people", "yaml": bare}))
    assert out["saved"] and not out["created"] and out["backup"] == "contoso-people.yaml.bak"
    assert "+    sql: SELECT lastname FROM people WHERE 1 = 1" in out["diff"]
    text = (jobs / "contoso-people.yaml").read_text()
    assert "# Copies people to a file" in text and "# input" in text
    assert "WHERE 1 = 1" in text
    assert (jobs / "contoso-people.yaml.bak").read_text() == JOB


async def test_update_with_patch(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    patch = {"description": "People copy", "sources": {"people": {"path": "data/people.csv"}}}
    out = ok(await call(server, "update_job", {"name": "contoso-people.yaml", "patch": patch}))
    assert out["saved"] and "+description: People copy" in out["diff"]
    gone = ok(
        await call(server, "update_job", {"name": "contoso-people", "patch": {"description": None}})
    )
    assert "-description: People copy" in gone["diff"]
    assert "description" not in (jobs / "contoso-people.yaml").read_text()
    same = ok(
        await call(server, "update_job", {"name": "contoso-people", "patch": {"enabled": True}})
    )
    assert same["saved"] is True and "+enabled: true" in same["diff"]


async def test_update_no_change_writes_nothing(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    before = (jobs / "contoso-people.yaml").read_text()
    out = ok(await call(server, "update_job", {"name": "contoso-people", "yaml": JOB}))
    assert out["changed"] is False and out["saved"] is False
    assert (jobs / "contoso-people.yaml").read_text() == before
    assert not (jobs / "contoso-people.yaml.bak").exists()


async def test_invalid_update_leaves_file_alone(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    before = (jobs / "contoso-people.yaml").read_text()
    bad = {"steps": [{"name": "tidy", "sql": "SELECT missing_col FROM people"}]}
    msg = refused(await call(server, "update_job", {"name": "contoso-people", "patch": bad}))
    assert "Not saved" in msg and "missing_col" in msg
    assert (jobs / "contoso-people.yaml").read_text() == before
    assert not (jobs / "contoso-people.yaml.bak").exists()


async def test_update_needs_exactly_one_of_yaml_and_patch(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    both = {"name": "contoso-people", "yaml": JOB, "patch": {"enabled": False}}
    assert refused(await call(server, "update_job", both))
    assert refused(await call(server, "update_job", {"name": "contoso-people"}))


@pytest.mark.parametrize(
    "name", ["../outside.yaml", "/etc/passwd.yaml", "sub/../../x.yaml", "..\\x.yaml"]
)
async def test_update_stays_in_jobs_folder(server, jobs, tmp_path, name):
    (tmp_path / "outside.yaml").write_text(JOB)
    res = await call(server, "update_job", {"name": name, "patch": {"enabled": False}})
    assert res.is_error
    assert (tmp_path / "outside.yaml").read_text() == JOB
    assert not (tmp_path / "outside.yaml.bak").exists()


async def test_get_job_through_symlink_is_refused(server, jobs, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.yaml").write_text(JOB)
    try:
        (jobs / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not available")
    assert refused(await call(server, "get_job", {"name": "link/x.yaml"}))


@pytest.mark.parametrize("name", ["../evil", "a/b/c", "..", "C:\\temp\\x", "con", "  "])
async def test_create_names_are_sanitised(server, jobs, tmp_path, name):
    res = await call(server, "create_job", {"name": name, "yaml": JOB})
    if not res.is_error:
        ref = ok(res)["ref"]
        assert "/" not in ref and "\\" not in ref and not ref.startswith(".")
        assert (jobs / ref).is_file()
    assert not (tmp_path / "evil.yaml").exists()
    stray = [p for p in tmp_path.rglob("*.yaml") if jobs not in p.parents and "home" not in p.parts]
    assert stray == []


async def test_get_job_and_list_examples(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    for name in ("contoso-people", "contoso-people.yaml"):
        got = ok(await call(server, "get_job", {"name": name}))
        assert got["yaml"] == (jobs / "contoso-people.yaml").read_text()
        s = got["summary"]
        assert s["job"] == "contoso-people" and s["sources"] == [{"name": "people", "type": "csv"}]
        assert s["steps"] == [{"name": "tidy", "kind": "sql"}]
        assert s["destinations"][0]["target"] == "out/people.csv"
    assert "No job" in refused(await call(server, "get_job", {"name": "nothing"}))
    ex = ok(await call(server, "list_examples"))
    assert ex["total"] >= 4 and {e["kind"] for e in ex["examples"]} == {"job", "flow"}
    one = ok(await call(server, "list_examples", {"name": ex["examples"][0]["name"]}))
    assert one["yaml"].startswith("#")


async def test_flows_create_update_get(server, jobs):
    out = ok(await call(server, "create_flow", {"name": "contoso-nightly", "yaml": FLOW}))
    assert out["saved"] and out["ref"] == "contoso-nightly.yaml"
    assert "No job" in refused(await call(server, "get_job", {"name": "contoso-nightly"}))
    got = ok(await call(server, "get_flow", {"name": "contoso-nightly"}))
    assert got["summary"]["tasks"] == [{"path": "wait_a_bit", "type": "wait"}]
    out = ok(
        await call(
            server,
            "update_flow",
            {"name": "contoso-nightly", "patch": {"description": "Nightly run"}},
        )
    )
    assert (
        out["backup"] == "contoso-nightly.yaml.bak" and "+description: Nightly run" in out["diff"]
    )
    assert "# Runs the people job" in (jobs / "contoso-nightly.yaml").read_text()
    bad = FLOW.replace("type: wait", "type: nonsense")
    msg = refused(await call(server, "update_flow", {"name": "contoso-nightly", "yaml": bad}))
    assert "Not saved" in msg
    cyc = FLOW + "  - {name: second, type: wait, seconds: 0, after: nothing_here}\n"
    assert "Not saved" in refused(await call(server, "create_flow", {"name": "c", "yaml": cyc}))
    assert "looks like a job" in refused(
        await call(server, "create_flow", {"name": "j", "yaml": JOB})
    )


DV_JOB = """\
job: contoso-load
profile: dev
sources:
  input: {type: csv, path: data/people.csv}
destinations:
  - type: dataverse
    from: input
    entity: contact
    action: create
    columns: {lastname: lastname, nosuchattribute: lastname}
"""


async def test_validation_uses_metadata_of_an_open_environment(server, jobs, router):
    mock_contact_metadata(router, BASE)
    msg = refused(await call(server, "create_job", {"name": "dv", "yaml": DV_JOB}))
    assert "nosuchattribute" in msg
    assert not (jobs / "dv.yaml").exists()
    good = DV_JOB.replace(", nosuchattribute: lastname", "")
    out = ok(await call(server, "create_job", {"name": "dv", "yaml": good}))
    assert out["checked"] == "environment 'dev'"
    assert last_audit()["profile"] == "dev"


async def test_falls_back_to_offline_when_environment_is_not_open(server, jobs):
    open_mcp(other=McpGroups(read=True, authoring=True))
    out = ok(await call(server, "create_job", {"name": "dv", "yaml": DV_JOB}))
    assert out["checked"] == "offline" and out["notes"]
    assert json.dumps(out)


async def test_updates_are_versioned_and_history_tools_read_them(server, jobs):
    ok(await call(server, "create_job", {"name": "contoso-people", "yaml": JOB}))
    new = JOB.replace("SELECT lastname FROM people", "SELECT lastname FROM people WHERE 1 = 1")
    ok(await call(server, "update_job", {"name": "contoso-people", "yaml": new}))
    hist = ok(await call(server, "file_history", {"name": "contoso-people"}))
    assert hist["ref"] == "contoso-people.yaml" and hist["total"] == 2
    newest, oldest = hist["versions"]
    assert newest["source"] == "mcp" and newest["current"] and newest["note"] == "update_job"
    assert oldest["version"] == "v1" and not oldest["current"]
    diff = ok(await call(server, "file_diff", {"name": "contoso-people"}))
    assert "+    sql: SELECT lastname FROM people WHERE 1 = 1" in diff["diff"]
    assert diff["a"] == "previous" and diff["b"] == "current"
    msg = refused(await call(server, "file_diff", {"name": "contoso-people", "a": "v9"}))
    assert "no version" in msg
    assert "kind is job or flow" in refused(
        await call(server, "file_history", {"name": "contoso-people", "kind": "x"})
    )
