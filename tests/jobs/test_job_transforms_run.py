"""Jobs with transform and script steps: run, dry run, validate, explain."""

from __future__ import annotations

import csv
import sqlite3

from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs import load_job
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.validate import check_structure, explain_steps

ORDERS = (
    "order_id,customer,region,amount\n"
    "1,Contoso,North,120\n2,Fabrikam,South,30\n3,Contoso,South,75\n4,Northwind,East,10\n"
)
REGIONS = "region,manager\nNorth,Ana\nSouth,Ben\n"

JOB = """\
job: contoso-orders
vars:
  min_amount: 50
sources:
  orders: {type: csv, path: orders.csv}
  regions: {type: csv, path: regions.csv}
steps:
- name: priced
  transform:
    type: derived_column
    input: orders
    columns:
      amount: TO_REAL(amount)
      label: "[customer] + ' / ' + region"
- name: by_size
  transform:
    type: conditional_split
    input: priced
    outputs:
    - {name: big, condition: "amount >= @min_amount"}
    default_output: small
- name: managed
  transform:
    type: lookup
    input: by_size.big
    reference: regions
    keys: {region: region}
    no_match: redirect
- name: seen
  transform: {type: row_count, input: by_size.small, variable: small_orders}
- name: scored
  script:
    inputs: [managed]
    columns: [order_id, manager, score]
    code: |
      def process(row, ctx):
          return {**row, "score": row["amount"] / ctx.vars["small_orders"]}
- name: totals
  sql: SELECT count(*) AS n, :small_orders AS small FROM by_size__small
destinations:
- {type: csv, from: scored, path: out/scored.csv}
- {type: csv, from: by_size.small, path: out/small.csv}
- {type: csv, from: managed.unmatched, path: out/unmatched.csv}
"""


def write(d):
    (d / "orders.csv").write_text(ORDERS, encoding="utf-8")
    (d / "regions.csv").write_text(REGIONS, encoding="utf-8")
    (d / "job.yaml").write_text(JOB, encoding="utf-8")
    return d / "job.yaml"


def read(p):
    with p.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


async def test_run_job_with_transforms_and_script(tmp_path, store, client, profile):
    path = write(tmp_path)
    job = load_job(path)
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs")
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "ok", rep.errors
    assert rep.steps["by_size__big"] == 2 and rep.steps["managed__unmatched"] == 0
    assert rep.vars["small_orders"] == 2
    scored = read(tmp_path / "out" / "scored.csv")
    assert [(r["order_id"], r["manager"], r["score"]) for r in scored] == [
        ("1", "Ana", "60.0"),
        ("3", "Ben", "37.5"),
    ]
    assert [r["order_id"] for r in read(tmp_path / "out" / "small.csv")] == ["2", "4"]
    con = sqlite3.connect(rep.database)
    assert con.execute("SELECT n, small FROM totals").fetchone() == (2, 2)
    con.close()
    log = (tmp_path / "logs" / "contoso-orders" / str(rep.run_id) / "run.log").read_text()
    assert "step seen: :small_orders = 2" in log


async def test_step_errors_fail_the_run(tmp_path, store, client, profile):
    path = write(tmp_path)
    text = path.read_text().replace(
        'return {**row, "score"', 'raise RuntimeError("no score")\n          return {**row, "s"'
    )
    path.write_text(text)
    job = load_job(path)
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", dry_run=True)
    rep = await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )
    assert rep.status == "failed"
    assert rep.errors[0].startswith("step scored: row 1: RuntimeError: no score")


def test_validate_checks_columns_against_upstream(tmp_path):
    path = write(tmp_path)
    good = path.read_text()
    path.write_text(good.replace("keys: {region: region}", "keys: {regio: region}"))
    findings, _ = check_structure(load_job(path), base_dir=tmp_path)
    errs = {(f.where, f.message) for f in findings if f.level == "error"}
    assert errs == {("step managed", "key column 'regio' is not in 'by_size.big'")}
    path.write_text(good.replace("amount >= @min_amount", "amount >= @min_amount AND colour = 1"))
    findings, _ = check_structure(load_job(path), base_dir=tmp_path)
    errs = {(f.where, f.message) for f in findings if f.level == "error"}
    assert ("step by_size", "output big: unknown column [colour]") in errs
    warns = {f.where for f in findings if f.level == "warning"}
    assert "step managed" in warns  # downstream of an error: not checked


def test_validate_ok_and_known_columns(tmp_path):
    path = write(tmp_path)
    findings, st = check_structure(load_job(path), base_dir=tmp_path)
    assert not [f for f in findings if f.level == "error"], findings
    assert st.columns["managed"][-1] == "manager"
    assert st.columns["by_size__small"] == ["order_id", "customer", "region", "amount", "label"]
    assert st.columns["scored"] == ["order_id", "manager", "score"]


def test_explain_steps(tmp_path):
    path = write(tmp_path)
    ex = {s.name: s for s in explain_steps(load_job(path), base_dir=tmp_path)}
    assert 'CREATE TABLE "by_size__big" AS' in ex["by_size"].sql
    assert ex["scored"].sql is None and "Python script" in ex["scored"].note
    assert ex["totals"].sql.startswith("SELECT count(*)")
    r = CliRunner().invoke(app, ["run", str(path), "--explain-steps"])
    assert r.exit_code == 0, r.output
    assert "-- step managed (lookup)" in r.output and "LEFT JOIN" not in r.output
    assert 'JOIN (SELECT * FROM "regions"' in r.output
