"""Job-file side of the Dataverse destination options: mapping into the write spec and
validation."""

from __future__ import annotations

import pytest
from connfixtures import metadata

from d365tool.jobs import load_job
from d365tool.jobs.mapping import build_write_mapping
from d365tool.jobs.validate import validate_job
from d365tool.write import timezone as tzmod

JOB = """
job: contacts
sources:
  input: {type: csv, path: contacts.csv}
destinations:
  - entity: contact
    from: input
    action: upsert
    match: {duplicate_rule: Contacts with the same e-mail, on_none: create}
    options:
      impersonate: 'email:ana@contoso.com'
      input_time_zone: Europe/London
      duplicate_detection: true
"""


def test_options_reach_the_write_spec():
    d = load_job(JOB).destinations[0]
    wm = build_write_mapping(d, ["emailaddress1", "lastname"])
    o = wm.spec.options
    assert o.impersonate == "email:ana@contoso.com"
    assert o.input_time_zone == "Europe/London"
    assert o.duplicate_detection is True
    assert wm.spec.match.duplicate_rule == "Contacts with the same e-mail"
    assert wm.spec.match.on_none == "create"
    assert not wm.warnings  # duplicate_detection is supported now
    assert wm.spec.bypass_headers()["MSCRM.SuppressDuplicateDetection"] == "false"


def test_party_mode_reaches_the_field_settings():
    job = JOB.replace(
        "    options:",
        "    columns:\n      cc: {column: copy_to, party_mode: append}\n    options:",
    )
    d = load_job(job).destinations[0]
    wm = build_write_mapping(d, ["emailaddress1", "lastname", "copy_to"])
    assert wm.spec.fields["cc"].party_mode == "append"
    assert wm.spec.fields["cc"].column == "copy_to"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("input_time_zone: Europe/London", "input_time_zone: Mars Base"),
        ("impersonate: 'email:ana@contoso.com'", "impersonate: ana"),
        ("match: {duplicate_rule: Contacts with the same e-mail, on_none: create}",
         "match: {duplicate_rule: x, fields: [lastname]}"),
    ],
)  # fmt: skip
def test_invalid_options_are_refused(change, message):
    with pytest.raises(ValueError):
        load_job(JOB.replace(change, message))


async def test_validate_reports_missing_time_zone_data_and_defers_the_rule(tmp_path, monkeypatch):
    (tmp_path / "contacts.csv").write_text("emailaddress1,lastname\na@contoso.com,x\n")

    def missing(name):
        from zoneinfo import ZoneInfoNotFoundError

        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(tzmod, "ZoneInfo", missing)
    m = metadata()

    async def entity_of(name):
        try:
            return m.get_entity(name)
        except KeyError:
            return None

    findings = await validate_job(load_job(JOB), base_dir=tmp_path, entity_of=entity_of)
    msgs = [(f.level, f.message) for f in findings]
    assert any(lvl == "error" and "fixed offset" in msg for lvl, msg in msgs), msgs
    assert any("checked at run time" in msg for _, msg in msgs), msgs
