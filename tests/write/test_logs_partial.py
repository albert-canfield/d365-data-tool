"""A run killed mid-write leaves a half line at the end of its operation and rejected-row
logs; the resumed run cuts it off before appending."""

from __future__ import annotations

import csv

from d365tool.write.logs import RunLogs, trim_partial_line


def test_resumed_logs_start_on_a_new_line(tmp_path):
    logs = RunLogs(tmp_path, 1, "dev", "contact", ["name"])
    logs.op("create", "k1", "id1", "created", 204, 0, 5, "")
    logs.rejected({"name": "Ann"}, "E1", "bad")
    logs.close()
    for name in ("operations.csv", "rejected.csv"):
        with (tmp_path / name).open("a", encoding="utf-8", newline="") as fh:
            fh.write('2026-01-01T00:00:00Z,1,dev,contact,create,"k2')  # killed here

    logs = RunLogs(tmp_path, 1, "dev", "contact", ["name"])
    logs.op("create", "k3", "id3", "created", 204, 0, 5, "")
    logs.rejected({"name": "Cy"}, "E2", "worse")
    logs.close()
    with (tmp_path / "operations.csv").open(encoding="utf-8", newline="") as fh:
        ops = list(csv.DictReader(fh))
    assert [r["match_key"] for r in ops] == ["k1", "k3"]
    with (tmp_path / "rejected.csv").open(encoding="utf-8", newline="") as fh:
        rej = list(csv.DictReader(fh))
    assert [r["name"] for r in rej] == ["Ann", "Cy"]


def test_trim_partial_line_edge_cases(tmp_path):
    p = tmp_path / "x.csv"
    trim_partial_line(p)  # missing: nothing to do
    p.write_bytes(b"")
    trim_partial_line(p)
    assert p.read_bytes() == b""
    p.write_bytes(b"a,b\n1,2\n")
    trim_partial_line(p)
    assert p.read_bytes() == b"a,b\n1,2\n"
    p.write_bytes(b"a,b\n" + b"x" * 200_000)
    trim_partial_line(p, chunk=1000)
    assert p.read_bytes() == b"a,b\n"
    p.write_bytes(b"half a header")
    trim_partial_line(p)
    assert p.read_bytes() == b""
