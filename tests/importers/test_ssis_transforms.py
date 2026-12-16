"""SSIS components become transform steps when the job language says the same thing."""

from __future__ import annotations

from pathlib import Path

import dtsx_builder as b
import pytest
from sim import simulate

from d365tool.importers.ssis import import_ssis
from d365tool.jobs import Job


def _dest(f: b.Flow, name: str, out: b.Out, cols: list[b.OutCol]) -> None:
    d = f.comp(
        name, b.T_FF_DEST, DestinationFilePath=f"C:\\Out\\{name}.csv", FirstRowHasHeader="true"
    )
    di = d.input("Primary Input")
    for c in cols:
        di.col(c, external=c.name)
    f.path(out, di)


def package() -> str:
    pkg = b.Package("Transforms")
    pkg.var("RowsSeen", "0")
    f = b.Flow("Orders Flow")
    src = f.comp(
        "Orders", b.T_FF_SOURCE, SourceFilePath="C:\\Data\\orders.csv", FirstRowHasHeader="true"
    )
    so = src.output("Primary Output")
    oid = so.col("order_id", "wstr", external="order_id")
    cust = so.col("customer", "wstr", external="customer")
    region = so.col("region", "wstr", external="region")
    amount = so.col("amount", "i4", external="amount")

    dc = f.comp("Add Label", "Microsoft.DerivedColumn")
    di = dc.input("Derived Column Input")
    di.col(cust, Expression=f"UPPER({b.ref(cust)})", FriendlyExpression="UPPER([customer])")
    do = dc.output("Derived Column Output", sync=di)
    label = do.col(
        "label",
        "wstr",
        Expression=f'{b.ref(cust)} + "-" + {b.ref(region)}',
        FriendlyExpression='[customer] + "-" + [region]',
    )
    f.path(so, di)

    sp = f.comp("Route", "Microsoft.ConditionalSplit")
    si = sp.input("Conditional Split Input")
    si.col(amount)
    big = sp.output(
        "Big Orders",
        sync=si,
        Expression=f"{b.ref(amount)} >= 100",
        FriendlyExpression="[amount] >= 100",
        EvaluationOrder="0",
    )
    rest = sp.output("Conditional Split Default Output", sync=si, IsDefaultOut="true")
    f.path(do, si)

    rc = f.comp("Count Big", "Microsoft.RowCount", VariableName="User::RowsSeen")
    ri = rc.input("Row Count Input 1")
    ro = rc.output("Row Count Output 1", sync=ri)
    f.path(big, ri)

    cv = f.comp("Convert", "Microsoft.DataConvert")
    ci = cv.input("Data Conversion Input")
    ci.col(amount)
    co = cv.output("Data Conversion Output", sync=ci)
    amt_r = co.col("amount_real", "r8", SourceInputColumnLineageID=b.ref(amount))
    f.path(rest, ci)

    ua = f.comp("Combine", "Microsoft.UnionAll")
    o = ua.output("Union All Output 1")
    u_id = o.col("order_id", "wstr")
    u_label = o.col("label", "wstr")
    u_amt = o.col("value", "r8")
    i1 = ua.input("Union All Input 1")
    i1.col(oid, OutputColumnLineageID=b.ref(u_id))
    i1.col(label, OutputColumnLineageID=b.ref(u_label))
    i1.col(amount, OutputColumnLineageID=b.ref(u_amt))
    i2 = ua.input("Union All Input 2")
    i2.col(oid, OutputColumnLineageID=b.ref(u_id))
    i2.col(label, OutputColumnLineageID=b.ref(u_label))
    i2.col(amt_r, OutputColumnLineageID=b.ref(u_amt))
    f.path(ro, i1)
    f.path(co, i2)
    _dest(f, "Combined", o, [u_id, u_label, u_amt])

    pkg.add(f)

    g = b.Flow("Sales Flow")
    src2 = g.comp(
        "Sales", b.T_FF_SOURCE, SourceFilePath="C:\\Data\\sales.csv", FirstRowHasHeader="true"
    )
    s2 = src2.output("Primary Output")
    s_cust = s2.col("customer", "wstr", external="customer")
    s_q = s2.col("quarter", "wstr", external="quarter")
    s_amt = s2.col("amount", "i4", external="amount")
    pv = g.comp("Pivot Quarters", "Microsoft.Pivot")
    pi = pv.input("Pivot Default Input")
    pi.col(s_cust, PivotUsage="1")
    pi.col(s_q, PivotUsage="2")
    pi.col(s_amt, PivotUsage="3")
    po = pv.output("Pivot Default Output")
    p_cust = po.col("customer", "wstr", SourceColumn=b.ref(s_cust))
    p_q1 = po.col("Q1", "i4", SourceColumn=b.ref(s_amt), PivotKeyValue="Q1")
    p_q2 = po.col("Second", "i4", SourceColumn=b.ref(s_amt), PivotKeyValue="Q2")
    g.path(s2, pi)

    up = g.comp("Unpivot Quarters", "Microsoft.UnPivot")
    ui = up.input("Unpivot Input")
    uo = up.output("Unpivot Output")
    out_cust = uo.col("customer", "wstr")
    out_val = uo.col("amount", "i4")
    out_q = uo.col("quarter", "wstr", PivotKey="true")
    ui.col(p_cust)
    ui.col(p_q1, DestinationColumn=b.ref(out_val), PivotKeyValue="Q1")
    ui.col(p_q2, DestinationColumn=b.ref(out_val), PivotKeyValue="Q2")
    g.path(po, ui)
    _dest(g, "Quarters", uo, [out_cust, out_q, out_val])
    pkg.add(g)
    return pkg.xml()


