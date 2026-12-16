"""Nested JSON (a `records` path) and XML with richer `records` paths are read
incrementally, with the same results as the whole-document readers."""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path

import pytest

from d365tool.connectors import jsonfile, xmlfile
from d365tool.connectors.xmlfile import iter_xml, read_xml
from d365tool.jobs.files import iter_file_source
from d365tool.jobs.models import JsonSource, XmlSource

NESTED = json.dumps(
    {
        "meta": {"note": 'skip "me" [not] {records}', "list": [[1, 2], {"x": "]"}], "n": 1.5e3},
        "data": {
            "items": [
                {"id": 1, "lines": [{"sku": "A"}, {"sku": "B"}]},
                {"id": 2, "lines": []},
                {"id": 3, "lines": {"sku": "C"}},
                {"id": 4},
                {"id": 5, "lines": None},
                7,
            ],
            "one": {"id": 9},
            "none": None,
            "matrix": [[1, 2], [3], []],
        },
        "result": [{"rows": [{"a": 'x\\"y'}, {"a": "é"}]}, {"rows": [{"a": 0}]}],
        "a": {"odd.key": [{"k": True}]},
    },
    indent=1,
)


@pytest.mark.parametrize(
    "path",
    [
        None,
        "data.items",
        "$.data.items",
        "data.items[*].lines",
        "data.items[*].id",
        "data.items[1]",
        "data.items[9]",
        "data.one",
        "data.none",
        "data.missing",
        "data.matrix",
        "data.matrix[*]",
        "$.result[0].rows",
        "result[*].rows",
        'a."odd.key"',
        "meta.note",
        "data.items[-1]",
    ],
)
@pytest.mark.parametrize("chunk", [3, 7, 1 << 20])
def test_nested_json_streams_like_a_full_read(tmp_path, monkeypatch, path, chunk):
    monkeypatch.setattr(jsonfile, "READ_CHUNK", chunk)
    p = tmp_path / "doc.json"
    p.write_text(NESTED, encoding="utf-8")
    batches = list(jsonfile.iter_json_records(p, records=path, size=2))
    assert batches and all(len(b) <= 2 for b in batches)
    assert [r for b in batches for r in b] == jsonfile.read_json_records(p, records=path)


@pytest.mark.parametrize(
    "text",
    ['{"data": {"items": [1 2]}}', '{"data": {"items": [1,', '{"data": 1} x', "", '{"a" 1}'],
)
def test_nested_json_errors(tmp_path, monkeypatch, text):
    monkeypatch.setattr(jsonfile, "READ_CHUNK", 4)
    p = tmp_path / "bad.json"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(jsonfile.JsonFileError, match="line 1"):
        list(jsonfile.iter_json_records(p, records="data.items"))


def test_error_line_numbers_count_skipped_text(tmp_path, monkeypatch):
    monkeypatch.setattr(jsonfile, "READ_CHUNK", 5)
    p = tmp_path / "bad.json"
    p.write_text('{"skip": [1,\n2,\n3],\n"data": [1,\n2 3]}', encoding="utf-8")
    with pytest.raises(jsonfile.JsonFileError, match="line 5"):
        list(jsonfile.iter_json_records(p, records="data"))


def _peak(fn) -> int:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_large_nested_json_is_read_in_batches(tmp_path):
    n = 120_000
    p = tmp_path / "big.json"
    with p.open("w", encoding="utf-8") as fh:
        fh.write('{"meta": {"skipped": [')
        fh.write(",".join(json.dumps({"pad": "x" * 40, "i": i}) for i in range(20_000)))
        fh.write(']}, "payload": {"records": [')
        fh.write(
            ",".join(
                json.dumps({"id": i, "name": f"Contoso {i}", "tags": ["a", "b"], "v": i / 3})
                for i in range(n)
            )
        )
        fh.write("]}}")
    sizes: list[int] = []
    src = JsonSource(type="json", path=str(p), records="payload.records")

    def stream() -> None:
        for b in iter_file_source(src, Path, tmp_path, size=5000):
            sizes.append(len(b.rows))

    streamed = _peak(stream)
    whole = _peak(lambda: jsonfile.read_json_records(p, records="payload.records"))
    assert sum(sizes) == n and max(sizes) == 5000
    assert streamed < whole / 4, (streamed, whole)


