"""Fuzzy matching: similarity measures, normalisation, the candidate index, and the
fuzzy_lookup / fuzzy_group transforms (with a slow 50k x 50k volume test)."""

from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from d365tool.jobs.fuzzy import (
    Normalize,
    Text,
    group,
    jaro_winkler,
    lcs_length,
    lookup,
    normalize,
    ratio,
    similarity,
    token_set_ratio,
)
from d365tool.jobs.models import Step
from d365tool.jobs.sqlfuncs import connect
from d365tool.jobs.steps import StepError, execute_step

OPTS = Normalize()


def _lcs_dp(a: str, b: str) -> int:
    m = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            m[i + 1][j + 1] = m[i][j] + 1 if x == y else max(m[i][j + 1], m[i + 1][j])
    return m[-1][-1]


def test_bit_parallel_lcs_matches_dynamic_programming():
    rnd = random.Random(3)
    for _ in range(500):
        a = "".join(rnd.choice("abcd ") for _ in range(rnd.randint(0, 40)))
        b = "".join(rnd.choice("abcd ") for _ in range(rnd.randint(0, 40)))
        assert lcs_length(a, b) == _lcs_dp(a, b), (a, b)
    assert lcs_length("x" * 200, "x" * 150) == 150  # longer than a machine word


def test_similarity_measures():
    assert ratio("contoso", "contoso") == 1.0
    assert ratio("", "") == 1.0
    assert round(ratio("fabrikam", "fabrikm"), 3) == 0.933
    assert round(jaro_winkler("martha", "marhta"), 3) == 0.961
    assert round(jaro_winkler("dixon", "dicksonx"), 3) == 0.813
    assert jaro_winkler("abc", "") == 0.0
    assert token_set_ratio(frozenset({"contoso"}), frozenset({"contoso", "pharma"})) == 1.0
    a, b = Text.of("contoso pharma"), Text.of("pharma contoso")
    assert similarity(a, b, "token_sort") == 1.0
    assert similarity(a, b, "jaro_winkler") < 1.0
    # combined: an extra word costs something, a typo costs a little
    c = similarity(Text.of("contoso"), Text.of("contoso pharmaceuticals"), "combined")
    t = similarity(Text.of("fabrikam logistics"), Text.of("fabrikma logistics"), "combined")
    assert c < 0.8 < t


def test_normalisation():
    assert normalize("The Contoso Trading Co. Ltd.", OPTS) == "contoso trading"
    assert normalize("Fabrikam & Sons GmbH", OPTS) == "fabrikam and sons"
    assert normalize("Crème  Brûlée, Inc", OPTS) == "creme brulee"
    assert normalize("Ltd", OPTS) == "ltd"  # a name that is only a suffix stays
    assert normalize("Contoso Ltd", Normalize(remove_suffixes=False)) == "contoso ltd"
    assert normalize("Contoso Holdings", Normalize(stopwords=frozenset({"holdings"}))) == "contoso"
    assert normalize(None, OPTS) == ""
    assert normalize(12.0, OPTS) == "12"


def test_lookup_finds_typos_and_blocks():
    refs = [
        (("Contoso Ltd",), ("AB1",)),
        (("Fabrikam Logistics Limited",), ("CD2",)),
        (("Northwind Traders",), ("AB1",)),
        (("Contoso Pharmaceuticals",), ("AB1",)),
    ]
    inputs = [
        (("CONTOSO LIMITED",), ("ab1",)),
        (("Fabrikma Logistcs",), ("CD2",)),
        (("Fabrikam Logistics",), ("ZZ9",)),  # wrong block
        (("Tailspin Toys",), ("AB1",)),
    ]
    got = lookup(inputs, refs, opts=OPTS, weights=[1.0], threshold=0.8, top=2)
    assert [[i for _, i in hits] for hits in got] == [[0], [1], [], []]
    assert got[0][0][0] == 1.0


