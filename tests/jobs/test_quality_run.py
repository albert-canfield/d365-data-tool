"""Jobs with data-quality steps run end to end on CSV files: a slowly changing dimension,
a profile in the run report and a file, net changes between runs, and `d365 data-profile`."""

from __future__ import annotations

import csv
import json
import sqlite3

from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs import load_job
from d365tool.jobs.report import render_markdown
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.jobs.validate import check_structure

CUSTOMERS = (
    "number,name,city,segment\n"
    "C1,Contoso,Leeds,Retail\n"
    "C2,Fabrikam Ltd,York,Trade\n"
    "C3,Northwind,Hull,Retail\n"
    "C4,Tailspin,Bath,Trade\n"
)
DIM = (
    "dim_id,number,name,city,segment,current,valid_from\n"
    "1,C1,Contoso,Leeds,Retail,1,2023-01-01\n"
    "2,C2,Fabrikam,York,Trade,1,2023-01-01\n"
    "3,C3,Northwind,Selby,Retail,1,2023-01-01\n"
)
PRODUCTS_1 = "sku,name,price\nA1,Pen,1\nB2,Ink,5\nC3,Pad,3\n"
PRODUCTS_2 = "sku,name,price\nA1,Pen,1\nB2,Ink,6\nD4,Tape,2\n"

JOB = """\
job: contoso-dimension
vars:
  load_date: '2024-06-01'
sources:
  customers: {type: csv, path: customers.csv}
  dim_customer: {type: csv, path: dim_customer.csv}
  products: {type: csv, path: products.csv}
steps:
- name: profiled
  transform:
    type: profile
    input: customers
    file: out/customers_profile.json
- name: customer_dim
  transform:
    type: scd
    input: profiled
    dimension: dim_customer
    keys: [number]
    columns: {name: changing, city: historical, segment: fixed}
    current_column: current
    start_column: valid_from
    effective_date: '@load_date'
    surrogate_key: dim_id
- name: product_changes
  transform: {type: net_changes, input: products, keys: [sku]}
destinations:
- {type: csv, from: customer_dim.new, path: out/new.csv}
- {type: csv, from: customer_dim.type1, path: out/type1.csv}
- {type: csv, from: customer_dim.expire, path: out/expire.csv}
- {type: csv, from: customer_dim.type2, path: out/type2.csv}
- {type: csv, from: product_changes.inserted, path: out/inserted.csv}
- {type: csv, from: product_changes.updated, path: out/updated.csv}
- {type: csv, from: product_changes.deleted, path: out/deleted.csv}
"""


def write(d, products: str = PRODUCTS_1):
    (d / "customers.csv").write_text(CUSTOMERS, encoding="utf-8")
    (d / "dim_customer.csv").write_text(DIM, encoding="utf-8")
    (d / "products.csv").write_text(products, encoding="utf-8")
    (d / "job.yaml").write_text(JOB, encoding="utf-8")
    return d / "job.yaml"


def read(p):
    with p.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


async def _run(tmp_path, store, client, profile, dry_run=False):
    job = load_job(tmp_path / "job.yaml")
    opts = RunOptions(base_dir=tmp_path, log_root=tmp_path / "logs", dry_run=dry_run)
    return await run_job(
        job, profile_name="dev", profile=profile, store=store, client=client, options=opts
    )


def test_quality_job_checks_offline(tmp_path):
    path = write(tmp_path)
    findings, st = check_structure(load_job(path), base_dir=tmp_path)
    assert not [f for f in findings if f.level == "error"], findings
    assert st.columns["customer_dim__new"][-2:] == ["current", "valid_from"]
    assert st.columns["profiled__columns"][0] == "column"
    path.write_text(path.read_text(encoding="utf-8").replace("keys: [number]", "keys: [numbr]"))
    findings, _ = check_structure(load_job(path), base_dir=tmp_path)
    errs = {(f.where, f.message) for f in findings if f.level == "error"}
    assert ("step customer_dim", "key column 'numbr' is not in 'profiled'") in errs


