"""The run page shows the profiles of a job's profile steps."""

from __future__ import annotations

import json

from test_runs_control import REPORT, job_run_with_report

PROFILE = {
    "table": "customers",
    "rows": 4,
    "columns": [
        {
            "column": "email",
            "inferred_type": "email",
            "null_pct": 25.0,
            "distinct": 3,
            "min": "ann@example.invalid",
            "max": "cy@example.invalid",
            "min_length": 18,
            "max_length": 19,
            "top_values": [{"value": "ann@example.invalid", "count": 1}],
            "patterns": [{"pattern": "aaa@aaaaaaa.aaaaaaa", "count": 3}],
        }
    ],
    "keys": [{"columns": ["number"], "strength": 1.0}],
    "dependencies": [{"determinant": "city", "dependent": "country", "strength": 1.0}],
}


def test_run_page_shows_profiles(client, tmp_path):
    rep = {**json.loads(json.dumps(REPORT)), "profiles": {"profiled": PROFILE}}
    rid = job_run_with_report(tmp_path, rep)
    t = client.get(f"/runs/{rid}?profile=dev").text
    assert "Profile: profiled" in t and "4 rows of customers" in t
    assert "<td>email</td><td>email</td>" in t and "aaa@aaaaaaa.aaaaaaa" in t
    assert "Candidate keys: <code>number</code>" in t
    assert "<code>city</code> &rarr; <code>country</code>" in t


def test_run_page_without_profiles(client, tmp_path):
    rid = job_run_with_report(tmp_path, REPORT)
    assert "Profile:" not in client.get(f"/runs/{rid}?profile=dev").text
