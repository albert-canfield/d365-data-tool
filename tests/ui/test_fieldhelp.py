"""Field help: every form field has a short description, format fields have valid examples."""

from __future__ import annotations

import inspect
import xml.etree.ElementTree as ET
from typing import Annotated, Any, get_args

import pytest
import sqlglot
from pydantic import BaseModel, TypeAdapter
from pydantic.fields import FieldInfo

from d365tool.jobs import models as m
from d365tool.jobs.expressions import compile_expression
from d365tool.jobs.flow_models import TASK_MODELS, Flow, VarSpec
from d365tool.jobs.transforms import TRANSFORM_MODELS, ScriptStep
from d365tool.schedule.cron import CronExpr
from d365tool.ui import fieldhelp
from d365tool.ui.forms import FormErrors, FormField, _parse_one, describe, parse

FORMAT_KINDS = {"code", "yaml", "lines", "kv", "strlist", "scalar", "litint"}
# Text fields that take a format too (paths, globs, expressions, secret references).
FORMAT_NAMES = {
    "path",
    "files",
    "condition",
    "password",
    "secret_ref",
    "refresh_token_ref",
    "url",
    "records",
    "max_age",
    "since",
    "until",
}


def _union_models(ann: Any) -> list[type[BaseModel]]:
    out = []
    for a in get_args(ann):
        if inspect.isclass(a) and issubclass(a, BaseModel):
            out.append(a)
        else:
            out += _union_models(a)
    return out


def form_models() -> list[tuple[type[BaseModel], set[str]]]:
    """Every model a form describes, with the fields the forms skip."""
    out: list[tuple[type[BaseModel], set[str]]] = [
        (m.Job, {"sources", "steps", "destinations", "post"}),
        (m.Step, {"transform", "script"}),
        (m.FileAction, {"overwrite"}),
        (ScriptStep, set()),
        (m.Check, set()),
        (Flow, set()),
        (VarSpec, set()),
    ]
    for model in _union_models(m.Job.model_fields["sources"].annotation):
        out.append((model, {"type"}))
    for model in _union_models(m.Job.model_fields["destinations"].annotation):
        out.append((model, {"type"}))
    out += [(model, {"type"}) for model in dict.fromkeys(TRANSFORM_MODELS.values())]
    out += [(model, {"type"}) for model in TASK_MODELS.values()]
    return list(dict.fromkeys((a, frozenset(b)) for a, b in out))  # type: ignore[misc]


def walk(fields: list[FormField]) -> list[FormField]:
    out = []
    for f in fields:
        out.append(f)
        out += walk(f.children)
    return out


def all_fields() -> list[tuple[type[BaseModel], FormField]]:
    out = []
    for model, skip in form_models():
        assert fieldhelp.model_prefix(model), f"{model.__name__} has no help prefix"
        out += [(model, f) for f in walk(describe(model, {}, skip=set(skip)))]
    return out


def test_every_model_field_has_a_short_description():
    missing = sorted({f.help_key for _, f in all_fields() if not f.help})
    assert not missing, "fields without a description:\n" + "\n".join(missing)


def test_descriptions_are_one_short_line():
    long = sorted(
        {
            f"{f.help_key}: {f.help}"
            for _, f in all_fields()
            if f.help and fieldhelp.words(f.help) > fieldhelp.MAX_WORDS
        }
    )
    assert not long, "descriptions longer than one line:\n" + "\n".join(long)


def test_format_fields_have_format_help():
    missing = sorted(
        {
            str(f.help_key)
            for _, f in all_fields()
            if (f.kind in FORMAT_KINDS or (f.key in FORMAT_NAMES and f.kind == "text"))
            and not (f.fhelp and f.fhelp.has_popover)
        }
    )
    assert not missing, "format fields without format help:\n" + "\n".join(missing)


# Example validity


def _field_info(model: type[BaseModel], help_key: str) -> tuple[type[BaseModel], FieldInfo, str]:
    """(owning model, field info, alias) for a help key under `model`'s prefix."""
    prefix = fieldhelp.model_prefix(model) or ""
    path = help_key[len(prefix) + 1 :].split(".")
    cur: type[BaseModel] = model
    for i, key in enumerate(path):
        for attr, info in cur.model_fields.items():
            if (info.alias or attr) == key:
                if i == len(path) - 1:
                    return cur, info, attr
                from d365tool.ui.forms import _unwrap

                cur = _unwrap(info.annotation)[0]
                break
        else:
            raise KeyError(help_key)
    raise KeyError(help_key)


def _before_validators(model: type[BaseModel], attr: str, value: Any) -> Any:
    """Apply the model's own `mode="before"` field validators (shorthands such as a flow var
    given as `name: value`) so the field type alone can validate the result."""
    for dec in model.__pydantic_decorators__.field_validators.values():
        if attr in dec.info.fields and dec.info.mode == "before":
            fn = dec.func.__func__ if hasattr(dec.func, "__func__") else dec.func
            try:
                value = fn(model, value)
            except TypeError:
                value = fn(value)
    return value


def _strings_to_check(value: Any, top: bool = True) -> list[tuple[str, str]]:
    """(language, text) pairs inside an example: expression-like keys, sql, plain text."""
    if isinstance(value, str):
        return [("", value)] if top else []
    out: list[tuple[str, str]] = []
    if isinstance(value, dict):
        flat = top and all(not isinstance(v, dict | list) for v in value.values())
        for k, v in value.items():
            if k in ("condition", "expression", "when") and isinstance(v, str):
                out.append(("", v))
            elif k == "sql" and isinstance(v, str):
                out.append(("sql", v))
            elif flat and v is not None:
                out.append(("", str(v)))
            elif isinstance(v, dict | list):
                out += _strings_to_check(v, top=False)
    elif isinstance(value, list):
        for v in value:
            out += _strings_to_check(v, top=False)
    return out