XML = """<?xml version="1.0"?>
<root xmlns:c="urn:contoso">
  <meta><item id="m"/></meta>
  <item id="1" kind="a"><name>A</name><tag>x</tag></item>
  <item id="2"><name>B</name><item id="2.1"><name>inner</name></item></item>
  <grp><item id="9" kind="a"><name>Z</name></item></grp>
  <c:item id="c1"><c:name>NS</c:name></c:item>
  <root><row id="r"/></root>
</root>
"""


@pytest.mark.parametrize(
    "path, namespaces",
    [
        ("//item", None),
        (".//item", None),
        ("item[@id='2']", None),
        ("item[@kind]", None),
        ("item[@id!='1']", None),
        ("//item[@kind='a']", None),
        ('/root/item[@kind="a"]', None),
        ("/other/item[@id]", None),
        ("item[name='A']", None),
        ("item[name]", None),
        ("item[.='B inner']", None),
        ("grp/item", None),
        ("root/item", None),
        ("root/row", None),
        ("*", None),
        ("*/item", None),
        ("c:item", {"c": "urn:contoso"}),
        ("{urn:contoso}item", None),
        ("{*}item", None),
        ("c:item[c:name='NS']", {"c": "urn:contoso"}),
        ("item[1]", None),
        ("item[last()]", None),
    ],
)
def test_xml_paths_stream_like_a_full_read(tmp_path, path, namespaces):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    cols, rows = read_xml(p, records_path=path, namespaces=namespaces)
    got: list[dict] = []
    for _, batch in iter_xml(p, records_path=path, namespaces=namespaces, size=1):
        got += batch
    assert [{c: r.get(c) for c in cols} for r in got] == rows


def test_xml_relative_path_starting_with_a_child_named_like_the_root(tmp_path):
    p = tmp_path / "a.xml"
    p.write_text("<rows><rows><row n='1'/></rows><row n='2'/></rows>", encoding="utf-8")
    for path in ("rows/row", "rows/row[@n]"):
        _, rows = read_xml(p, records_path=path)
        got = [r for _, b in iter_xml(p, records_path=path) for r in b]
        assert got == rows == [{"n": "1"}]


def test_unknown_prefix_is_an_error(tmp_path):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    with pytest.raises(xmlfile.XmlFileError, match="prefix"):
        list(iter_xml(p, records_path="x:item[@id]"))


def test_large_xml_with_a_predicate_path_streams(tmp_path):
    n = 40_000
    p = tmp_path / "big.xml"
    with p.open("w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0"?><export xmlns:c="urn:contoso"><c:batch>')
        for i in range(n):
            kind = "keep" if i % 2 == 0 else "drop"
            fh.write(
                f'<c:rec kind="{kind}"><c:id>{i}</c:id><c:name>Contoso {i}</c:name>'
                f"<c:addr><c:city>Town {i % 50}</c:city></c:addr></c:rec>"
            )
        fh.write("</c:batch></export>")
    src = XmlSource(
        type="xml",
        path=str(p),
        records="c:batch/c:rec[@kind='keep']",
        namespaces={"c": "urn:contoso"},
    )
    sizes: list[int] = []
    cols: list[str] = []

    def stream() -> None:
        for b in iter_file_source(src, Path, tmp_path, size=5000):
            cols[:] = b.columns
            sizes.append(len(b.rows))

    streamed = _peak(stream)
    whole = _peak(lambda: read_xml(p, records_path=src.records, namespaces=src.namespaces))
    assert sum(sizes) == n // 2 and max(sizes) == 5000
    assert cols == ["kind", "id", "name", "addr_city"]
    assert streamed < whole / 4, (streamed, whole)