@pytest.fixture
def jobs(tmp_path: Path) -> dict[str, Job]:
    p = tmp_path / "src" / "Transforms.dtsx"
    p.parent.mkdir(parents=True)
    p.write_text(package(), encoding="utf-8")
    res = import_ssis(p, tmp_path / "jobs")
    for fl in res.flows:
        assert fl.problems == []
    return {fl.job.job: fl.job for fl in res.flows}


def steps(job: Job) -> dict:
    return {s.name: s for s in job.steps}


def test_components_become_transforms(jobs):
    job = next(j for n, j in jobs.items() if "orders" in n)
    st = steps(job)
    assert st["add_label"].transform.columns == {
        "customer": "UPPER([customer])",
        "label": '[customer] + "-" + [region]',
    }
    split = st["route"].transform
    assert [(o.name, o.condition) for o in split.outputs] == [("big_orders", "[amount] >= 100")]
    assert split.default_output == "default"
    assert (st["count_big"].transform.input, st["count_big"].transform.variable) == (
        "route__big_orders",
        "RowsSeen",
    )
    assert job.vars["RowsSeen"] == "0" or job.vars["RowsSeen"] == 0
    cv = st["convert"].transform
    assert (cv.input, [(c.column, c.to, c.name) for c in cv.conversions]) == (
        "route__default",
        [("amount", "real", "amount_real")],
    )
    ua = st["combine"].transform
    assert ua.inputs == ["count_big", "convert"]
    assert ua.mapping == {"count_big": {"value": "amount"}, "convert": {"value": "amount_real"}}
    con, written = simulate(
        job,
        {
            "orders": [
                {"order_id": "1", "customer": "Contoso", "region": "North", "amount": 150},
                {"order_id": "2", "customer": "Fabrikam", "region": "South", "amount": 20},
            ]
        },
    )
    rows = sorted(map(tuple, con.execute('SELECT order_id, label, value FROM "combine"')))
    # Every expression reads the input values (as in SSIS), not the replaced ones.
    assert rows == [("1", "Contoso-North", 150), ("2", "Fabrikam-South", 20.0)]


def test_pivot_and_unpivot(jobs):
    job = next(j for n, j in jobs.items() if "sales" in n)
    st = steps(job)
    pv = st["pivot_quarters"].transform
    assert (pv.keys, pv.pivot_column, pv.value_column, pv.values, pv.names) == (
        ["customer"],
        "quarter",
        "amount",
        ["Q1", "Q2"],
        {"Q2": "Second"},
    )
    un = st["unpivot_quarters"].transform
    assert (un.columns, un.keep, un.name_column, un.value_column, un.labels) == (
        ["Q1", "Second"],
        ["customer"],
        "quarter",
        "amount",
        {"Second": "Q2"},
    )
    con, _ = simulate(
        job,
        {
            "sales": [
                {"customer": "Contoso", "quarter": "Q1", "amount": 5},
                {"customer": "Contoso", "quarter": "Q2", "amount": 7},
            ]
        },
    )
    assert list(map(tuple, con.execute('SELECT * FROM "unpivot_quarters"'))) == [
        ("Contoso", "Q1", 5),
        ("Contoso", "Q2", 7),
    ]
