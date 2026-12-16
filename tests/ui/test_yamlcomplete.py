# ruff: noqa: E501 - YAML fixtures read best on one line
from __future__ import annotations

import pytest

from d365tool.schema_export import build_schema
from d365tool.ui.yamlcomplete import (
    SchemaNav,
    key_items,
    local_tables,
    rank,
    special,
    value_items,
    yaml_context,
)

JOB = SchemaNav(build_schema("job"))
FLOW = SchemaNav(build_schema("flow"))


def at(text: str):
    pos = text.index("§")
    return yaml_context(text.replace("§", ""), pos)


def labels(items):
    return [i["label"] for i in items]


def test_top_level_keys_skip_those_written():
    ctx = at("job: a\nsources: {}\n§\n")
    assert ctx.kind == "key" and ctx.path == []
    keys = labels(key_items(JOB, ctx))
    assert (
        "steps" in keys and "destinations" in keys and "sources" not in keys and "job" not in keys
    )


@pytest.mark.parametrize(
    ("text", "want", "absent"),
    [
        (
            "job: a\nsteps:\n  - name: s\n    transform:\n      type: lookup\n      §\n",
            "reference",
            "expr",
        ),
        (
            "job: a\nsteps:\n  - name: s\n    transform:\n      §\n      type: sort\n",
            "by",
            "reference",
        ),
        ("job: a\nsources:\n  people:\n    type: csv\n    §\n", "delimiter", "fetchxml"),
        ("job: a\nsources:\n  acc:\n    type: dataverse\n    §\n", "fetchxml", "delimiter"),
        ("job: a\ndestinations:\n  - type: csv\n    §\n", "path", "entity"),
        ("job: a\ndestinations:\n  - entity: contact\n    §\n", "action", "path"),
        ("job: a\ndestinations:\n- entity: contact\n  options:\n    §\n", "batch_size", "action"),
    ],
)
def test_keys_follow_the_type_next_to_the_cursor(text, want, absent):
    keys = labels(key_items(JOB, at(text)))
    assert want in keys and absent not in keys


def test_values_of_type_action_and_booleans():
    assert "lookup" in labels(
        value_items(JOB, at("job: a\nsteps:\n  - name: s\n    transform:\n      type: §\n"))
    )
    srcs = labels(value_items(JOB, at("job: a\nsources:\n  x:\n    type: §\n")))
    assert {"csv", "dataverse", "sqlserver"} <= set(srcs)
    acts = labels(value_items(JOB, at("job: a\ndestinations:\n  - entity: x\n    action: §\n")))
    assert acts[:3] == ["create", "update", "upsert"]
    assert labels(value_items(JOB, at("job: a\nenabled: §\n"))) == ["true", "false"]
    flow = labels(value_items(FLOW, at("flow: a\ntasks:\n  - name: t\n    type: §\n")))
    assert {"job", "foreach", "if", "sql"} <= set(flow)


def test_nested_flow_tasks_and_sequence_at_parent_indent():
    ctx = at(
        "flow: a\ntasks:\n  - name: t\n    type: foreach\n    tasks:\n      - name: u\n        type: sql\n        §\n"
    )
    assert ctx.path_text() == "tasks/[]/tasks/[]"
    assert "query" in labels(key_items(FLOW, ctx))
    ctx = at("job: a\nsteps:\n- name: s\n  sql: x\n- §\n")
    assert ctx.kind == "item" and ctx.path_text() == "steps/[]"
    assert {"name", "sql", "transform"} <= set(labels(key_items(JOB, ctx)))


def test_no_completion_inside_block_scalars_and_comments():
    assert at("job: a\nsteps:\n  - name: s\n    sql: |\n      SELECT §\n").kind == "none"
    assert at("job: a\n# a comm§\n").kind == "none"
    after = at("job: a\nsteps:\n  - name: s\n    sql: |\n      SELECT 1\n    §\n")
    assert after.kind == "key" and after.path_text() == "steps/[]"


def test_replace_range_covers_the_word():
    text = "job: a\ndestinations:\n  - entity: contact\n    act§ion: x\n"
    ctx = at(text)
    plain = text.replace("§", "")
    assert plain[ctx.start : ctx.end] == "action" and ctx.prefix == "act"


def test_special_names():
    assert special(at("job: a\ndestinations:\n  - entity: con§\n"), "job") == ("entity", None)
    ctx = at("job: a\ndestinations:\n  - entity: contact\n    columns:\n      last§\n")
    assert special(ctx, "job") == ("attribute", "contact")
    ctx = at("job: a\ndestinations:\n  - entity: account\n    match:\n      alternate_key: §\n")
    assert special(ctx, "job") == ("attribute", "account")
    ctx = at(
        "job: a\nsources:\n  people: {type: csv}\nsteps:\n  - name: clean\n    sql: x\ndestinations:\n  - from: §\n"
    )
    assert special(ctx, "job") == ("table", None)
    assert local_tables(ctx.root) == ["people", "clean"]
    assert special(at("job: a\nprofile: §\n"), "job") == ("profile", None)
    assert special(at("flow: a\ntasks:\n  - name: t\n    type: job\n    job: §\n"), "flow") == (
        "jobfile",
        None,
    )


def test_rank_prefers_prefixes():
    items = [{"label": "createdon"}, {"label": "accountid"}, {"label": "account"}]
    assert labels(rank(items, "acc")) == ["account", "accountid"]
    assert labels(rank(items, "")) == ["createdon", "accountid", "account"]
