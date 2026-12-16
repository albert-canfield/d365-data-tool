"""The data transforms (compare, fingerprint, mask, validate, dedupe, window functions,
split / join rows, JSON / XML, audit columns): generated SQL and the rows they give."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from d365tool.jobs.compile import compile_transform
from d365tool.jobs.datafuncs import canonical, fingerprint
from d365tool.jobs.models import Job, Step
from d365tool.jobs.sqlfuncs import connect, set_run_info
from d365tool.jobs.steps import StepError, execute_step
from d365tool.jobs.validate import check_structure

ACCOUNTS = (
    ["accountid", "name", "city", "revenue"],
    [
        (1, "Contoso", "London", "100"),
        (2, "Fabrikam ", "Leeds", 250),
        (3, "Northwind", "York", 30),
        (None, "No key", None, None),
    ],
)
TARGET = (
    ["accountid", "name", "city", "revenue", "statecode"],
    [
        ("1", "contoso", "London", 100.0, 0),
        (2, "Fabrikam", "Leeds", 260, 0),
        (9, "Litware", "Hull", 5, 1),
    ],
)


def db(**tables: tuple[list[str], list[tuple]]) -> Any:
    con = connect()
    for name, (cols, rows) in tables.items():
        quoted = ", ".join('"' + c + '"' for c in cols)
        con.execute(f'CREATE TABLE "{name}" ({quoted})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(cols))})', rows)
    return con


def step(name: str, transform: dict[str, Any]) -> Step:
    return Step.model_validate({"name": name, "transform": transform})


def run(con, s: Step, params: dict[str, Any] | None = None) -> dict[str, int]:
    return execute_step(con, s, params if params is not None else {}, base_dir=Path.cwd())


def rows(con, table: str) -> list[tuple]:
    return con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()


def cols(con, table: str) -> list[str]:
    return [c[0] for c in con.execute(f'SELECT * FROM "{table}" LIMIT 0').description]


def sql_of(con, s: Step) -> str:
    return compile_transform(s.name, s.transform, lambda t: cols(con, t)).sql()


def temp_tables(con) -> list[str]:
    return [r[0] for r in con.execute("SELECT name FROM sqlite_temp_master")]


# Compare


def test_compare_outputs_and_status():
    con = db(accounts=ACCOUNTS, target=TARGET)
    s = step(
        "diff",
        {
            "type": "compare",
            "input": "accounts",
            "compare_to": "target",
            "keys": ["accountid"],
            "ignore_case": True,
            "ignore_whitespace": True,
            "changes_column": "_changed",
        },
    )
    assert run(con, s) == {
        "diff": 5,
        "diff__new": 2,
        "diff__changed": 1,
        "diff__unchanged": 1,
        "diff__missing": 1,
    }
    # '1' = 1, 'contoso' = 'Contoso', '100' = 100.0; trailing spaces ignored.
    assert rows(con, "diff") == [
        (1, "Contoso", "London", "100", "unchanged", None),
        (2, "Fabrikam ", "Leeds", 250, "changed", "revenue"),
        (3, "Northwind", "York", 30, "new", None),
        (None, "No key", None, None, "new", None),
        (9, "Litware", "Hull", 5, "missing", None),
    ]
    assert rows(con, "diff__changed") == [(2, "Fabrikam ", "Leeds", 250, "revenue")]
    assert cols(con, "diff__missing") == TARGET[0]
    assert rows(con, "diff__missing") == [(9, "Litware", "Hull", 5, 1)]
    assert temp_tables(con) == []


def test_compare_is_case_sensitive_by_default_and_lists_columns():
    con = db(accounts=ACCOUNTS, target=TARGET)
    s = step(
        "diff",
        {
            "type": "compare",
            "input": "accounts",
            "compare_to": "target",
            "keys": ["accountid"],
            "columns": ["name"],
            "changes_column": "_changed",
        },
    )
    run(con, s)
    # Only name is compared: 'Contoso' / 'contoso' and 'Fabrikam ' / 'Fabrikam' differ.
    assert rows(con, "diff__changed") == [
        (1, "Contoso", "London", "100", "name"),
        (2, "Fabrikam ", "Leeds", 250, "name"),
    ]
    assert rows(con, "diff__unchanged") == []


def test_compare_generated_sql():
    con = db(accounts=ACCOUNTS, target=TARGET)
    s = step(
        "diff",
        {
            "type": "compare",
            "input": "accounts",
            "compare_to": "target",
            "keys": ["accountid"],
            "columns": ["name"],
        },
    )
    sql = sql_of(con, s)
    assert sql.startswith(
        'CREATE TEMP TABLE "_d365tmp_diff_ku" AS\n'
        'SELECT rowid AS _rid, key_text("accountid", 8) AS _k0\n'
        'FROM "accounts";'
    )
    assert 'NOT same(u."name", r."name", 8) AS _d0' in sql
    assert 'CREATE TABLE "diff__new" AS\nSELECT u.*\nFROM "accounts" u\n' in sql
    assert sql.endswith('DROP TABLE temp."_d365tmp_diff";')


def test_compare_errors():
    con = db(accounts=ACCOUNTS, target=TARGET)
    with pytest.raises(StepError, match="key column 'nope' is not in 'accounts'"):
        run(
            con,
            step(
                "d",
                {"type": "compare", "input": "accounts", "compare_to": "target", "keys": ["nope"]},
            ),
        )
    with pytest.raises(ValidationError, match="at least one key"):
        step("d", {"type": "compare", "input": "a", "compare_to": "b", "keys": []})


# Fingerprint


def test_fingerprint_canonical_form_is_documented_and_stable():
    flags = 1 | 4 | 8  # trim, numbers, empty as null
    assert [canonical(v, flags) for v in (None, 5, 5.0, " 5.00 ", "", "a|b\\c", 0.1)] == [
        "\\N",
        "5",
        "5",
        "5",
        "\\N",
        "a\\|b\\\\c",
        "0.1",
    ]
    text = "Contoso|100|\\N"
    assert fingerprint("sha256", flags, "Contoso ", "100", None) == (
        hashlib.sha256(text.encode()).hexdigest()
    )
    # A fixed value: changing the canonical form would change every stored fingerprint.
    assert fingerprint("md5", 0, "Contoso", 1) == hashlib.md5(b"Contoso|1").hexdigest()


def test_fingerprint_transform_detects_changes_only():
    con = db(a=(["id", "name", "n"], [(1, "Contoso", "5"), (2, "Fabrikam", 7)]))
    con.execute("CREATE TABLE b AS SELECT id, name || ' ' AS name, n FROM a")
    con.execute("UPDATE b SET n = 5.0 WHERE id = 1")
    con.execute("UPDATE b SET n = 8 WHERE id = 2")
    s = step("fa", {"type": "fingerprint", "input": "a", "columns": ["name", "n"]})
    assert sql_of(con, s) == (
        'CREATE TABLE "fa" AS\nSELECT *,\n       fingerprint(\'sha256\', 13, "name", "n") '
        'AS "_hash"\nFROM "a";'
    )
    run(con, s)
    run(con, step("fb", {"type": "fingerprint", "input": "b", "columns": ["name", "n"]}))
    a, b = rows(con, "fa"), rows(con, "fb")
    assert a[0][-1] == b[0][-1]  # trailing space and 5 / 5.0 / '5' don't count
    assert a[1][-1] != b[1][-1]
    assert len(a[0][-1]) == 64


# Mask


MASKED = (
    ["contactid", "fullname", "email", "phone", "birthdate", "iban", "notes", "score"],
    [
        (
            1,
            "Ann Smith",
            "ann@contoso.com",
            "+44 7700 900123",
            "1980-05-17",
            "GB29NWBK601613",
            "secret",
            7,
        ),
        (
            2,
            "Bob Jones",
            "bob@fabrikam.com",
            "07700 900456",
            "1975-01-02T10:00:00",
            "NL91ABNA041",
            None,
            3,
        ),
        (3, "Ann Smith", None, None, None, None, "x", None),
    ],
)

MASK_RULES = [
    {"column": "fullname", "strategy": "fake_name"},
    {"column": "email", "strategy": "fake_email", "keep_domain": True},
    {"column": "phone", "strategy": "fake_phone", "keep_country_code": True},
    {"column": "birthdate", "strategy": "shift_date", "days": 10, "key_column": "contactid"},
    {"column": "iban", "strategy": "partial", "keep_first": 2, "keep_last": 2},
    {"column": "notes", "strategy": "redact", "text": "(removed)"},
    {"column": "score", "strategy": "random_number_in_range", "min": 1, "max": 5},
    {"column": "contactid", "strategy": "hash"},
]


def test_mask_is_repeatable_and_keeps_shape(monkeypatch):
    monkeypatch.setenv("D365TOOL_MASK_SEED", "contoso-test-seed")
    s = step("m", {"type": "mask", "input": "contacts", "columns": MASK_RULES})
    con = db(contacts=MASKED)
    run(con, s)
    first = rows(con, "m")
    con2 = db(contacts=MASKED)
    run(con2, s)
    assert rows(con2, "m") == first  # same seed, same output, new connection
    a, b, c = first
    names = [r[1] for r in first]
    assert names[0] == names[2] and names[0] != "Ann Smith"  # same input, same fake
    assert a[2].endswith("@contoso.com") and a[2] != "ann@contoso.com"
    assert a[3].startswith("+44 ") and a[3] != MASKED[1][0][3] and len(a[3]) == 15
    assert b[3].startswith("0") and len(b[3]) == len("07700 900456")
    assert a[4] != "1980-05-17" and len(a[4]) == 10
    assert "T" in b[4]
    assert (a[5], b[5], c[5]) == ("GB**********13", "NL*******41", None)
    assert (a[6], b[6], c[6]) == ("(removed)", None, "(removed)")
    assert all(r[7] is None or 1 <= r[7] <= 5 for r in first)
    assert len(a[0]) == 64 and a[0] != b[0]
    assert c[2] is None and c[3] is None and c[4] is None  # empty stays empty


def test_mask_seed_changes_output_and_comes_from_a_var(monkeypatch):
    rules = [{"column": "fullname", "strategy": "fake_name"}]
    con = db(contacts=MASKED)
    run(
        con,
        step("a", {"type": "mask", "input": "contacts", "columns": rules, "seed": "@s"}),
        {"s": "one"},
    )
    run(
        con,
        step("b", {"type": "mask", "input": "contacts", "columns": rules, "seed": "@s"}),
        {"s": "two"},
    )
    assert rows(con, "a") != rows(con, "b")
    monkeypatch.delenv("D365TOOL_MASK_SEED", raising=False)
    with pytest.raises(StepError, match="environment variable 'D365TOOL_MASK_SEED' is not set"):
        run(con, step("c", {"type": "mask", "input": "contacts", "columns": rules}))


def test_mask_seed_must_be_a_reference_and_sql_has_no_secret(monkeypatch):
    with pytest.raises(ValidationError, match="seed must be a reference"):
        step("m", {"type": "mask", "input": "c", "columns": MASK_RULES[:1], "seed": "hunter2"})
    con = db(contacts=MASKED)
    s = step("m", {"type": "mask", "input": "contacts", "columns": MASK_RULES[:2]})
    sql = sql_of(con, s)
    assert sql.startswith("-- runs in Python: load the masking key (env:D365TOOL_MASK_SEED)")
    assert "mask_fake_name('m', \"fullname\", 'full') AS \"fullname\"" in sql


def test_mask_without_keyed_strategies_needs_no_seed(monkeypatch):
    monkeypatch.delenv("D365TOOL_MASK_SEED", raising=False)
    con = db(contacts=MASKED)
    run(
        con,
        step(
            "m",
            {
                "type": "mask",
                "input": "contacts",
                "columns": [{"column": "notes", "strategy": "null"}],
            },
        ),
    )
    assert [r[6] for r in rows(con, "m")] == [None, None, None]


# Validate


def test_validate_rules_and_outputs():
    data = (
        ["id", "email", "phone", "postcode", "vat", "code", "qty", "country"],
        [
            (
                1,
                "ann@contoso.com",
                "+44 20 7946 0000",
                "SW1A 1AA",
                "GB123456789",
                "ABC-1234",
                5,
                "nl",
            ),
            (2, "not-an-email", "12345", "XX1", "DE12345", "abc", 0, "FR"),
            (None, None, "07700 900123", "ec1a1bb", "NL123456789B01", None, None, None),
        ],
    )
    con = db(contacts=data)
    s = step(
        "v",
        {
            "type": "validate",
            "input": "contacts",
            "rules": [
                {"column": "id", "rule": "required"},
                {"column": "email", "rule": "email"},
                {"column": "phone", "rule": "phone"},
                {"column": "postcode", "rule": "uk_postcode"},
                {"column": "vat", "rule": "vat", "message": "bad VAT"},
                {"column": "code", "rule": "regex", "pattern": "[A-Z]{3}-\\d{4}"},
                {"column": "qty", "rule": "range", "min": 1, "max": 10},
                {
                    "column": "country",
                    "rule": "in_list",
                    "values": ["NL", "BE"],
                    "ignore_case": True,
                },
                {"column": "email", "rule": "length", "max": 12},
            ],
        },
    )
    assert run(con, s) == {"v": 3, "v__valid": 0, "v__invalid": 3}
    errs = [r[-1] for r in rows(con, "v")]
    assert errs == [
        "email: length",
        "email: email; phone: phone; postcode: uk_postcode; bad VAT; code: regex; qty: range; "
        "country: in_list",
        "id: required",
    ]
    assert cols(con, "v__valid") == data[0]
    assert cols(con, "v__invalid") == [*data[0], "_errors"]


def test_validate_valid_rows_and_rule_settings():
    con = db(t=(["a"], [("x",), ("",), (None,)]))
    run(
        con,
        step("v", {"type": "validate", "input": "t", "rules": [{"column": "a", "rule": "email"}]}),
    )
    assert rows(con, "v__valid") == [("",), (None,)]  # empty values pass every rule but required
    with pytest.raises(ValidationError, match="regex rule needs a pattern"):
        step("v", {"type": "validate", "input": "t", "rules": [{"column": "a", "rule": "regex"}]})
    with pytest.raises(ValidationError, match="not a valid regular expression"):
        step(
            "v",
            {
                "type": "validate",
                "input": "t",
                "rules": [{"column": "a", "rule": "regex", "pattern": "("}],
            },
        )
    with pytest.raises(ValidationError, match="range rule needs min or max"):
        step("v", {"type": "validate", "input": "t", "rules": [{"column": "a", "rule": "range"}]})


# Dedupe and window functions


def test_dedupe_keeps_latest_and_lists_duplicates():
    data = (
        ["email", "name", "modifiedon"],
        [
            ("a@contoso.com", "Ann", "2024-01-01"),
            ("A@CONTOSO.COM", "Ann S", "2024-03-01"),
            ("b@fabrikam.com", "Bob", "2023-01-01"),
            ("a@contoso.com", "Ann Smith", "2024-02-01"),
        ],
    )
    con = db(contacts=data)
    s = step(
        "d",
        {
            "type": "dedupe",
            "input": "contacts",
            "keys": ["email"],
            "order_by": ["modifiedon desc"],
            "ignore_case": True,
        },
    )
    assert run(con, s) == {"d": 2, "d__duplicates": 2}
    assert rows(con, "d") == [data[1][1], data[1][2]]
    assert rows(con, "d__duplicates") == [data[1][0], data[1][3]]
    con2 = db(contacts=data)
    run(con2, step("d", {"type": "dedupe", "input": "contacts", "keys": ["email"], "keep": "last"}))
    assert rows(con2, "d") == [data[1][1], data[1][2], data[1][3]]


def test_row_number_rank_running_total_lag_lead():
    data = (
        ["region", "rep", "amount"],
        [("N", "Ann", "10"), ("N", "Bob", 30), ("S", "Cy", 5), ("N", "Dee", 30), ("S", "Eve", 7)],
    )
    con = db(sales=data)
    s = step(
        "w",
        {
            "type": "row_number",
            "input": "sales",
            "partition_by": ["region"],
            "order_by": ["amount desc"],
            "columns": [
                {"name": "n", "function": "row_number"},
                {"name": "r", "function": "rank"},
                {"name": "dr", "function": "dense_rank"},
                {"name": "total", "function": "running_sum", "column": "amount"},
                {"name": "prev", "function": "lag", "column": "rep", "default": "-"},
                {"name": "next", "function": "lead", "column": "amount", "offset": 1},
            ],
        },
    )
    run(con, s)
    got = {r[1]: r[3:] for r in rows(con, "w")}
    assert got == {
        "Bob": (1, 1, 1, 30, "-", 30),
        "Dee": (2, 1, 1, 60, "Bob", "10"),
        "Ann": (3, 3, 2, 70, "Dee", None),
        "Eve": (1, 1, 1, 7, "-", 5),
        "Cy": (2, 2, 2, 12, "Eve", None),
    }
    assert [r[1] for r in rows(con, "w")] == ["Ann", "Bob", "Cy", "Dee", "Eve"]  # input order
    with pytest.raises(ValidationError, match="rank needs order_by"):
        step(
            "w",
            {"type": "row_number", "input": "s", "columns": [{"name": "r", "function": "rank"}]},
        )
    default = step("w2", {"type": "row_number", "input": "sales"})
    run(con, default)
    assert [r[-1] for r in rows(con, "w2")] == [1, 2, 3, 4, 5]


# Split and join rows


def test_split_rows_and_join_rows_round_trip():
    con = db(tags=(["id", "tags"], [(1, "red; green;;blue"), (2, None), (3, "solo")]))
    s = step("s", {"type": "split_rows", "input": "tags", "column": "tags"})
    assert sql_of(con, s) == (
        'CREATE TABLE "s" AS\nSELECT u."id",\n       j.value AS "tags",\n'
        '       j.key + 1 AS "_position"\nFROM "tags" u\n'
        "JOIN json_each(split_json(u.\"tags\", ';', 1, 1)) j\nORDER BY u.rowid, j.key;"
    )
    run(con, s)
    assert rows(con, "s") == [(1, "red", 1), (1, "green", 2), (1, "blue", 3), (3, "solo", 1)]
    keep = step(
        "k",
        {
            "type": "split_rows",
            "input": "tags",
            "column": "tags",
            "name": "tag",
            "keep_empty_rows": True,
            "position_column": None,
        },
    )
    run(con, keep)
    assert [r[2] for r in rows(con, "k")] == ["red", "green", "blue", None, "solo"]
    j = step(
        "j",
        {
            "type": "join_rows",
            "input": "s",
            "group_by": ["id"],
            "column": "tags",
            "separator": "|",
            "order_by": ["_position desc"],
        },
    )
    run(con, j)
    assert rows(con, "j") == [(1, "blue|green|red"), (3, "solo")]
    d = step(
        "d", {"type": "join_rows", "input": "s", "column": "id", "distinct": True, "name": "ids"}
    )
    run(con, d)
    assert rows(con, "d") == [("1, 3",)]


# JSON and XML


def test_json_extract_and_build():
    con = db(
        docs=(
            ["id", "payload"],
            [
                (
                    1,
                    '{"customer": {"name": "Contoso", "tags": ["a", "b"]}, '
                    '"lines": [{"sku": "X1"}], "vip": true}',
                ),
                (2, "not json"),
                (3, None),
            ],
        )
    )
    s = step(
        "e",
        {
            "type": "json_extract",
            "input": "docs",
            "column": "payload",
            "keep_source": False,
            "fields": {
                "name": "$.customer.name",
                "sku": "lines[0].sku",
                "tags": "$.customer.tags",
                "vip": "$.vip",
            },
        },
    )
    run(con, s)
    assert rows(con, "e") == [
        (1, "Contoso", "X1", '["a","b"]', 1),
        (2, None, None, None, None),
        (3, None, None, None, None),
    ]
    b = step(
        "b",
        {
            "type": "json_build",
            "input": "e",
            "name": "doc",
            "skip_nulls": True,
            "drop_columns": True,
            "fields": {"Name": "name", "Sku": "sku"},
        },
    )
    run(con, b)
    assert rows(con, "b") == [
        (1, '["a","b"]', 1, '{"Name": "Contoso", "Sku": "X1"}'),
        (2, None, None, "{}"),
        (3, None, None, "{}"),
    ]
    with pytest.raises(ValidationError, match="not a JSON path"):
        step("e", {"type": "json_extract", "input": "d", "column": "p", "fields": {"a": "$.["}})


def test_xml_extract_reads_paths_and_refuses_entities(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    evil = (
        f'<?xml version="1.0"?><!DOCTYPE o [<!ENTITY e SYSTEM "file://{secret.as_posix()}">]>'
        "<o><name>&e;</name></o>"
    )
    good = (
        '<order xmlns="urn:contoso" id="7"><customer><name>Contoso</name>'
        '<phone type="home">1</phone><phone type="work">2</phone></customer></order>'
    )
    con = db(docs=(["id", "xml"], [(1, good), (2, evil), (3, "<broken")]))
    s = step(
        "x",
        {
            "type": "xml_extract",
            "input": "docs",
            "column": "xml",
            "keep_source": False,
            "fields": {
                "name": "customer/name",
                "oid": "@id",
                "work": ".//phone[@type='work']",
                "first": "/order/customer/phone",
                "any": "//name",
            },
        },
    )
    run(con, s)
    assert rows(con, "x") == [
        (1, "Contoso", "7", "2", "1", "Contoso"),
        (2, None, None, None, None, None),
        (3, None, None, None, None, None),
    ]
    assert "TOP SECRET" not in str(rows(con, "x"))


# Audit columns


def test_audit_columns_from_run_info_and_file_column():
    con = db(files=(["_file", "v"], [("in/a.csv", 1)]))
    set_run_info(con, run_id=42, job="contoso-load", profile="uat")
    s = step(
        "a",
        {
            "type": "audit_columns",
            "input": "files",
            "columns": {
                "_run_id": "run_id",
                "_job": "job",
                "_profile": "profile",
                "_step": "step",
                "_source": "source_file",
                "_user": "user",
                "_started": "run_started",
            },
        },
    )
    run(con, s)
    row = rows(con, "a")[0]
    assert row[:7] == ("in/a.csv", 1, 42, "contoso-load", "uat", "a", "in/a.csv")
    assert row[7] and len(row[8]) == 19
    default = step("d", {"type": "audit_columns", "input": "files"})
    assert cols(con, "files") + ["_run_id", "_run_started", "_job", "_profile", "_user"] == [
        *cols(con, "files"),
        *default.transform.columns,
    ]


# Validation offline and the step model


def test_offline_check_knows_the_new_outputs(tmp_path):
    (tmp_path / "a.csv").write_text("id,name,city\n1,Contoso,York\n")
    (tmp_path / "b.csv").write_text("id,name,city\n1,Contoso,Leeds\n")
    job = Job.model_validate(
        {
            "job": "contoso-diff",
            "profile": "dev",
            "sources": {
                "a": {"type": "csv", "path": "a.csv"},
                "b": {"type": "csv", "path": "b.csv"},
            },
            "steps": [
                {
                    "name": "diff",
                    "transform": {
                        "type": "compare",
                        "input": "a",
                        "compare_to": "b",
                        "keys": ["id"],
                    },
                },
                {
                    "name": "ok",
                    "transform": {
                        "type": "validate",
                        "input": "diff.changed",
                        "rules": [{"column": "name", "rule": "required"}],
                    },
                },
                {
                    "name": "near",
                    "transform": {
                        "type": "fuzzy_lookup",
                        "input": "ok.valid",
                        "reference": "b",
                        "match": {"name": "name"},
                    },
                },
                {
                    "name": "bad",
                    "transform": {"type": "dedupe", "input": "near.unmatched", "keys": ["nope"]},
                },
            ],
            "destinations": [],
        }
    )
    findings, st = check_structure(job, base_dir=tmp_path)
    errors = [f"{x.where}: {x.message}" for x in findings if x.level == "error"]
    assert errors == ["step bad: key column 'nope' is not in 'near.unmatched'"]
    assert st.columns["diff__missing"] == ["id", "name", "city"]
    assert st.columns["near"] == ["id", "name", "city", "ref_id", "ref_name", "ref_city", "_score"]
    assert job.steps[0].outputs() == [
        "diff",
        *(f"diff__{o}" for o in ("new", "changed", "unchanged", "missing")),
    ]