def _check_language(check: str, text: str) -> None:
    if check == "expression":
        compile_expression(text, columns=None, vars=None)
    elif check == "flow_expression":
        compile_expression(text, columns=[], vars=None)
    elif check == "sql":
        sqlglot.parse_one(text, read="sqlite")
    elif check == "sql_expr":
        sqlglot.parse_one(f"SELECT {text} FROM t", read="sqlite")
    elif check == "sql_where":
        sqlglot.parse_one(f"SELECT 1 FROM t WHERE {text}", read="sqlite")
    elif check == "fetchxml":
        assert ET.fromstring(text).tag == "fetch"
    elif check == "cron":
        CronExpr.parse(text)
    elif check:
        raise AssertionError(f"unknown check {check!r}")


def _validate_example(model: type[BaseModel], f: FormField, text: str) -> None:
    owner, info, attr = _field_info(model, str(f.help_key))
    value = _parse_one(f.kind, f.choices, info, {f.name: text}, f.name, None)
    value = _before_validators(owner, attr, value)
    ann = Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation
    TypeAdapter(ann).validate_python(value)
    assert f.fhelp is not None
    for lang, s in _strings_to_check(value):
        _check_language(lang or f.fhelp.check, s)


def test_examples_parse_and_validate_against_the_field_type():
    bad = []
    seen = set()
    for model, f in all_fields():
        if f.fhelp is None or not f.fhelp.examples or f.kind == "model":
            continue
        for label, text in f.fhelp.examples_as(f.kind):
            key = (f.help_key, f.kind, text)
            if key in seen:
                continue
            seen.add(key)
            try:
                _validate_example(model, f, text)
            except Exception as e:
                bad.append(f"{f.help_key} [{f.fhelp.key}] {label or text[:40]!r}: {e}")
    assert not bad, "invalid examples:\n" + "\n".join(bad)


def test_every_entry_checks_and_parses():
    """Entries not tied to a model field (hand-written forms) still have valid examples."""
    bad = []
    for key, h in fieldhelp.entries().items():
        assert h.text or h.format, key
        for ex in h.examples:
            if not h.check:
                continue
            for lang, s in _strings_to_check(ex.value):
                try:
                    _check_language(lang or h.check, s)
                except Exception as e:
                    bad.append(f"{key}: {s!r}: {e}")
    assert not bad, "\n".join(bad)


def test_lookup_falls_back_to_family_then_common():
    assert fieldhelp.help_for("flow.task.job.after", "flow.task.job").key == "flow.task.after"
    assert fieldhelp.help_for("source.parquet.files", "source.parquet").key == "source.files"
    assert fieldhelp.help_for("job.origin.tool").key == "common.origin.tool"
    assert fieldhelp.help_for("nothing.here.at_all", "nothing.here") is None


def test_describe_attaches_help_keys_and_stays_compatible():
    fields = {f.key: f for f in describe(m.Job, {"job": "x"}, prefix="f.")}
    assert fields["vars"].help_key == "job.vars"
    assert fields["vars"].fhelp.has_popover
    assert fields["vars"].help.startswith("Values steps read")
    # explicit prefixes, and "" for none
    (f,) = [x for x in describe(TASK_MODELS["foreach"], {}, help_prefix="flow.task.foreach")
            if x.key == "over"]  # fmt: skip
    assert {c.help_key for c in f.children} >= {"flow.task.foreach.over.files"}
    assert all(x.help_key is None for x in describe(m.Job, {}, help_prefix=""))


def test_parse_errors_carry_the_expected_format():
    with pytest.raises(FormErrors) as e:
        parse(m.Job, {"f.vars": "since: [unclosed"}, {"job": "x"}, prefix="f.")
    (msg,) = e.value.errors
    assert msg.startswith("f.vars: not valid YAML")
    assert "Expected a YAML mapping, e.g. since: 2024-01-01" in msg
    with pytest.raises(FormErrors) as e:
        parse(TASK_MODELS["process"], {"f.env": "LOG_LEVEL info"}, {}, prefix="f.")
    assert "Expected one NAME = value per line, e.g. CONTOSO_MODE = nightly" in e.value.errors[0]


def test_example_text_follows_the_widget():
    assert fieldhelp.example_text(["a", "b"], "lines") == "a\nb"
    assert fieldhelp.example_text(["a", "b"], "strlist") == "a, b"
    assert fieldhelp.example_text({"a": "1"}, "kv") == "a = 1"
    assert fieldhelp.example_text({"a": 1}, "yaml") == "a: 1"
    assert fieldhelp.one_line([1, 2]) == "[1, 2]"


# Rendering


def test_inspector_renders_popover_with_dialog_and_use_button(client, jobs_dir):
    (jobs_dir / "j.yaml").write_text(
        "job: j\nsources:\n  a: {type: csv, path: a.csv}\n", encoding="utf-8"
    )
    r = client.get("/jobs/node/form", params={"job": "j.yaml", "node": "job"})
    assert r.status_code == 200
    html = r.text
    assert 'class="fh-btn"' in html
    assert 'role="dialog"' in html
    assert 'id="fh-fld-f-vars"' in html
    assert "data-fh-use" in html and "Use this" in html
    assert "since: &#39;2024-01-01&#39;" in html or "since: '2024-01-01'" in html
    assert 'class="help"' in html


def test_schedule_form_has_cron_help(client):
    r = client.get("/schedules/new")
    assert r.status_code == 200
    assert 'id="fh-sched-cron"' in r.text
    assert 'data-fh-target="sched-cron"' in r.text
    assert "*/15 * * * 1-5" in r.text
