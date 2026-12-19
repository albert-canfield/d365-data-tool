"""The review workbook's Read me sheet: what the run was, what the job does, and every
exception and edge case, in plain language; first in the job and flow workbooks and in
the app's preview."""

from __future__ import annotations

import json

import pytest
from openpyxl import load_workbook
from pydantic import ValidationError

from d365tool.jobs.models import Job, lists_exceptions
from d365tool.jobs.readme import kind_text
from d365tool.jobs.review import (
    PREVIEW_FILE,
    preview_view,
    run_of,
    write_flow_review,
    write_job_review,
)

NOTES = ["Prices are rounded half up to 2 decimals", "Discontinued items are left out"]


def change_file(tmp_path):
    p = tmp_path / "price-update - product (dry run).csv"
    p.write_text(
        "action,productnumber,price (was),price,changed,note\n"
        "update,P-1,10.00,10.50,price,\n"
        "update,P-2,8.00,8.00,,unchanged\n",
        encoding="utf-8",
    )
    rej = tmp_path / "price-update - product (dry run) - rejected.csv"
    rej.write_text("action,row,code,reason,price\nupdate,3,BAD,not a number,abc\n", "utf-8")
    return p, rej


def dry_report(tmp_path) -> dict:
    changes, rejected = change_file(tmp_path)
    return {
        "run_id": 41,
        "job": "price-update",
        "profile": "uat",
        "environment_url": "https://org.example.com",
        "dry_run": True,
        "started_at": 1_700_000_000.0,
        "description": "Raises list prices by the supplier's rate.",
        "review_notes": NOTES,
        "checks": [
            {
                "node": "source:prices",
                "table": "prices",
                "check": "price_present",
                "type": "not_null",
                "severity": "warn",
                "passed": False,
                "failing": 3,
                "message": "3 rows have an empty price",
            },
            {
                "node": "job",
                "table": "prices",
                "check": "unique(item)",
                "type": "unique",
                "severity": "error",
                "passed": True,
            },
        ],
        "row_usage": {
            "frozen_items": {"read": 12, "reached": 0, "unused": 12, "flagged": True},
            "prices": {"read": 5, "reached": 5, "unused": 0},
        },
        "destinations": [
            {
                "label": "products",
                "target": "product",
                "action": "update",
                "change_file": str(changes),
                "change_rows": 2,
                "rejected_file": str(rejected),
                "rejected_rows": 1,
                "change_keys": ["productnumber"],
                "counts": {"update": 2},
                "compared": True,
                "changed_rows": 1,
                "unchanged_rows": 1,
                "held_by_guard": 2,
                "guards": [
                    {
                        "guard": "max_rise",
                        "field": "price",
                        "rule": "max_change_pct 10",
                        "on_fail": "review",
                        "checked": 4,
                        "passed": 2,
                        "failed": 2,
                        "held": 2,
                        "clamped": 0,
                        "examples": ["P-9: 5.00 -> 9.00 (+80%)"],
                    }
                ],
            },
            {
                "label": "decreases",
                "target": "out/decreases.csv",
                "type": "csv",
                "description": "Price decreases for follow-up",
                "exception_list": True,
                "counts": {"write": 4},
                "dry_run_copy": "out/decreases (dry run).csv",
                "real_path": "out/decreases.csv",
            },
        ],
    }


def sheet_rows(path, name="Read me"):
    return [
        [v for v in r if v is not None]
        for r in load_workbook(path)[name].iter_rows(values_only=True)
    ]


def text_of(rows) -> str:
    return "\n".join(" | ".join(str(v) for v in r) for r in rows)


def row_of(rows, kind, where_part):
    hits = [r for r in rows if r and r[0] == kind and where_part in str(r[1])]
    assert hits, f"no {kind} row for {where_part}"
    return hits[0]


def test_the_read_me_comes_first_and_explains_a_dry_run(tmp_path):
    out = tmp_path / "review.xlsx"
    write_job_review(dry_report(tmp_path), out)
    wb = load_workbook(out)
    assert wb.sheetnames == ["Read me", "Summary", "product", "Guards", "Rejected"]

    rows = sheet_rows(out)
    text = text_of(rows)
    assert rows[0] == ["Read me"]
    facts = {r[0]: r[1] for r in rows[1:5]}
    assert facts["This run"].startswith("Dry run: nothing was written anywhere.")
    assert facts["Environment"] == "https://org.example.com (profile uat)"
    assert facts["Job"] == "price-update"
    assert facts["Run"].startswith("41, started ")

    # What the job does: its description and every review note.
    assert ["What the job does"] in rows
    assert ["What it does", "Raises list prices by the supplier's rate."] in rows
    for n in NOTES:
        assert ["Review note", n] in rows

    # Exceptions and edge cases.
    assert ["Exceptions and edge cases"] in rows
    assert "6 items below need a look before a real run." in text
    head = ["Kind", "Where", "Severity / on fail", "Result", "Rows", "What it means"]
    assert head in rows

    failed = row_of(rows, "Check", "price_present")
    assert failed[2:5] == ["warn", "FAILED", 3]
    assert "3 rows have an empty price" in failed[5] and "A warning only" in failed[5]
    passed = row_of(rows, "Check", "unique(item)")
    assert passed[2:4] == ["error", "passed"] and "nothing to do" in passed[-1]

    guard = row_of(rows, "Guard", "products: max_rise (price)")
    assert guard[2:5] == ["review", "2 failed", 2]
    assert "max_change_pct 10" in guard[5] and "2 held back" in guard[5]
    assert "P-9: 5.00 -> 9.00" in guard[5]

    assert row_of(rows, "Rejected rows", "products")[2:4] == ["not sent", 1]
    assert row_of(rows, "Held by guards", "products")[2:4] == ["not written", 2]
    unused = row_of(rows, "Rows not used", "frozen_items")
    assert unused[2:4] == ["flagged", 12] and "0 of 12 rows read" in unused[4]
    assert not [r for r in rows if r and r[0] == "Rows not used" and r[1] == "prices"]

    exc = row_of(rows, "Exception list", "decreases")
    assert exc[2:4] == ["4 rows", 4]
    assert "Price decreases for follow-up." in exc[4]
    assert (
        "out/decreases (dry run).csv" in exc[4] and "a real run writes out/decreases.csv" in exc[4]
    )

    # How to read the sheets.
    assert ["How to read the sheets"] in rows
    how = {r[0]: r[1] for r in rows if len(r) == 2}
    assert (
        "(was)" in how["product"] and "(will be)" in how["product"] and "shaded" in how["product"]
    )
    assert "Guards" in how and "Rejected" in how and "Summary" in how