def test_lookup_scales_with_an_index(monkeypatch):
    rnd = random.Random(11)
    words = [
        "".join(rnd.choice("bcdfgklmnprstvz") + rnd.choice("aeiou") for _ in range(3))
        for _ in range(3000)
    ]
    refs = [((f"{w} Holdings",), ()) for w in words]
    inputs = [((f"{w[:2]}{w[3]}{w[2]}{w[4:]} holdings",), ()) for w in words[:200]]  # a swap
    got = lookup(inputs, refs, opts=OPTS, weights=[1.0], threshold=0.75)
    found = sum(1 for k, hits in enumerate(got) if hits and hits[0][1] == k)
    assert found >= 190


def test_group_compares_with_canonical_rows_only():
    rows = [(("Ann Smith",), ()), (("Ann Smyth",), ()), (("Anne Smythe",), ()), (("Bob",), ())]
    out = group(rows, opts=OPTS, weights=[1.0], threshold=0.85)
    # 'Anne Smythe' is 0.9 like 'Ann Smyth' but only 0.8 like the canonical 'Ann Smith':
    # it starts a group instead of chaining onto the first one.
    assert [(lead, round(s, 4)) for lead, s in out] == [(0, 1.0), (0, 0.8889), (2, 1.0), (3, 1.0)]


# The transforms


def db(**tables: tuple[list[str], list[tuple]]) -> Any:
    con = connect()
    for name, (cols, rows) in tables.items():
        quoted = ", ".join('"' + c + '"' for c in cols)
        con.execute(f'CREATE TABLE "{name}" ({quoted})')
        con.executemany(f'INSERT INTO "{name}" VALUES ({", ".join("?" * len(cols))})', rows)
    return con


def run(con, name: str, t: dict[str, Any]) -> dict[str, int]:
    return execute_step(
        con, Step.model_validate({"name": name, "transform": t}), {}, base_dir=Path.cwd()
    )


def rows(con, table: str) -> list[tuple]:
    return con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()


ACCOUNTS = (
    ["accountid", "name", "postcode"],
    [
        ("a1", "Contoso Ltd", "AB1 2CD"),
        ("a2", "Fabrikam Limited", "EF3 4GH"),
        ("a3", "Northwind Traders", "AB1 2CD"),
        ("a4", "Contoso Pharmaceuticals", "AB1 2CD"),
    ],
)
LEADS = (
    ["company", "pc"],
    [("CONTOSO limited", "ab1 2cd"), ("Fabrikm", "EF3 4GH"), ("Tailspin", "AB1 2CD")],
)


def test_fuzzy_lookup_transform_outputs():
    con = db(accounts=ACCOUNTS, leads=LEADS)
    t = {
        "type": "fuzzy_lookup",
        "input": "leads",
        "reference": "accounts",
        "match": {"company": "name"},
        "block": {"pc": "postcode"},
        "columns": {"accountid": "accountid", "matched_name": "name"},
    }
    assert run(con, "m", t) == {"m": 3, "m__matched": 2, "m__unmatched": 1}
    assert rows(con, "m") == [
        ("CONTOSO limited", "ab1 2cd", "a1", "Contoso Ltd", 1.0),
        ("Fabrikm", "EF3 4GH", "a2", "Fabrikam Limited", 0.9333),
        ("Tailspin", "AB1 2CD", None, None, None),
    ]
    assert rows(con, "m__unmatched") == [("Tailspin", "AB1 2CD")]
    assert con.execute("SELECT name FROM sqlite_temp_master").fetchall() == []


def test_fuzzy_lookup_top_n_default_columns_and_errors():
    con = db(accounts=ACCOUNTS, leads=LEADS)
    run(
        con,
        "m",
        {
            "type": "fuzzy_lookup",
            "input": "leads",
            "reference": "accounts",
            "match": {"company": "name"},
            "top": 2,
            "threshold": 0.5,
        },
    )
    cols = [c[0] for c in con.execute('SELECT * FROM "m" LIMIT 0').description]
    assert cols == ["company", "pc", "ref_accountid", "ref_name", "ref_postcode", "_score", "_rank"]
    first = [r for r in rows(con, "m") if r[0] == "CONTOSO limited"]
    assert [(r[2], r[6]) for r in first] == [("a1", 1), ("a4", 2)]
    with pytest.raises(StepError, match="match column 'nope' is not in 'leads'"):
        run(
            con,
            "x",
            {
                "type": "fuzzy_lookup",
                "input": "leads",
                "reference": "accounts",
                "match": {"nope": "name"},
            },
        )
    with pytest.raises(StepError, match="weight for 'pc': not a compared column"):
        run(
            con,
            "x",
            {
                "type": "fuzzy_lookup",
                "input": "leads",
                "reference": "accounts",
                "match": {"company": "name"},
                "weights": {"pc": 2},
            },
        )
    with pytest.raises(ValidationError):
        Step.model_validate(
            {
                "name": "x",
                "transform": {
                    "type": "fuzzy_lookup",
                    "input": "a",
                    "reference": "b",
                    "match": {"a": "b"},
                    "threshold": 2,
                },
            }
        )


