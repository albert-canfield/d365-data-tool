"""Batch readers and writers give the same results as the whole-file ones."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from d365tool.connectors import jsonfile, parquet, sqldb
from d365tool.connectors.xmlfile import iter_xml, read_xml, write_xml, write_xml_batches
from d365tool.jobs.files import (
    infer_kind,
    iter_file_source,
    write_csv,
    write_csv_batches,
    write_xlsx_batches,
)
from d365tool.jobs.models import CsvSource, JsonSource


def flat(batches):
    cols, rows = None, []
    for c, r in batches:
        cols = c
        rows += r
    return cols, rows


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        ' [ {"a": 1}, {"a": "x\\"y"}, 3, {"b": [1, {"c": null}]} ] ',
        '\n[\n{"a": 123456789},\n{"a": 2.5}\n]\n',
    ],
)
def test_json_array_streams_like_a_full_read(tmp_path, monkeypatch, text):
    monkeypatch.setattr(jsonfile, "READ_CHUNK", 5)
    p = tmp_path / "doc.json"
    p.write_text(text, encoding="utf-8")
    got = [r for b in jsonfile.iter_json_records(p, size=2) for r in b]
    assert got == jsonfile.read_json_records(p)


@pytest.mark.parametrize("text", ["[1 2]", "[1,", "[1] trailing"])
def test_json_array_errors(tmp_path, monkeypatch, text):
    monkeypatch.setattr(jsonfile, "READ_CHUNK", 3)
    p = tmp_path / "bad.json"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(jsonfile.JsonFileError, match="line 1"):
        list(jsonfile.iter_json_records(p))


def test_json_lines_in_batches(tmp_path):
    p = tmp_path / "rows.jsonl"
    p.write_text("\n".join(json.dumps({"id": i}) for i in range(5)) + "\n", encoding="utf-8")
    sizes = [len(b) for b in jsonfile.iter_json_records(p, size=2)]
    assert sizes == [2, 2, 1]


DOC = (
    '<?xml version="1.0"?><root><item id="1"><name>A</name><tag>x</tag><tag>y</tag></item>'
    '<other/><item id="2"><name>B</name><sub><v>3</v></sub></item><grp><item id="9"/></grp>'
    "</root>"
)


@pytest.mark.parametrize("path", [None, "item", "/root/item", "/root/grp/item", "//item", "/x/y"])
def test_xml_streams_like_a_full_read(tmp_path, path):
    p = tmp_path / "a.xml"
    p.write_text(DOC, encoding="utf-8")
    cols, rows = read_xml(p, records_path=path)
    got_cols, got = flat(iter_xml(p, records_path=path, size=1))
    assert [{c: r.get(c) for c in cols} for r in got] == rows
    assert set(got_cols) <= set(cols) or not rows


def test_xml_entities_refused_when_streaming(tmp_path):
    p = tmp_path / "e.xml"
    p.write_text('<!DOCTYPE r [<!ENTITY x "y">]><r><i>&x;</i></r>', encoding="utf-8")
    with pytest.raises(ValueError, match="entity declarations"):
        list(iter_xml(p))


def test_xml_writer_matches_the_tree_writer(tmp_path):
    rows = [[1, "a&b<"], [None, None], [2.0, "é"]]
    write_xml(tmp_path / "a.xml", ["id", "name"], rows, attributes=["id"])
    write_xml_batches(tmp_path / "b.xml", ["id", "name"], [rows[:1], rows[1:]], attributes=["id"])
    a = (tmp_path / "a.xml").read_text(encoding="utf-8")
    assert a == (tmp_path / "b.xml").read_text(encoding="utf-8")
    assert a.startswith("<?xml version='1.0' encoding='utf-8'?>\n<rows>\n  <row id=\"1\">")


def test_csv_batches_append_follows_the_header(tmp_path):
    p = tmp_path / "o.csv"
    write_csv(
        p, ["a", "b"], [[1, 2]], mode="overwrite", header=True, delimiter=",", encoding="utf-8"
    )
    write_csv_batches(
        p,
        ["b", "a", "c"],
        [[[4, 3, 9]], [[6, 5, 9]]],
        mode="append",
        header=True,
        delimiter=",",
        encoding="utf-8",
    )
    assert p.read_text(encoding="utf-8-sig").splitlines() == ["a,b", "1,2", "3,4", "5,6"]


def test_xlsx_batches_write_only(tmp_path):
    from openpyxl import load_workbook

    p = tmp_path / "o.xlsx"
    write_xlsx_batches(p, "Data", ["a"], [[[1], [2]], [[3]]], mode="overwrite", header=True)
    ws = load_workbook(p)["Data"]
    assert [c.value for c in ws["A"]] == ["a", 1, 2, 3]


@pytest.mark.skipif(not parquet.available(), reason="pyarrow not installed")
def test_parquet_batches_round_trip_and_append(tmp_path):
    p = tmp_path / "o.parquet"
    w = parquet.write_parquet_batches(
        p, ["id", "v"], lambda: [[[1, None]], [[2, 2.5]], []], mode="overwrite"
    )
    assert w == []
    parquet.write_parquet_batches(p, ["id", "x"], lambda: [[[3, "z"]]], mode="append")
    cols, rows = flat(parquet.iter_parquet(p, size=1))
    assert cols == ["id", "v", "x"]
    assert rows == [
        {"id": 1, "v": None, "x": None},
        {"id": 2, "v": 2.5, "x": None},
        {"id": 3, "v": None, "x": "z"},
    ]
    mixed = tmp_path / "m.parquet"
    w = parquet.write_parquet_batches(mixed, ["a"], lambda: [[[1]], [["t"]]], mode="overwrite")
    assert "mixed types" in w[0]
    assert flat(parquet.iter_parquet(mixed))[1] == [{"a": "1"}, {"a": "t"}]


def test_file_source_batches_and_start(tmp_path):
    (tmp_path / "a.csv").write_text("id\n1\n2\n3\n", encoding="utf-8")
    (tmp_path / "b.csv").write_text("ID,x\n4,y\n", encoding="utf-8")
    src = CsvSource(type="csv", files="*.csv")
    got = list(iter_file_source(src, lambda s: tmp_path / s, tmp_path, size=2))
    assert [(b.item, b.offset, len(b.rows)) for b in got] == [(0, 2, 2), (0, 3, 1), (1, 1, 1)]
    assert got[-1].columns == ["id", "x", "_file"]
    assert got[-1].rows == [{"id": "4", "x": "y", "_file": "b.csv"}]
    resumed = list(iter_file_source(src, lambda s: tmp_path / s, tmp_path, size=2, start=(0, 2)))
    assert [r["id"] for b in resumed for r in b.rows] == ["3", "4"]


def test_json_source_batches(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps([{"a": {"b": i}} for i in range(3)]))
    src = JsonSource(type="json", path="a.json")
    got = list(iter_file_source(src, lambda s: tmp_path / s, tmp_path, size=2))
    assert [b.rows for b in got] == [[{"a_b": 0}, {"a_b": 1}], [{"a_b": 2}]]


def test_infer_kind_over_batches():
    k = infer_kind(["1", "", None], None)
    assert k == "integer"
    assert infer_kind(["2.5"], k) == "real"
    assert infer_kind(["007"], k) is False
    assert infer_kind([None, " "], None) is None


class Cursor:
    def __init__(self, rows, log):
        self.rows, self.log = list(rows), log
        self.description = [("id",)]
        self.arraysize = 1

    def execute(self, sql, params=None):
        self.log.append(("execute", sql))

    def fetchmany(self, n):
        out, self.rows = self.rows[:n], self.rows[n:]
        self.log.append(("fetchmany", n))
        return out

    def close(self):
        pass


def test_db_query_streams_with_a_server_side_cursor(monkeypatch):
    log: list = []

    class Conn:
        def cursor(self, *args, **kw):
            log.append(("cursor", args, kw))
            return Cursor([(i,) for i in range(5)], log)

    monkeypatch.setattr(sqldb, "driver", lambda kind: SimpleNamespace(Error=RuntimeError))
    got = list(sqldb.iter_query(Conn(), "postgres", "SELECT id FROM t", [], size=2))
    assert [len(r) for _, r in got] == [2, 2, 1]
    assert log[0] == ("cursor", (), {"name": "d365tool_read"})
    assert ("fetchmany", 2) in log


def test_row_writer_one_transaction(monkeypatch):
    log: list = []

    class Cur:
        def execute(self, sql, params=None):
            log.append("execute")

        def executemany(self, sql, rows):
            log.append(len(rows))

        def close(self):
            pass

    class Conn:
        def cursor(self):
            return Cur()

        def commit(self):
            log.append("commit")

        def rollback(self):
            log.append("rollback")

    monkeypatch.setattr(sqldb, "driver", lambda kind: SimpleNamespace(Error=RuntimeError))
    n = sqldb.write_rows(
        Conn(),
        "postgres",
        table="t",
        columns=["id"],
        rows=iter([(i,) for i in range(5)]),
        mode="truncate_insert",
        keys=[],
        batch_size=2,
    )
    assert n == 5 and log == ["execute", 2, 2, 1, "commit"]
