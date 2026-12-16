from __future__ import annotations

import json

import pytest
from conftest import open_mcp
from mcp.client import Client

from d365tool.config import McpGroups
from d365tool.examples import example_names
from d365tool.store import open_mcp_store

PROMPTS = {
    "build_load_job",
    "explain_job",
    "convert_ssis_script",
    "review_dry_run",
    "investigate_failed_run",
}


async def read(server, uri):
    async with Client(server) as c:
        res = await c.read_resource(uri)
    return res.contents[0].text


async def test_resources_and_prompts_listed_when_active(server):
    async with Client(server) as c:
        uris = {str(r.uri) for r in (await c.list_resources()).resources}
        templates = {t.uri_template for t in (await c.list_resource_templates()).resource_templates}
        prompts = {p.name for p in (await c.list_prompts()).prompts}
    assert {
        "d365://schema/job",
        "d365://schema/flow",
        "d365://schema/checks",
        "d365://help/fields",
        "d365://help/sql",
        "d365://help/fetchxml",
    } <= uris
    assert "d365://examples/{name}" in templates
    assert "d365://{profile}/entities/{logical_name}" in templates
    assert prompts == PROMPTS


async def test_resources_and_prompts_hidden_when_inactive(server):
    open_mcp(active=False, dev=McpGroups(read=True))
    async with Client(server) as c:
        assert (await c.list_resources()).resources == []
        assert (await c.list_resource_templates()).resource_templates == []
        assert (await c.list_prompts()).prompts == []
        with pytest.raises(Exception, match="inactive"):
            await c.read_resource("d365://schema/job")
        with pytest.raises(Exception, match="inactive"):
            await c.get_prompt("explain_job", {"job": "x"})


async def test_hidden_when_read_group_is_off(server):
    open_mcp(dev=McpGroups(control=True))
    async with Client(server) as c:
        assert (await c.list_prompts()).prompts == []
        assert (await c.list_resources()).resources == []


@pytest.mark.parametrize("kind", ["job", "flow", "checks"])
async def test_schema_resources_readable(server, kind):
    schema = json.loads(await read(server, f"d365://schema/{kind}"))
    assert schema["$schema"].startswith("https://json-schema.org/")
    assert "$defs" in schema


async def test_job_schema_has_help_text_and_examples(server):
    schema = json.loads(await read(server, "d365://schema/job"))
    assert schema["properties"]["vars"]["examples"]
    assert "Values steps read" in schema["properties"]["vars"]["description"]


async def test_help_resources(server):
    fields = json.loads(await read(server, "d365://help/fields"))
    assert fields["job.vars"]["examples"] and fields["job.vars"]["text"]
    some = json.loads(await read(server, "d365://help/fields/source.csv"))
    assert some and all(k.startswith("source.csv") for k in some)
    sql = await read(server, "d365://help/sql")
    assert sql.startswith("# SQL") and "```sql" in sql
    fx = await read(server, "d365://help/fetchxml")
    assert "```xml" in fx and "Condition operators" in fx
    async with Client(server) as c:
        with pytest.raises(Exception, match="No field help"):
            await c.read_resource("d365://help/fields/nope.nothing")


@pytest.mark.parametrize("name", example_names())
async def test_example_resources(server, name):
    text = await read(server, f"d365://examples/{name}")
    assert text.strip().startswith("#") and ("job:" in text or "flow:" in text)


async def test_unknown_example(server):
    async with Client(server) as c:
        with pytest.raises(Exception, match="No example"):
            await c.read_resource("d365://examples/nothing")


async def test_resource_reads_are_audited(server):
    await read(server, "d365://schema/job")
    with open_mcp_store() as s:
        row = s.list_mcp_audit(1)[0]
    assert row["tool"] == "schema_resource" and row["outcome"] == "ok"


async def test_prompts_point_at_tools_and_resources(server):
    async with Client(server) as c:
        load = await c.get_prompt(
            "build_load_job", {"file_description": "a CSV of people", "entity": "contact"}
        )
        explain = await c.get_prompt("explain_job", {"job": "nightly.yaml"})
        convert = await c.get_prompt("convert_ssis_script", {"job": "a.yaml", "step": "clean"})
        review = await c.get_prompt("review_dry_run", {"run_id": "7"})
        why = await c.get_prompt("investigate_failed_run", {"run_id": "7"})

    def text(r):
        return r.messages[0].content.text

    assert "contact" in text(load) and "d365://schema/job" in text(load)
    assert "describe_entity" in text(load) and "validate_job" in text(load)
    assert "nightly.yaml" in text(explain) and "get_job" in text(explain)
    assert "clean" in text(convert) and "update_job" in text(convert)
    assert "run_status" in text(review) and "data_viewer_rows" in text(review)
    assert "run_events" in text(why) and "7" in text(why)
    for t in map(text, (load, explain, convert, review, why)):
        for banned in ("assistant", "Claude", "AI "):
            assert banned not in t