def test_fuzzy_group_transform():
    people = (
        ["id", "fullname", "postcode", "modifiedon"],
        [
            (1, "Ann Smith", "AB1", "2024-01-01"),
            (2, "ann smith.", "AB1", "2024-05-01"),
            (3, "Bob Jones", "CD2", "2024-01-01"),
            (4, "Ann Smith", "ZZ9", "2024-02-01"),
            (5, "Anne Smith", "AB1", "2023-01-01"),
        ],
    )
    con = db(people=people)
    run(
        con,
        "g",
        {
            "type": "fuzzy_group",
            "input": "people",
            "columns": ["fullname"],
            "block": ["postcode"],
            "order_by": ["modifiedon desc"],
            "row_column": "_row",
            "clean_suffix": "_clean",
        },
    )
    got = [(r[0], r[4], r[5], r[6], r[8], r[9]) for r in rows(con, "g")]
    assert got == [
        (1, 2, 3, 0, 1, "ann smith."),
        (2, 2, 3, 1, 2, "ann smith."),
        (3, 3, 1, 1, 3, "Bob Jones"),
        (4, 4, 1, 1, 4, "Ann Smith"),  # another postcode: its own group
        (5, 2, 3, 0, 5, "ann smith."),
    ]


@pytest.mark.slow
def test_fuzzy_lookup_50k_by_50k_synthetic():
    """50,000 inputs against 50,000 reference names (90% noisy copies: typos, case, suffix
    changes; 10% new names) in reasonable time, with most copies found."""
    rnd = random.Random(7)
    syl = "ka ri to mo na ve li sa du ro pe fi ga lo ne ta bi su ma co de ra ze vi".split()
    ind = "Logistics Foods Software Consulting Partners Holdings Services Engineering".split()

    def word() -> str:
        return "".join(rnd.choice(syl) for _ in range(rnd.randint(2, 4))).capitalize()

    def name() -> str:
        parts = [word()] + ([word()] if rnd.random() < 0.4 else []) + [rnd.choice(ind)]
        return " ".join(parts + [rnd.choice(["Ltd", "Limited", "Inc", ""])]).strip()

    def typo(s: str) -> str:
        i = rnd.randrange(len(s))
        return s[:i] + s[i + 1 :] if rnd.random() < 0.5 else s[:i] + rnd.choice("aeiou") + s[i:]

    n = 50_000
    refs = [name() for _ in range(n)]
    inputs, truth = [], []
    for _ in range(n):
        if rnd.random() < 0.9:
            i = rnd.randrange(n)
            s = typo(refs[i]) if rnd.random() < 0.6 else refs[i]
            inputs.append(s.upper() if rnd.random() < 0.3 else s)
            truth.append(i)
        else:
            inputs.append(name())
            truth.append(None)
    con = db(refs=(["id", "name"], list(enumerate(refs))), ins=(["name"], [(s,) for s in inputs]))
    start = time.perf_counter()
    counts = run(
        con,
        "m",
        {"type": "fuzzy_lookup", "input": "ins", "reference": "refs", "match": {"name": "name"}},
    )
    elapsed = time.perf_counter() - start
    got = {r[0]: r[1] for r in con.execute('SELECT rowid, ref_id FROM "m"')}
    norm = [normalize(r, OPTS) for r in refs]
    ok = sum(
        1
        for k, want in enumerate(truth)
        if want is not None and got.get(k + 1) is not None and norm[got[k + 1]] == norm[want]
    )
    total = sum(1 for w in truth if w is not None)
    assert counts["m"] == n
    assert ok / total > 0.85
    assert elapsed < 180, f"took {elapsed:.0f}s"