async def test_scd_profile_and_net_changes_run(tmp_path, store, client, profile):
    write(tmp_path)
    rep = await _run(tmp_path, store, client, profile)
    assert rep.status == "ok", rep.errors
    out = tmp_path / "out"
    assert [r["number"] for r in read(out / "new.csv")] == ["C4"]
    new = read(out / "new.csv")[0]
    assert (new["current"], new["valid_from"]) == ("1", "2024-06-01")
    type1 = read(out / "type1.csv")
    assert [(r["number"], r["name"], r["dim_id"]) for r in type1] == [("C2", "Fabrikam Ltd", "2")]
    expire = read(out / "expire.csv")
    assert [(r["dim_id"], r["current"], r["city"]) for r in expire] == [("3", "0", "Selby")]
    type2 = read(out / "type2.csv")
    assert [(r["number"], r["city"], r["current"]) for r in type2] == [("C3", "Hull", "1")]

    prof = rep.profiles["profiled"]
    cols = {c["column"]: c for c in prof["columns"]}
    assert prof["rows"] == 4 and cols["number"]["key_strength"] == 1.0
    assert cols["segment"]["top_values"][0]["count"] == 2
    saved = json.loads((out / "customers_profile.json").read_text(encoding="utf-8"))
    assert saved["table"] == "customers" and len(saved["columns"]) == 4
    report = json.loads((tmp_path / rep.log_dir / "report.json").read_text(encoding="utf-8"))
    assert report["profiles"]["profiled"]["rows"] == 4
    assert (tmp_path / rep.log_dir / "profile_profiled.json").is_file()
    assert "## Profile: profiled" in render_markdown(rep)

    assert len(read(out / "inserted.csv")) == 3
    write(tmp_path, PRODUCTS_2)
    rep2 = await _run(tmp_path, store, client, profile)
    assert rep2.status == "ok", rep2.errors
    assert [r["sku"] for r in read(out / "inserted.csv")] == ["D4"]
    assert [(r["sku"], r["price"]) for r in read(out / "updated.csv")] == [("B2", "6")]
    assert [r["sku"] for r in read(out / "deleted.csv")] == ["C3"]
    con = sqlite3.connect(rep2.database)
    assert con.execute("SELECT count(*) FROM product_changes__unchanged").fetchone() == (1,)
    con.close()
    info = store.snapshot_info("contoso-dimension:product_changes")
    assert info["rows"] == 3 and info["run_id"] == rep2.run_id


async def test_dry_run_keeps_snapshot_and_writes_no_profile_file(tmp_path, store, client, profile):
    write(tmp_path)
    rep = await _run(tmp_path, store, client, profile, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert store.snapshot_info("contoso-dimension:product_changes") is None
    assert not (tmp_path / "out" / "customers_profile.json").exists()
    assert rep.profiles["profiled"]["rows"] == 4


def test_data_profile_cli(tmp_path):
    (tmp_path / "people.csv").write_text(
        "id,email,country\n1,ann@example.invalid,UK\n2,bob@example.invalid,UK\n3,,FR\n",
        encoding="utf-8",
    )
    r = CliRunner().invoke(
        app,
        [
            "data-profile",
            str(tmp_path / "people.csv"),
            "--json",
            str(tmp_path / "p.json"),
            "--csv",
            str(tmp_path / "p.csv"),
        ],
    )
    assert r.exit_code == 0, r.output
    prof = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))
    cols = {c["column"]: c for c in prof["columns"]}
    assert cols["email"]["inferred_type"] == "email" and cols["id"]["inferred_type"] == "integer"
    assert prof["keys"][0]["columns"] == ["id"]
    assert read(tmp_path / "p.csv")[0]["column"] == "id"
    shown = CliRunner().invoke(app, ["data-profile", str(tmp_path / "people.csv")])
    assert shown.exit_code == 0 and "Candidate key: id" in shown.output

    db = tmp_path / "staging.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (a, b)")
    con.executemany("INSERT INTO t VALUES (?, ?)", [(1, "x"), (2, "x")])
    con.commit()
    con.close()
    r = CliRunner().invoke(
        app, ["data-profile", str(db), "--table", "t", "--json", str(tmp_path / "t.json")]
    )
    assert r.exit_code == 0, r.output
    assert json.loads((tmp_path / "t.json").read_text(encoding="utf-8"))["rows"] == 2
    bad = CliRunner().invoke(app, ["data-profile", str(db)])
    assert bad.exit_code == 1
