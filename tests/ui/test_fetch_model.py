"""The builder's FetchXML model (static/fetchmodel.js): XML → model → XML keeps the query.

Runs the real script with Node.js when it is installed (skipped otherwise; the app itself
doesn't need Node)."""

from __future__ import annotations

import json
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml
from sql.fetchxml_compare import canonical

from d365tool.metadata.models import AttributeMeta, EntityMeta
from d365tool.ui.fetchcheck import check_fetch
from d365tool.ui.querytools import load_help, operator_specs

ROOT = Path(__file__).resolve().parents[2]
MODEL = ROOT / "src/d365tool/ui/static/fetchmodel.js"
HARNESS = Path(__file__).with_name("fetchmodel_harness.js")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")

EXTRA = [
    # options, hints and attributes the builder keeps as written
    """<fetch top="10" useraworderby="true" latematerialize="true" options="HashJoin,DisableRowGoal"
      datasource="retained"><entity name="account"><attribute name="name"/>
      <order attribute="name" entityname="c"/>
      <link-entity name="contact" from="parentcustomerid" to="accountid" alias="c"
        link-type="outer" visible="false" intersect="true">
        <attribute name="fullname"/></link-entity>
      <weird keep="me"><inner/></weird></entity></fetch>""",
    # values with attributes, valueof, uiname
    """<fetch><entity name="account"><filter type="or">
      <condition attribute="ownerid" operator="eq" value="00000000-0000-0000-0000-000000000001"
        uiname="Someone &amp; Co" uitype="systemuser"/>
      <condition attribute="industrycode" operator="in"><value>1</value><value>6</value></condition>
      <condition attribute="name" operator="ne" valueof="accountnumber"/>
      <condition attribute="createdon" operator="last-x-days" value="7"/>
      <condition attribute="ownerid" operator="eq-userid"/>
      <condition attribute="revenue" operator="between"><value>1</value><value>9</value></condition>
      <filter><condition attribute="name" operator="like" value="%&lt;x&gt;%"/></filter>
    </filter></entity></fetch>""",
    # aggregate with date grouping in UTC and distinct counts
    """<fetch aggregate="true" aggregatelimit="1000"><entity name="account">
      <attribute name="createdon" alias="y" groupby="true" dategrouping="year"
        usertimezone="false"/>
      <attribute name="accountid" alias="n" aggregate="countcolumn" distinct="true"/>
      <order alias="y" descending="true"/></entity></fetch>""",
]


def _golden() -> list[str]:
    out = []
    for folder in ("golden_fetch", "golden"):
        for p in sorted((ROOT / "tests/sql" / folder).glob("*.yaml")):
            case = yaml.safe_load(p.read_text(encoding="utf-8"))
            xml = case.get("fetchxml")
            if isinstance(xml, str) and "dml" not in case:
                out.append(xml)
    return out


def run_model(cases: list[str]) -> list[dict]:
    req = {"model": str(MODEL), "operators": load_help("fetchxml")["operators"], "cases": cases}
    done = subprocess.run(
        [NODE or "node", str(HARNESS)],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


def _normalised(xml: str) -> tuple:
    """Canonical form, with `false` flags dropped (the builder writes only true ones)."""
    kept = ("usertimezone", "visible")  # written back as given
    el = ET.fromstring(xml)
    for node in el.iter():
        for k in [k for k, v in node.attrib.items() if v.lower() == "false" and k not in kept]:
            del node.attrib[k]
    return canonical(ET.tostring(el, encoding="unicode"))


def test_round_trip_keeps_every_query():
    cases = _golden() + EXTRA
    assert len(cases) > 100
    for xml, got in zip(cases, run_model(cases), strict=True):
        assert "error" not in got, (got, xml)
        assert _normalised(got["xml"]) == _normalised(xml), (xml, got["xml"])
        assert got["again"] == got["xml"]


def test_kept_elements_and_escaping():
    got = run_model(EXTRA[:2])
    assert '<weird keep="me">' in got[0]["xml"] and 'visible="false"' in got[0]["xml"]
    assert 'uiname="Someone &amp; Co"' in got[1]["xml"]
    assert 'value="%&lt;x&gt;%"' in got[1]["xml"]


def test_parse_errors_are_reported():
    got = run_model(["<fetch><entity", "<query/>", "<fetch/>"])
    assert "Not well-formed" in got[0]["error"]
    assert "<fetch>" in got[1]["error"]
    assert "no <entity>" in got[2]["error"]


SURCHARGE = (ROOT / "tests/sql/golden_fetch/001_subscription_surcharge.yaml").read_text(
    encoding="utf-8"
)


def _metas() -> dict[str, EntityMeta]:
    def ent(name: str, *attrs: tuple[str, str]) -> EntityMeta:
        a = {n: AttributeMeta(logical_name=n, attribute_type=t) for n, t in attrs}
        a[f"{name}id"] = AttributeMeta(logical_name=f"{name}id", attribute_type="Uniqueidentifier")
        return EntityMeta(
            logical_name=name,
            entity_set_name=name + "s",
            primary_id_attribute=f"{name}id",
            attributes=a,
        )

    return {
        "contoso_subscription": ent("contoso_subscription", ("statecode", "State")),
        "contoso_subscriptionline": ent(
            "contoso_subscriptionline",
            ("statecode", "State"),
            ("contoso_subscription", "Lookup"),
            ("contoso_product", "Lookup"),
            ("contoso_unitprice", "Money"),
        ),
        "product": ent("product", ("name", "String")),
    }


def test_checker_paths_point_at_builder_nodes():
    xml = yaml.safe_load(SURCHARGE)["fetchxml"].replace(
        '<condition attribute="name" operator="like"', '<condition attribute="nope" operator="like"'
    )
    got = run_model([xml])[0]
    res = check_fetch(got["xml"], _metas(), operator_specs())
    paths = {p for p in got["paths"].values()}
    bad = [f for f in res.findings if "nope" in f.message]
    assert len(bad) == 2
    assert all(f.path in paths for f in bad)
    nodes = {v: k for k, v in got["paths"].items()}
    assert all(not nodes[f.path].endswith((".cols", ".sort")) for f in bad)
