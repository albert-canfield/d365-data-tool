from __future__ import annotations

import pytest
from connfixtures import contact
from typer.testing import CliRunner

from d365tool.cli import app, jobnew
from d365tool.jobs import load_job
from d365tool.jobs.models import ColumnMap, DataverseSource
from d365tool.jobs.runner import delta_key
from d365tool.store import open_store


def test_copy_by_primary_key_keeps_ids_and_lookups():
    job, notes = jobnew.build_copy_job(
        contact(), entity="contact", from_profile="uat", to_profile="dev"
    )
    assert job.profile == "dev"
    src = job.sources["source_rows"]
    assert isinstance(src, DataverseSource) and src.profile == "uat"
    assert '<attribute name="contactid" />' in src.fetchxml
    dest = job.destinations[0]
    assert dest.action == "upsert" and dest.match.primary_key == "contactid"
    cols = dest.columns
    assert cols["contactid"] == "contactid" and cols["new_accountid"] == "new_accountid"
    assert cols["parentcustomerid"] == ColumnMap(
        column="parentcustomerid", target_from="parentcustomeridtype"
    )
    for skipped in ("createdon", "statecode", "ownerid", "owneridtype", "entityimage"):
        assert skipped not in cols
    assert any("must exist in the target" in n for n in notes)
    assert job.problems() == []


def test_copy_by_alternate_key_with_fetchxml_filter():
    fx = (
        '<fetch><entity name="contact"><all-attributes/>'
        '<filter><condition attribute="statecode" operator="eq" value="0"/></filter>'
        "</entity></fetch>"
    )
    job, _ = jobnew.build_copy_job(
        contact(),
        entity="contact",
        from_profile="uat",
        to_profile="dev",
        fetchxml=fx,
        key="new_contact_email",
    )
    dest = job.destinations[0]
    assert dest.match.alternate_key == "emailaddress1"
    assert dest.match.key_name == "new_contact_email"
    assert "contactid" not in dest.columns
    fetch = job.sources["source_rows"].fetchxml
    assert "all-attributes" not in fetch and 'operator="eq"' in fetch


def test_copy_errors():
    with pytest.raises(ValueError, match="no alternate key 'nope'"):
        jobnew.build_copy_job(
            contact(), entity="contact", from_profile="a", to_profile="b", key="nope"
        )
    with pytest.raises(ValueError, match="pass --columns"):
        jobnew.build_copy_job(None, entity="contact", from_profile="a", to_profile="b")
    with pytest.raises(ValueError, match="not 'contact'"):
        jobnew.build_copy_job(
            contact(),
            entity="contact",
            from_profile="a",
            to_profile="b",
            fetchxml="<fetch><entity name='account'/></fetch>",
        )


def test_cli_writes_a_valid_job(tmp_path, monkeypatch):
    async def fake_meta(profile, entity):
        assert (profile, entity) == ("uat", "contact")
        return contact()

    monkeypatch.setattr(jobnew, "_load_meta", fake_meta)
    out = tmp_path / "copy.yaml"
    args = ["job", "new", "copy", "--from-profile", "uat", "--to-profile", "dev"]
    res = CliRunner().invoke(app, [*args, "--entity", "contact", "--out", str(out)])
    assert res.exit_code == 0, res.output
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Copies contact from profile 'uat' to 'dev'.")
    assert load_job(out).destinations[0].entity == "contact"
    res = CliRunner().invoke(app, [*args, "--entity", "contact", "--out", str(out)])
    assert res.exit_code == 1 and "exists" in res.output

    off = tmp_path / "offline.yaml"
    res = CliRunner().invoke(
        app,
        [*args, "-e", "contact", "--offline", "--columns", "firstname,lastname", "-o", str(off)],
    )
    assert res.exit_code == 0, res.output
    assert list(load_job(off).destinations[0].columns) == ["contactid", "firstname", "lastname"]


def test_reset_tracking(tmp_path, monkeypatch):
    job = tmp_path / "sync.yaml"
    job.write_text(
        "job: sync\nprofile: dev\nsources:\n  c: {type: dataverse_changes, entity: contact}\n"
        "  d: {type: dataverse_changes, entity: contact, profile: uat}\n",
        encoding="utf-8",
    )
    from d365tool.config import Profile, save_profiles

    save_profiles({"dev": Profile(url="https://org.crm.dynamics.com")})
    with open_store("dev") as store:
        store.kv_set(delta_key("dev", "sync", "c"), "x")
        store.kv_set(delta_key("uat", "sync", "d"), "y")
    res = CliRunner().invoke(app, ["job", "reset-tracking", str(job), "--source", "c"])
    assert res.exit_code == 0, res.output
    with open_store("dev") as store:
        assert store.kv_get(delta_key("dev", "sync", "c")) is None
        assert store.kv_get(delta_key("uat", "sync", "d")) == "y"
    res = CliRunner().invoke(app, ["job", "reset-tracking", str(job)])
    assert res.exit_code == 0
    with open_store("dev") as store:
        assert store.kv_get(delta_key("uat", "sync", "d")) is None


def test_reset_tracking_clears_net_changes_snapshots(tmp_path):
    job = tmp_path / "products.yaml"
    job.write_text(
        "job: products\nprofile: dev\nsources:\n  p: {type: csv, path: p.csv}\n"
        "steps:\n  - name: changes\n"
        "    transform: {type: net_changes, input: p, keys: [sku]}\n",
        encoding="utf-8",
    )
    from d365tool.config import Profile, save_profiles

    save_profiles({"dev": Profile(url="https://org.crm.dynamics.com")})
    with open_store("dev") as store:
        store.save_snapshot("products:changes", [[("a", None, "h")]])
        assert store.snapshot_info("products:changes") is not None
    res = CliRunner().invoke(app, ["job", "reset-tracking", str(job), "--source", "changes"])
    assert res.exit_code == 0, res.output
    with open_store("dev") as store:
        assert store.snapshot_info("products:changes") is None
    res = CliRunner().invoke(app, ["job", "reset-tracking", str(job), "--source", "nope"])
    assert res.exit_code != 0
