"""Guard configuration errors in `d365 validate` (offline), and guard results in the
terminal report."""

from __future__ import annotations

from rich.console import Console
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.jobs import load_job
from d365tool.jobs.report import print_report
from d365tool.jobs.runner import DestinationReport, JobReport
from d365tool.jobs.validate import check_structure

runner = CliRunner()

JOB = """
job: price-check
sources:
  prices: {type: csv, path: prices.csv}
destinations:
  - name: product_prices
    entity: product
    from: prices
    action: update
    match: {primary_key: productid}
    columns: {productid: id, price: price, total: total, subtotal: subtotal}
    guards:
GUARDS
"""

GOOD = """      - {field: price, min: 0.05, max: 100, max_change_pct: 10, on_fail: review}
      - {expression: "new_total <= new_subtotal", on_fail: review}
      - total: {sum_change: {field: price, times: quantity, max: 5000}}
        on_fail: stop
"""

BAD = """      - {field: cost, min: 0}
      - {field: price, min: 10, max: 1}
      - {expression: "new_total <= new_subtotal", on_fail: clamp}
      - {field: price, max: 1, when: "nope > 1"}
"""


def write(workdir, guards):
    (workdir / "prices.csv").write_text("id,price,total,subtotal,quantity\n1,1,1,1,1\n")
    path = workdir / "prices.yaml"
    path.write_text(JOB.replace("GUARDS\n", guards), encoding="utf-8")
    return path


def test_valid_guards_pass_validation(workdir):
    path = write(workdir, GOOD)
    findings, _ = check_structure(load_job(path), base_dir=workdir)
    assert not [f for f in findings if "guard" in f.message]
    r = runner.invoke(app, ["validate", str(path), "--offline"])
    assert r.exit_code == 0, r.output


def test_validate_reports_guard_configuration_errors(workdir):
    path = write(workdir, BAD)
    findings, _ = check_structure(load_job(path), base_dir=workdir)
    errors = [f.message for f in findings if f.level == "error"]
    assert any("unknown field 'cost'" in m for m in errors)
    assert any("impossible bounds: min 10 > max 1" in m for m in errors)
    assert any("on_fail clamp needs a field guard" in m for m in errors)
    assert any("when: unknown column [nope]" in m for m in errors)
    assert all(m.startswith("guards: guards[") for m in errors)
    r = runner.invoke(app, ["validate", str(path), "--offline"])
    assert r.exit_code == 1
    assert "unknown field 'cost'" in r.output and "impossible bounds" in r.output


def test_a_guard_of_the_wrong_shape_is_a_load_error(workdir):
    path = write(workdir, "      - {field: price, expression: '1 = 1'}\n")
    r = runner.invoke(app, ["validate", str(path), "--offline"])
    assert r.exit_code != 0 and "exactly one of" in r.output


def test_the_terminal_report_shows_guard_results():
    rep = JobReport(
        job="j", profile="dev", dry_run=True, run_id=1, log_dir="x", database="x", started_at=0
    )
    rep.destinations.append(
        DestinationReport(
            index=0,
            label="product_prices",
            type="dataverse",
            target="product",
            held_by_guard=2,
            guard_clamped=1,
            guard_stop=True,
            guards=[
                {"guard": "price", "rule": "max_change_pct 10", "on_fail": "review",
                 "kind": "row", "checked": 9, "failed": 2, "clamped": 0, "held": 2},
                {"guard": "total 3", "rule": "sum_change price max 5000", "on_fail": "stop",
                 "kind": "total", "checked": 7, "failed": 1, "held": 0, "value": 6100},
            ],
        )
    )  # fmt: skip
    console = Console(record=True, width=160)
    print_report(rep, console)
    out = console.export_text()
    assert (
        "Guards" in out and "max_change_pct 10" in out and "sum_change price max 5000 = 6100" in out
    )
    assert (
        "Guards: 3 failed, 1 rows clamped, 2 rows held back; a real run would stop: product_prices"
        in out
    )


def test_run_summaries_for_mcp_carry_guard_results():
    from d365tool.jobs.mcp_tools import summarize_report

    dest = {"label": "p", "guards": [{"failed": 2}, {"failed": 1}], "held_by_guard": 2,
            "guard_stop": True}  # fmt: skip
    short = summarize_report({"destinations": [dest, {"label": "q"}]}, detail=False)
    first, second = short["destinations"]
    assert first["held_by_guard"] == 2 and first["guard_failures"] == 3 and first["guard_stop"]
    assert "guards" not in first and "held_by_guard" not in second
    assert summarize_report({"destinations": [dest]}, detail=True)["destinations"][0]["guards"]
