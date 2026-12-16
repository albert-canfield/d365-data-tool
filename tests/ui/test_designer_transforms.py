from __future__ import annotations

import pytest
from conftest import TOKEN
from designer_fixtures import write

from d365tool.jobs import load_job
from d365tool.jobs.transforms import TRANSFORM_MODELS

H = {"X-CSRF-Token": TOKEN}
HX = {**H, "HX-Request": "true"}

ORDERS_CSV = (
    "order_id,customer,region,amount,status\n"
    "1,Contoso,North,120,open\n"
    "2,Fabrikam,South,30,closed\n"
    "3,Contoso,South,75,open\n"
    "4,Northwind,East,10,open\n"
)
REGIONS_CSV = "region,manager\nNorth,Ana\nSouth,Ben\n"

JOB = """\
job: contoso-orders
profile: dev
vars:
  min_amount: 50
sources:
  orders:
    type: csv
    path: data/orders.csv
  regions:
    type: csv
    path: data/regions.csv
steps: []
destinations: []
"""


@pytest.fixture(autouse=True)
def _no_network(offline):
    return offline


@pytest.fixture
def job_file(jobs_dir):
    write(jobs_dir, "data/orders.csv", ORDERS_CSV)
    write(jobs_dir, "data/regions.csv", REGIONS_CSV)
    return write(jobs_dir, "orders.yaml", JOB)


def add(client, kind: str, typ: str = "") -> str:
    url = f"/jobs/add?job=orders.yaml&kind={kind}" + (f"&type={typ}" if typ else "")
    r = client.post(url, headers=HX)
    assert r.status_code == 204, r.text
    return r.headers["hx-redirect"]


def test_palette_lists_every_transform(client, job_file):
    r = client.get("/jobs/edit?job=orders.yaml")
    assert r.status_code == 200
    for typ in TRANSFORM_MODELS:
        assert f"kind=transform&type={typ}" in r.text
    assert "kind=script" in r.text


@pytest.mark.parametrize("typ", list(TRANSFORM_MODELS))
def test_add_render_and_save_each_transform(client, job_file, typ):
    loc = add(client, "transform", typ)
    assert "node=step%3A0" in loc
    job = load_job(job_file)
    assert job.steps[0].transform is not None and job.steps[0].transform.type == typ
    panel = client.get("/jobs/edit?job=orders.yaml&node=step:0&panel=1", headers=HX)
    assert panel.status_code == 200
    assert 'name="ttype"' in panel.text and "Generated SQL" in panel.text
    # Saving the untouched form keeps a valid transform.
    form = _post_data(_form_fields(panel.text))
    r = client.post("/jobs/node?job=orders.yaml&node=step:0", data=form, headers=HX)
    assert r.status_code == 200
    assert "Saved." in r.text, r.text[:2000]
    assert load_job(job_file).steps[0].transform.type == typ


