from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.examples import examples
from d365tool.jobs.io import yaml_load

runner = CliRunner()


def schema_of(kind: str) -> dict:
    res = runner.invoke(app, ["schema", kind])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


@pytest.mark.parametrize("kind", ["job", "flow", "checks", "connections"])
def test_schema_is_valid_json_schema(kind):
    schema = schema_of(kind)
    Draft202012Validator.check_schema(schema)
    assert schema["$schema"].endswith("2020-12/schema") and schema["title"]


def test_output_is_stable_and_sorted():
    a = runner.invoke(app, ["schema", "job"]).stdout
    b = runner.invoke(app, ["schema", "job"]).stdout
    assert a == b and a.endswith("\n")
    assert json.dumps(json.loads(a), indent=2, sort_keys=True, ensure_ascii=False) + "\n" == a


def test_job_schema_has_descriptions_and_examples():
    schema = schema_of("job")
    props = schema["properties"]
    assert props["vars"]["description"].startswith("Values steps read")
    assert props["vars"]["examples"] and props["after"]["examples"]
    check = schema["$defs"]["Check"]["properties"]
    assert check["severity"]["description"] and check["columns"]["examples"]
    assert schema["$defs"]["CsvSource"]["properties"]["path"]["description"]


def test_flow_and_checks_schema_enriched():
    flow = schema_of("flow")
    assert flow["properties"]["flow"]["description"]
    assert any("examples" in p for p in flow["properties"].values())
    checks = schema_of("checks")
    assert checks["type"] == "array" and checks["items"]
    assert "examples" in checks["$defs"]["Check"]["properties"]["columns"]


def test_examples_validate_against_their_schema():
    job, flow = schema_of("job"), schema_of("flow")
    for ex in examples():
        data = yaml_load(ex.text)
        schema = job if ex.kind == "job" else flow
        errors = list(Draft202012Validator(schema).iter_errors(data))
        # The pydantic models do the real validation; the schema must not reject valid files
        # on the keys it knows (aliases like `from` and `as` are written the way files do).
        assert not errors, (ex.name, errors[0].message)


def test_out_writes_a_file(tmp_path):
    target = tmp_path / "schemas" / "job.schema.json"
    res = runner.invoke(app, ["schema", "job", "--out", str(target)])
    assert res.exit_code == 0
    assert json.loads(target.read_text(encoding="utf-8"))["title"]
    assert res.stdout.strip() == ""


def test_unknown_kind_fails():
    res = runner.invoke(app, ["schema", "nonsense"])
    assert res.exit_code == 2 and "Choose one of" in res.output
