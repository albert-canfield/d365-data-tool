"""The data transforms through SSIS: audit_columns as a native Audit component, the others
as placeholders that carry the step's YAML, and all of them back unchanged on import."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from d365tool.exporters.ssis import ExportOptions, export_ssis
from d365tool.importers.ssis import import_ssis
from d365tool.jobs import load_job

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

JOB = """
job: contoso-quality
sources:
  leads:
    type: csv
    path: ./leads.csv
    columns: [id, company, email, postcode, tags]
  accounts:
    type: csv
    path: ./accounts.csv
    columns: [accountid, name, postcode]
steps:
- name: stamped
  transform:
    type: audit_columns
    input: leads
    columns: {_run: run_id, _pkg: job, _started: run_started, _by: user}
- name: profiled
  transform:
    type: audit_columns
    input: stamped
    columns: {_profile: profile}
- name: checked
  transform:
    type: validate
    input: profiled
    rules:
    - {column: email, rule: email}
    - {column: postcode, rule: uk_postcode}
- name: matched
  transform:
    type: fuzzy_lookup
    input: checked.valid
    reference: accounts
    match: {company: name}
    block: {postcode: postcode}
    threshold: 0.85
- name: diff
  transform: {type: compare, input: leads, compare_to: accounts, keys: [id]}
- name: hashed
  transform: {type: fingerprint, input: diff.new, columns: [company, email]}
- name: masked
  transform:
    type: mask
    input: hashed
    columns: [{column: email, strategy: fake_email, keep_domain: true}]
    seed: '@mask_seed'
- name: tagged
  transform: {type: split_rows, input: masked, column: tags}
- name: groups
  transform: {type: fuzzy_group, input: tagged, columns: [company], order_by: [id desc]}
vars:
  mask_seed: ''
destinations:
- {type: csv, from: matched, path: ./out/matched.csv}
- {type: csv, from: groups, path: ./out/groups.csv}
"""


def test_audit_is_native_and_everything_round_trips(tmp_path: Path):
    job = load_job(JOB)
    res = export_ssis(
        [job], tmp_path / "ssis", ExportOptions(project_name="Contoso Quality", created=FIXED)
    )
    assert res.problems == []
    items = {i.construct: (i.component, i.status) for i in res.items}
    assert items["step stamped"] == ("Audit", "exact")
    for name in ("profiled", "checked", "matched", "diff", "hashed", "masked", "tagged", "groups"):
        assert items[f"step {name}"] == ("Script Component placeholder", "placeholder"), name
    pkg = next(res.project_dir.glob("*.dtsx")).read_text(encoding="utf-8")
    root = ET.fromstring(pkg)
    audit = next(
        c for c in root.iter("component") if c.get("componentClassID") == "Microsoft.Lineage"
    )
    lineage = {
        col.get("name"): next(
            p.text for p in col.iter("property") if p.get("name") == "LineageItem"
        )
        for col in audit.iter("outputColumn")
    }
    assert lineage == {"_run": "1", "_pkg": "3", "_started": "5", "_by": "7"}

    back = {f.job.job: f.job for f in import_ssis(res.solution, tmp_path / "back").flows}
    again = back["contoso-quality"]
    by_name = {s.name: s for s in again.steps}
    for s in job.steps:
        assert by_name[s.name].transform == s.transform, s.name