def test_the_preview_keeps_the_read_me(tmp_path):
    out = tmp_path / "review.xlsx"
    write_job_review(dry_report(tmp_path), out)
    data = json.loads((tmp_path / PREVIEW_FILE).read_text("utf-8"))
    rm = preview_view(data)["readme"]
    assert rm["kind"].startswith("Dry run: nothing was written")
    assert ["Review note", NOTES[0]] in rm["about"]
    assert rm["exceptions"]["attention"] == 6
    kinds = [r[0] for r in rm["exceptions"]["rows"]]
    assert kinds.count("Check") == 2 and "Guard" in kinds and "Exception list" in kinds


def test_nothing_to_look_at_says_so(tmp_path):
    rep = {"run_id": 3, "job": "quiet", "dry_run": True, "destinations": []}
    write_job_review(rep, tmp_path / "r.xlsx")
    text = text_of(sheet_rows(tmp_path / "r.xlsx"))
    assert "Nothing needs attention" in text
    assert "The job has no description or review_notes" in text


def test_kind_of_run():
    base = {"run_id": 5, "job": "j", "destinations": []}
    assert kind_text(run_of({**base, "dry_run": True, "dry_reason": "read_only"})).startswith(
        "Dry run (the environment is read-only): nothing was written"
    )
    assert kind_text(run_of({**base, "dry_run": False, "local_only": True})).startswith(
        "Local files only: nothing was written to the environment"
    )
    real = kind_text(run_of({**base, "dry_run": False, "applied_from": 4}))
    assert real.startswith("Real run: the changes") and "reviewed plan of dry run 4" in real
    rev = {"available": False, "reason": "already reverted", "reverted_by": 9}
    assert kind_text(run_of({**base, "dry_run": False, "revert": rev})).startswith(
        "Real run, since reverted: run 9 undid its changes"
    )


def test_a_real_run_lists_mismatches_and_changed_since_review(tmp_path):
    rep = dry_report(tmp_path)
    rep.update(dry_run=False, applied_from=40, environment_errors=["the job's profile is prod"])
    rep["destinations"][0].update(changed_since_review=2, changed_file=str(tmp_path / "c.csv"))
    write_job_review(rep, tmp_path / "r.xlsx")
    rows = sheet_rows(tmp_path / "r.xlsx")
    assert rows[1][1].startswith("Real run:")
    mm = row_of(rows, "Environment mismatch", "")
    assert mm[1:3] == ["error", "a real run is refused"]
    ch = row_of(rows, "Changed since review", "products")
    assert ch[2:4] == ["not written", 2] and "c.csv" in ch[4]


def test_the_flow_workbook_has_a_read_me(tmp_path):
    rep = dry_report(tmp_path)
    rep["dry_run_inputs"] = [{"note": "source cohort: read the dry-run copy 'out/l (dry run).csv'"}]
    flow = {"run_id": 50, "flow": "nightly", "dry_run": True, "description": "Nightly prices."}
    write_flow_review(flow, [("prices", rep)], tmp_path / "flow.xlsx")
    assert load_workbook(tmp_path / "flow.xlsx").sheetnames[:2] == ["Read me", "Summary"]
    rows = sheet_rows(tmp_path / "flow.xlsx")
    assert ["What the flow does"] in rows
    assert ["What it does", "Nightly prices."] in rows
    assert ["task prices (job price-update): review note", NOTES[1]] in rows
    assert {r[0]: r[1] for r in rows[1:5]}["Flow"] == "nightly"
    assert row_of(rows, "Check", "task prices: prices price_present")[3] == "FAILED"
    assert row_of(rows, "Exception list", "task prices: decreases")[3] == 4
    inp = row_of(rows, "Dry-run input", "")
    assert "task prices: source cohort" in inp[-1]


def test_review_notes_is_a_list_of_strings():
    job = Job.model_validate({"job": "j", "review_notes": NOTES})
    assert job.review_notes == NOTES
    assert Job.model_validate({"job": "j"}).review_notes == []
    for bad in ("one note", [1, 2], [{"a": 1}]):
        with pytest.raises(ValidationError):
            Job.model_validate({"job": "j", "review_notes": bad})


def test_which_files_list_exceptions():
    def dest(**kw):
        job = Job.model_validate(
            {"job": "j", "destinations": [{"type": "csv", "from": "t", "path": "o.csv", **kw}]}
        )
        return job.destinations[0]

    assert lists_exceptions(dest(exception_list=True))
    assert lists_exceptions(dest(description="Items with problems"))
    assert lists_exceptions(dest(description="Lines for follow-up"))
    assert lists_exceptions(dest(description="Price decreases"))
    assert not lists_exceptions(dest(description="Created ids"))
    assert not lists_exceptions(dest())
    # false wins over the description
    assert not lists_exceptions(
        dest(description="Check (any mismatch stops)", exception_list=False)
    )