def _post_data(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in pairs:
        out.setdefault(k, []).append(v)
    return out


def _form_fields(html: str) -> list[tuple[str, str]]:
    """The values a browser would post for #node-form (inputs, selects, textareas)."""
    import html as h
    import re

    start = html.index('<form id="node-form"')
    body = html[start : html.index("</form>", start)]
    out: list[tuple[str, str]] = []
    for m in re.finditer(r"<(input|textarea|select)\b([^>]*)>", body):
        tag, attrs = m.group(1), m.group(2)
        name = re.search(r'name="([^"]*)"', attrs)
        if not name:
            continue
        n = h.unescape(name.group(1))
        if tag == "input":
            typ = re.search(r'type="([^"]*)"', attrs)
            val = re.search(r'value="([^"]*)"', attrs)
            v = h.unescape(val.group(1)) if val else ""
            if typ and typ.group(1) == "checkbox" and "checked" not in attrs:
                continue
            out.append((n, v))
        elif tag == "textarea":
            end = body.index("</textarea>", m.end())
            out.append((n, h.unescape(body[m.end() : end])))
        else:
            end = body.index("</select>", m.end())
            opts = re.findall(r"<option([^>]*)>([^<]*)", body[m.end() : end])
            chosen = next((o for o in opts if "selected" in o[0]), opts[0] if opts else None)
            if chosen:
                val = re.search(r'value="([^"]*)"', chosen[0])
                out.append((n, h.unescape(val.group(1) if val else chosen[1])))
    return out


def _set_steps(job_file, steps_yaml: str) -> None:
    job_file.write_text(JOB.replace("steps: []\n", steps_yaml), encoding="utf-8")


SPLIT = """\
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
    - name: big
      condition: amount >= @min_amount
    default_output: small
- name: managed
  transform:
    type: lookup
    input: by_size.big
    reference: regions
    keys: {region: region}
    no_match: redirect
"""


def test_save_derived_column_form(client, job_file):
    add(client, "transform", "derived_column")
    data = {
        "csrf": TOKEN,
        "f.name": "priced",
        "ttype": "derived_column",
        "t.input": "orders",
        "t.col.name": ["amount", "label"],
        "t.col.expr": ["TO_REAL(amount) * 2", "UPPER([customer])"],
    }
    r = client.post("/jobs/node?job=orders.yaml&node=step:0", data=data, headers=HX)
    assert "Saved." in r.text
    step = load_job(job_file).steps[0]
    assert step.name == "priced"
    assert step.transform.columns == {"amount": "TO_REAL(amount) * 2", "label": "UPPER([customer])"}
    assert "upper(&#34;customer&#34;) AS &#34;label&#34;" in r.text or 'upper("customer")' in r.text


def test_save_rejects_missing_csrf(client, job_file):
    add(client, "transform", "sort")
    r = client.post(
        "/jobs/node?job=orders.yaml&node=step:0",
        data={"ttype": "sort", "t.input": "orders", "t.by.col": "amount", "t.by.dir": "desc"},
    )
    assert r.status_code == 403
    assert load_job(job_file).steps[0].transform.by != ["amount desc"]


def test_split_form_shows_outputs_and_columns(client, job_file):
    _set_steps(job_file, SPLIT)
    r = client.get("/jobs/edit?job=orders.yaml&node=step:1&panel=1", headers=HX)
    assert r.status_code == 200
    assert 'name="t.out.name" value="big"' in r.text
    assert 'data-insert="[customer]"' in r.text  # column chips from the upstream columns
    assert 'data-insert="@min_amount"' in r.text
    assert "by_size__big" in r.text and "Generated SQL" in r.text
    # lookup key pickers are selects filled with the input / reference columns
    r = client.get("/jobs/edit?job=orders.yaml&node=step:2&panel=1", headers=HX)
    assert '<select name="t.key.in"' in r.text and "<option selected>region</option>" in r.text
    assert "<option >manager</option>" in r.text


def test_diagram_labels_split_and_lookup_outputs(client, job_file):
    _set_steps(
        job_file, SPLIT + "destinations:\n- {type: csv, from: managed.unmatched, path: out/x.csv}\n"
    )
    job_file.write_text(job_file.read_text().replace("destinations: []\n", ""), encoding="utf-8")
    r = client.get("/jobs/edit?job=orders.yaml")
    assert r.status_code == 200
    assert 'class="node k-step-transform' in r.text
    assert (
        ">big</text>" in r.text and ">unmatched</text>" in r.text and ">reference</text>" in r.text
    )


def test_expression_check(client, job_file):
    _set_steps(job_file, SPLIT)
    url = "/jobs/expr/check?job=orders.yaml&node=step:1"
    ok = client.post(
        url, data={"t.out.cond": "amount > 10 AND region = 'North'", "t.input": "priced"}, headers=H
    )
    assert (
        ok.status_code == 200
        and "OK" in ok.text
        and "&#34;region&#34; = &#39;North&#39;" in ok.text
    )
    bad = client.post(url, data={"t.out.cond": "nosuch > 1", "t.input": "priced"}, headers=H)
    assert "unknown column [nosuch]" in bad.text
    inject = client.post(
        url, data={"t.out.cond": "1); DROP TABLE orders; --", "t.input": "priced"}, headers=H
    )
    assert "unexpected" in inject.text and "OK" not in inject.text
    assert client.post(url, data={"t.out.cond": "1 = 1"}).status_code == 403


def test_preview_transform_and_split_output(client, job_file):
    _set_steps(job_file, SPLIT)
    r = client.post("/jobs/preview?job=orders.yaml&node=step:1", headers=H)
    assert r.status_code == 200 and "<code>by_size</code>: 4 of 4 rows" in r.text
    assert "<th>_output</th>" in r.text
    r = client.post(
        "/jobs/preview?job=orders.yaml&node=step:1", data={"table": "by_size__big"}, headers=H
    )
    assert "<code>by_size__big</code>: 2 of 2 rows" in r.text
    r = client.post(
        "/jobs/preview?job=orders.yaml&node=step:2", data={"table": "managed__unmatched"}, headers=H
    )
    assert "<code>managed__unmatched</code>: 0 of 0 rows" in r.text
    r = client.post("/jobs/preview?job=orders.yaml&node=step:2", headers=H)
    assert "<code>managed</code>: 2 of 2 rows" in r.text and "<th>manager</th>" in r.text


def test_panel_reload_uses_new_input_columns(client, job_file):
    add(client, "transform", "sort")
    r = client.get(
        "/jobs/node/form?job=orders.yaml&node=step:0&reload=1&ttype=sort&t.input=regions"
        "&t.by.col=manager&t.by.dir=asc",
        headers=HX,
    )
    assert r.status_code == 200
    assert "<option selected>manager</option>" in r.text
    assert 'ORDER BY "manager"' in r.text.replace("&#34;", '"')


def test_convert_to_sql(client, job_file):
    _set_steps(job_file, SPLIT)
    confirm = client.get("/jobs/step/confirm-sql?job=orders.yaml&node=step:1")
    assert "Convert to SQL" in confirm.text
    r = client.post("/jobs/step/to-sql?job=orders.yaml&node=step:1", headers=HX)
    assert r.status_code == 204
    job = load_job(job_file)
    names = [s.name for s in job.steps]
    assert names == ["priced", "by_size", "by_size__big", "by_size__small", "managed"]
    assert job.steps[1].sql and "CASE" in job.steps[1].sql and job.steps[1].transform is None
    assert job.steps[4].transform.input == "by_size.big"
    assert not job.problems()


def test_add_script_step_and_save(client, job_file):
    add(client, "script")
    job = load_job(job_file)
    assert job.steps[0].script.inputs == ["regions"]
    r = client.get("/jobs/edit?job=orders.yaml&node=step:0&panel=1", headers=HX)
    assert "Runs local Python code" in r.text and 'name="f.script.code"' in r.text
    data = {
        "csrf": TOKEN,
        "f.name": "scored",
        "f.script.mode": "rows",
        "f.script.inputs": "orders",
        "f.script.columns": "order_id\nscore",
        "f.script.code": "def process(row, ctx):\n    row['score'] = 1\n    return row\n",
        "f.script.on_error": "fail",
    }
    r = client.post("/jobs/node?job=orders.yaml&node=step:0", data=data, headers=HX)
    assert "Saved." in r.text, r.text[:1500]
    s = load_job(job_file).steps[0].script
    assert s.inputs == ["orders"] and s.columns == ["order_id", "score"]
    pv = client.post("/jobs/preview?job=orders.yaml&node=step:0", headers=H)
    assert "<code>scored</code>: 4 of 4 rows" in pv.text and "ran the script" in pv.text


def test_add_transform_without_tables_is_refused(client, jobs_dir):
    write(jobs_dir, "empty.yaml", "job: empty\nsteps: []\n")
    r = client.post("/jobs/add?job=empty.yaml&kind=transform&type=sort", headers=HX)
    assert "Add a source first" in r.text
