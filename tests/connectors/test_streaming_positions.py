"""Negative JSON indexes and XML positional predicates (`[n]`, `[last()]`, `[last()-k]`)
stream, with the same results as the whole-document readers."""

from __future__ import annotations

import json
import tracemalloc

import pytest

from d365tool.connectors import jsonfile, xmlfile
from d365tool.connectors.xmlfile import iter_xml, read_xml

DOC = json.dumps(
    {
        "skip": [1, [2, 3], {"x": "]"}],
        "data": {
            "items": [
                {"id": 1, "lines": [{"sku": "A"}, {"sku": "B"}, {"sku": "C"}]},
                {"id": 2, "lines": []},
                {"id": 3, "lines": {"sku": "D"}},
                [{"id": 40}, {"id": 41}],
                7,
                {"id": 5, "lines": [{"sku": "E"}]},
            ],
            "empty": [],
            "matrix": [[1, 2, 3], [4], [5, 6]],
        },
        "result": [{"rows": [{"a": 1}, {"a": 2}]}, {"rows": [{"a": 3}]}, {"rows": 4}],
    },
    indent=1,
)

JSON_PATHS = [
    "data.items[-1]",
    "data.items[-2]",
    "data.items[-3]",
    "data.items[-6]",
    "data.items[-7]",
    "data.items[-1].lines",
    "data.items[-6].lines[-1]",
    "data.items[-3][-1]",
    "data.items[*].lines[-1]",
    "data.items[*].lines[-2]",
    "data.empty[-1]",
    "data.matrix[-1]",
    "data.matrix[*][-1]",
    "data.matrix[-1][-2]",
    "result[-1].rows",
    "result[*].rows[-1]",
    "result[-2].rows[-1].a",
    "data[-1]",
    "skip[-1]",
]


def _no_whole_read(*a, **kw):
    raise AssertionError("the whole document was read")


@pytest.mark.parametrize("path", JSON_PATHS)
@pytest.mark.parametrize("chunk", [3, 11, 1 << 20])
def test_negative_json_index_streams_like_a_full_read(tmp_path, monkeypatch, path, chunk):
    p = tmp_path / "doc.json"
    p.write_text(DOC, encoding="utf-8")
    expected = jsonfile.read_json_records(p, records=path)
    monkeypatch.setattr(jsonfile, "READ_CHUNK", chunk)
    monkeypatch.setattr(jsonfile, "read_json_records", _no_whole_read)
    batches = list(jsonfile.iter_json_records(p, records=path, size=2))
    assert batches and all(len(b) <= 2 for b in batches)
    assert [r for b in batches for r in b] == expected


def _peak(fn) -> int:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_negative_json_index_keeps_only_the_last_elements(tmp_path):
    n = 60_000
    p = tmp_path / "big.json"
    with p.open("w", encoding="utf-8") as fh:
        fh.write('{"batches": [')
        fh.write(",".join(json.dumps([{"i": i, "pad": "x" * 30}]) for i in range(n)))
        fh.write("]}")
    got: list[dict] = []
    streamed = _peak(
        lambda: got.extend(
            r for b in jsonfile.iter_json_records(p, records="batches[-2]") for r in b
        )
    )
    whole = _peak(lambda: jsonfile.read_json_records(p, records="batches[-2]"))
    assert got == [{"i": n - 2, "pad": "x" * 30}]
    assert streamed < whole / 4, (streamed, whole)


XML = """<?xml version="1.0"?>
<root xmlns:c="urn:contoso">
  <item id="1" kind="a"><name>A</name></item>
  <note/>
  <item id="2"><name>B</name><item id="2.1"/><item id="2.2" kind="a"/></item>
  <grp id="g1"><item id="9" kind="a"/><item id="10"/><other/><item id="11" kind="a"/></grp>
  <c:item id="c1"/>
  <item id="3" kind="a"><name>C</name></item>
  <grp id="g2"><item id="12"/></grp>
  <c:item id="c2"/>
</root>
"""

XML_PATHS = [
    ("item[1]", None),
    ("item[2]", None),
    ("item[3]", None),
    ("item[4]", None),
    ("item[last()]", None),
    ("item[last()-1]", None),
    ("item[last()-2]", None),
    ("item[last()-5]", None),
    ("item[@kind='a'][1]", None),
    ("item[1][@kind='a']", None),
    ("item[@kind='a'][last()]", None),
    ("item[last()][name='C']", None),
    ("item[name][2]", None),
    ("//item[1]", None),
    ("//item[last()]", None),
    ("//item[last()-1]", None),
    (".//item[2]", None),
    ("grp/item[last()]", None),
    ("grp[2]/item[1]", None),
    ("grp[1]/item[last()-1]", None),
    ("grp[@id='g1']/item[2]", None),
    ("*[2]", None),
    ("*[last()]", None),
    ("/root/item[last()]", None),
    ("/root/grp[1]/item[3]", None),
    ("root/item[2]", None),
    ("c:item[last()]", {"c": "urn:contoso"}),
    ("{*}item[2]", None),
    ("item[1][last()]", None),
]


@pytest.mark.parametrize("path, namespaces", XML_PATHS)
@pytest.mark.parametrize("size", [1, 2, 100])
def test_xml_positions_stream_like_a_full_read(tmp_path, monkeypatch, path, namespaces, size):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    cols, rows = read_xml(p, records_path=path, namespaces=namespaces)
    monkeypatch.setattr(xmlfile, "read_xml", _no_whole_read)
    got: list[dict] = []
    for _, batch in iter_xml(p, records_path=path, namespaces=namespaces, size=size):
        assert len(batch) <= size
        got += batch
    assert [{c: r.get(c) for c in cols} for r in got] == rows


@pytest.mark.parametrize("path", ["item[0]", "item[last()-0]", "item[last() - 1]", "item[-1]"])
def test_positions_elementpath_refuses_are_left_to_the_whole_read(tmp_path, path):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    with pytest.raises(xmlfile.XmlFileError):
        read_xml(p, records_path=path)
    with pytest.raises(xmlfile.XmlFileError):
        list(iter_xml(p, records_path=path))


def test_last_on_an_inner_step_reads_the_whole_document(tmp_path):
    p = tmp_path / "a.xml"
    p.write_text(XML, encoding="utf-8")
    _, rows = read_xml(p, records_path="grp[last()]/item")
    assert [r["id"] for r in rows] == ["12"]
    assert [r for _, b in iter_xml(p, records_path="grp[last()]/item") for r in b] == rows


def test_large_xml_last_keeps_one_pending_record(tmp_path):
    n = 40_000
    p = tmp_path / "big.xml"
    with p.open("w", encoding="utf-8") as fh:
        fh.write("<export>")
        for i in range(n):
            fh.write(f'<rec n="{i}"><name>Contoso {i}</name><pad>{"x" * 40}</pad></rec>')
        fh.write("</export>")
    got: list[dict] = []

    def stream() -> None:
        for _, b in iter_xml(p, records_path="rec[last()]"):
            got.extend(b)

    streamed = _peak(stream)
    whole = _peak(lambda: read_xml(p, records_path="rec[last()]"))
    assert [r["n"] for r in got] == [str(n - 1)]
    assert streamed < whole / 4, (streamed, whole)
