"""Data-quality steps: slowly changing dimension, profile, net changes, and the fuzzy
transforms' SSIS-style similarity and confidence columns."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from d365tool.jobs import fuzzy, profiling
from d365tool.jobs.models import Step
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step


def _con(tables: dict[str, tuple[list[str], list[tuple]]]):
    con = connect()
    for name, (cols, rows) in tables.items():
        con.execute(f'CREATE TABLE "{name}" ({", ".join(cols)})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(cols))})', rows)
    return con


def _run(con, step: dict) -> dict[str, int]:
    return execute_step(con, Step.model_validate(step), {}, base_dir=Path("."))


def _rows(con, table: str) -> list[tuple]:
    return [tuple(r) for r in con.execute(f'SELECT * FROM "{table}"')]


def _cols(con, table: str) -> list[str]:
    return [d[0] for d in con.execute(f'SELECT * FROM "{table}" LIMIT 0').description]


# Slowly changing dimension

INCOMING = (
    ["id", "name", "city", "dob"],
    [
        (1, "Ann", "Leeds", "1990-01-01"),
        (2, "Bob B", "York", "1980-02-02"),
        (3, "Cy", "Hull", "1970-03-03"),
        (4, "Di", "Bath", "1960-04-04"),
        (5, "Ed", "Ely", None),
        (6, "Fay", "Wells", "2000-06-06"),
    ],
)
DIMENSION = (
    ["sk", "id", "name", "city", "dob", "is_current", "valid_from", "valid_to"],
    [
        (10, 1, "Ann", "Leeds", "1990-01-01", 1, "2020-01-01", None),
        (11, 2, "Bob", "York", "1980-02-02", 1, "2020-01-01", None),
        (12, 3, "Cy", "Selby", "1970-03-03", 0, "2019-01-01", "2020-01-01"),
        (13, 3, "Cy", "York", "1970-03-03", 1, "2020-01-01", None),
        (14, 4, "Di", "Bath", "1961-04-04", 1, "2020-01-01", None),
        (15, 5, None, None, None, 1, "2020-01-01", None),
    ],
)


def _scd(**extra) -> dict:
    t = {
        "type": "scd",
        "input": "inc",
        "dimension": "dim",
        "keys": ["id"],
        "columns": {"name": "changing", "city": "historical", "dob": "fixed"},
        "current_column": "is_current",
        "start_column": "valid_from",
        "end_column": "valid_to",
        "effective_date": "'2024-06-01'",
        "surrogate_key": "sk",
        "fixed_change": "error",
        "inferred_member": True,
    }
    return {"name": "dimc", "transform": {**t, **extra}}


def test_scd_sorts_rows_into_outcomes():
    con = _con({"inc": INCOMING, "dim": DIMENSION})
    counts = _run(con, _scd())
    assert counts == {
        "dimc": 6,
        "dimc__new": 1,
        "dimc__type1": 1,
        "dimc__expire": 1,
        "dimc__type2": 1,
        "dimc__inferred": 1,
        "dimc__fixed": 1,
        "dimc__unchanged": 1,
    }
    assert [(r[0], r[4], r[5]) for r in _rows(con, "dimc")] == [
        (1, "unchanged", None),
        (2, "type1", "name"),
        (3, "type2", "city"),
        (4, "fixed", "dob"),
        (5, "inferred", "name, city"),
        (6, "new", None),
    ]
    assert _cols(con, "dimc__new") == [
        "id",
        "name",
        "city",
        "dob",
        "is_current",
        "valid_from",
        "valid_to",
    ]
    assert _rows(con, "dimc__new") == [(6, "Fay", "Wells", "2000-06-06", 1, "2024-06-01", None)]
    assert _rows(con, "dimc__type1") == [(2, "Bob B", "York", "1980-02-02", 11)]
    assert _rows(con, "dimc__expire") == [
        (13, 3, "Cy", "York", "1970-03-03", 0, "2020-01-01", "2024-06-01")
    ]
    assert _rows(con, "dimc__type2") == [(3, "Cy", "Hull", "1970-03-03", 1, "2024-06-01", None)]
    assert _rows(con, "dimc__inferred") == [(5, "Ed", "Ely", None, 15)]
    assert _rows(con, "dimc__fixed") == [(4, "Di", "Bath", "1960-04-04", "dob")]


def test_scd_fixed_change_fail_and_ignore():
    con = _con({"inc": INCOMING, "dim": DIMENSION})
    with pytest.raises(StepError, match="change a fixed attribute"):
        _run(con, _scd(fixed_change="fail"))
    counts = _run(con, _scd(fixed_change="ignore"))
    assert counts["dimc__fixed"] == 0 and counts["dimc__unchanged"] == 2


def test_scd_update_all_history_and_inferred_flag():
    inc = (["id", "name", "city"], [(3, "Cyd", "Hull"), (7, "Gus", "Ripon")])
    dim = (
        ["sk", "id", "name", "city", "valid_to", "stub"],
        [
            (13, 3, "Cy", "York", None, 0),
            (17, 7, "Gus", "Ripon", None, 1),
        ],
    )
    con = _con({"inc": inc, "dim": dim})
    counts = _run(
        con,
        {
            "name": "d",
            "transform": {
                "type": "scd",
                "input": "inc",
                "dimension": "dim",
                "keys": ["id"],
                "columns": {"name": "changing", "city": "historical"},
                "end_column": "valid_to",
                "surrogate_key": "sk",
                "update_all_history": True,
                "inferred_member": True,
                "inferred_column": "stub",
            },
        },
    )
    assert counts["d__type2"] == 1 and counts["d__type1"] == 1 and counts["d__inferred"] == 1
    assert _rows(con, "d__inferred") == [(7, "Gus", "Ripon", 17, 0)]
    assert _cols(con, "d__type2") == ["id", "name", "city", "valid_to"]


def test_scd_checks_unique_keys():
    inc = (["id", "name"], [(1, "A"), (1, "B")])
    dim = (["id", "name"], [(1, "A")])
    con = _con({"inc": inc, "dim": dim})
    step = {
        "name": "d",
        "transform": {
            "type": "scd",
            "input": "inc",
            "dimension": "dim",
            "keys": ["id"],
            "columns": {"name": "changing"},
        },
    }
    with pytest.raises(StepError, match="more than one input row"):
        _run(con, step)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"columns": {"city": "historical"}}, "need current_column or end_column"),
        ({"inferred_column": "stub"}, "needs inferred_member"),
        ({"columns": {"id": "changing"}}, "both a key and an attribute"),
        ({"keys": []}, "at least one business key"),
    ],
)
def test_scd_validation_messages(extra, message):
    t = {
        "type": "scd",
        "input": "inc",
        "dimension": "dim",
        "keys": ["id"],
        "columns": {"name": "changing"},
        **extra,
    }
    with pytest.raises(ValidationError, match=message):
        Step.model_validate({"name": "d", "transform": t})


# Profile


def test_shapes_and_patterns():
    assert profiling.shape("ann@example.invalid") == "email"
    assert profiling.shape("2024-01-31") == "date"
    assert profiling.shape("2024-01-31T10:00:00Z") == "datetime"
    assert profiling.shape("3F2504E0-4F89-11D3-9A0C-0305E82C3301") == "guid"
    assert profiling.shape("+44 20 7946 0000") == "phone"
    assert profiling.shape("SW1A 1AA") == "uk_postcode"
    assert profiling.shape(" 12 ") == "integer" and profiling.shape("1.5") == "decimal"
    assert profiling.shape("") is None and profiling.shape(None) is None
    assert profiling.pattern("SW1A 1AA") == "AA9A 9AA"
    assert profiling.inferred_type({"integer": 3, "decimal": 1}) == "decimal"
    assert profiling.inferred_type({"date": 3, "datetime": 1}) == "datetime"
    assert profiling.inferred_type({"date": 3, "text": 1}) == "text"


PEOPLE = (
    ["id", "email", "country", "city", "amount"],
    [
        (1, "ann@example.invalid", "UK", "Leeds", "10"),
        (2, "bob@example.invalid", "UK", "Leeds", "12.5"),
        (3, "cy@example.invalid", "FR", "Paris", "7"),
        (4, "", "FR", "Paris", None),
    ],
)


def test_profile_step_passes_rows_and_profiles_columns():
    con = _con({"people": PEOPLE})
    counts = _run(con, {"name": "p", "transform": {"type": "profile", "input": "people"}})
    assert counts["p"] == 4
    assert _rows(con, "p") == _rows(con, "people")
    prof = profiling.from_tables(con, "p", "people")
    cols = {c["column"]: c for c in prof["columns"]}
    assert cols["email"]["inferred_type"] == "email"
    assert (cols["email"]["empty"], cols["email"]["null_pct"]) == (1, 25.0)
    assert cols["amount"]["inferred_type"] == "decimal"
    assert (cols["amount"]["min"], cols["amount"]["max"]) == (7.0, 12.5)
    assert cols["country"]["top_values"] == [
        {"value": "FR", "count": 2},
        {"value": "UK", "count": 2},
    ]
    assert cols["email"]["patterns"][0]["pattern"] == "aaa@aaaaaaa.aaaaaaa"
    assert cols["id"]["key_strength"] == 1.0
    assert prof["keys"] == [{"columns": ["id"], "strength": 1.0}]
    deps = {(d["determinant"], d["dependent"]) for d in prof["dependencies"]}
    assert ("city", "country") in deps and ("country", "city") in deps


def test_profile_finds_key_pairs_when_no_single_key():
    rows = [(a, b, f"x{a}") for a in (1, 2) for b in ("p", "q")]
    con = _con({"t": (["a", "b", "c"], rows)})
    _run(con, {"name": "p", "transform": {"type": "profile", "input": "t", "dependencies": False}})
    prof = profiling.from_tables(con, "p")
    assert {"columns": ["c", "b"], "strength": 1.0} not in prof["keys"]
    assert any(set(k["columns"]) == {"a", "b"} for k in prof["keys"])
    assert prof["dependencies"] == []


def test_profile_columns_option_and_file(tmp_path):
    con = _con({"people": PEOPLE})
    _run(
        con,
        {"name": "p", "transform": {"type": "profile", "input": "people", "columns": ["CITY"]}},
    )
    prof = profiling.from_tables(con, "p", "people")
    assert [c["column"] for c in prof["columns"]] == ["city"]
    profiling.write_profile(prof, tmp_path / "p.json")
    profiling.write_profile(prof, tmp_path / "p.csv")
    assert json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["rows"] == 4
    head = (tmp_path / "p.csv").read_text(encoding="utf-8").splitlines()[0]
    assert head.startswith("column,position,inferred_type,rows")


# Net changes


def _snapshot(con, step: str) -> None:
    con.execute(f'DELETE FROM "_d365snap_{step}"')
    con.execute(f'INSERT INTO "_d365snap_{step}" SELECT _key, _vals, _hash FROM "{step}__snapshot"')


def test_net_changes_between_runs():
    con = _con(
        {"src": (["sku", "name", "price"], [("A1", "Pen", 1), ("B2", "Ink", 5), ("C3", "Pad", 3)])}
    )
    step = {"name": "nc", "transform": {"type": "net_changes", "input": "src", "keys": ["sku"]}}
    first = _run(con, step)
    assert first["nc__inserted"] == 3 and first["nc__deleted"] == 0
    _snapshot(con, "nc")
    con.execute("UPDATE src SET price = '5.00' WHERE sku = 'B2'")
    con.execute("UPDATE src SET name = 'Pencil' WHERE sku = 'A1'")
    con.execute("DELETE FROM src WHERE sku = 'C3'")
    con.execute("INSERT INTO src VALUES ('D4', 'Tape', 2)")
    second = _run(con, step)
    assert (second["nc__inserted"], second["nc__updated"], second["nc__deleted"]) == (1, 1, 1)
    assert second["nc__unchanged"] == 1
    assert _rows(con, "nc__updated") == [("A1", "Pencil", 1)]
    assert _rows(con, "nc__deleted") == [("C3",)]
    assert [r[-1] for r in _rows(con, "nc")] == ["update", "unchanged", "insert", "delete"]


def test_net_changes_partial_extract_keeps_missing_rows():
    con = _con({"src": (["id", "v"], [(1, "a"), (2, "b")])})
    step = {
        "name": "nc",
        "transform": {
            "type": "net_changes",
            "input": "src",
            "keys": ["id"],
            "detect_deletes": False,
        },
    }
    _run(con, step)
    _snapshot(con, "nc")
    con.execute("DELETE FROM src WHERE id = 2")
    counts = _run(con, step)
    assert counts["nc__deleted"] == 0 and counts["nc__snapshot"] == 2


def test_net_changes_needs_unique_non_empty_keys():
    con = _con({"src": (["id", "v"], [(1, "a"), (1, "b")])})
    step = {"name": "nc", "transform": {"type": "net_changes", "input": "src", "keys": ["id"]}}
    with pytest.raises(StepError, match="unique keys"):
        _run(con, step)
    con.execute("DELETE FROM src")
    con.execute("INSERT INTO src VALUES (NULL, 'x')")
    with pytest.raises(StepError, match="empty key"):
        _run(con, step)


# Fuzzy similarity and confidence


def test_confidence_shares_between_close_candidates():
    assert fuzzy.confidence([0.9], 0) == pytest.approx(0.9)
    assert fuzzy.confidence([0.9, 0.9], 0) == pytest.approx(0.45)


def test_fuzzy_lookup_adds_confidence_and_column_similarity():
    con = _con(
        {
            "leads": (["company", "city"], [("Contoso Ltd", "Leeds"), ("Fabrikam", "York")]),
            "accounts": (
                ["accountid", "name", "city"],
                [
                    ("a1", "Contoso", "Leeds"),
                    ("a2", "Fabrikam Inc", "Hull"),
                    ("a3", "Fabrikam", "Hull"),
                ],
            ),
        }
    )
    _run(
        con,
        {
            "name": "m",
            "transform": {
                "type": "fuzzy_lookup",
                "input": "leads",
                "reference": "accounts",
                "match": {"company": "name", "city": "city"},
                "columns": {"accountid": "accountid"},
                "threshold": 0.4,
                "score_column": "_Similarity",
                "confidence_column": "_Confidence",
                "similarity_prefix": "_Similarity_",
            },
        },
    )
    assert _cols(con, "m")[-4:] == [
        "_Similarity",
        "_Confidence",
        "_Similarity_company",
        "_Similarity_city",
    ]
    rows = {r[0]: r for r in _rows(con, "m")}
    assert rows["Contoso Ltd"][2:] == ("a1", 1.0, 1.0, 1.0, 1.0)
    fab = rows["Fabrikam"]
    assert fab[2] == "a2" and fab[5] == 1.0 and fab[6] < 1.0
    assert fab[4] < fab[3]  # two equally close accounts: less sure than similar


def test_fuzzy_group_adds_column_similarity():
    con = _con({"c": (["name", "city"], [("Ann Smith", "Leeds"), ("Ann Smyth", "Leeds")])})
    _run(
        con,
        {
            "name": "g",
            "transform": {
                "type": "fuzzy_group",
                "input": "c",
                "columns": ["name", "city"],
                "threshold": 0.7,
                "row_column": "_key_in",
                "group_column": "_key_out",
                "similarity_prefix": "_Similarity_",
            },
        },
    )
    rows = _rows(con, "g")
    assert _cols(con, "g")[-2:] == ["_Similarity_name", "_Similarity_city"]
    assert rows[0][-2:] == (1.0, 1.0)
    assert rows[1][-1] == 1.0 and 0.7 < rows[1][-2] < 1.0
