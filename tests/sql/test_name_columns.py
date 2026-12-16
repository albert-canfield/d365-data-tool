"""Display-text (`<column>name`) columns, choice sorting and other translator fixes the
golden suite brought up."""

from __future__ import annotations

import pytest

from d365tool import fetchpaging
from d365tool.query_runner import single_target_refs
from d365tool.sql import BindError, UnsupportedSqlError, parse_dml, translate


def test_name_column_is_ambiguous_across_tables(metadata):
    with pytest.raises(BindError, match="Ambiguous column 'statecodename'"):
        translate(
            "SELECT statecodename FROM contact c "
            "JOIN account a ON c.parentcustomerid = a.accountid",
            metadata,
        )


def test_unknown_label_on_a_name_column_runs_locally(metadata):
    q = translate(
        "SELECT title FROM incident WHERE statecodename = 'Gone'", metadata, allow_local=True
    )
    assert q.local_remainder is not None
    assert "statecodename = 'Gone'" in q.local_remainder.tsql
    with pytest.raises(UnsupportedSqlError):
        translate("SELECT title FROM incident WHERE statecodename = 'Gone'", metadata)


def test_lookup_name_in_where_runs_locally(metadata):
    with pytest.raises(UnsupportedSqlError, match="parentcustomeridname"):
        translate("SELECT fullname FROM contact WHERE parentcustomeridname = 'Contoso'", metadata)


def test_name_column_in_group_by_runs_locally(metadata):
    with pytest.raises(UnsupportedSqlError):
        translate(
            "SELECT industrycodename, COUNT(*) FROM account GROUP BY industrycodename", metadata
        )


def test_sorting_on_a_choice_value_and_another_label_runs_locally(metadata):
    sql = "SELECT title FROM incident ORDER BY prioritycode, statecodename"
    with pytest.raises(UnsupportedSqlError, match="value and another's label"):
        translate(sql, metadata)
    q = translate(sql, metadata, allow_local=True)
    assert q.local_remainder is not None


def test_order_by_a_selected_name_column_alias(metadata):
    q = translate("SELECT industrycodename AS ind FROM account ORDER BY ind DESC", metadata)
    assert "useraworderby" not in q.fetchxml
    assert '<order attribute="industrycode" descending="true" />' in q.fetchxml
    assert q.odata is None


def test_star_maps_name_attributes_to_display_text():
    from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata

    attrs = [
        AttributeMeta(logical_name="thingid", attribute_type="Uniqueidentifier"),
        AttributeMeta(logical_name="ownerid", attribute_type="Owner", targets=["systemuser"]),
        AttributeMeta(logical_name="owneridname", attribute_type="String"),
        AttributeMeta(logical_name="statecode", attribute_type="State"),
        AttributeMeta(logical_name="statecodename", attribute_type="Virtual"),
    ]
    meta = InMemoryMetadata(
        [
            EntityMeta(
                logical_name="thing",
                entity_set_name="things",
                primary_id_attribute="thingid",
                attributes={a.logical_name: a for a in attrs},
            )
        ]
    )
    q = translate("SELECT * FROM thing", meta)
    keys = {c.name: c.fetch_key for c in q.columns}
    assert keys["owneridname"] == "_ownerid_value" + fetchpaging.FORMATTED
    assert "statecodename" not in keys, "virtual columns stay out of SELECT *"
    q = translate("SELECT owneridname, statecodename FROM thing", meta)
    assert [c.fetch_key for c in q.columns] == [
        "_ownerid_value" + fetchpaging.FORMATTED,
        "statecode" + fetchpaging.FORMATTED,
    ]
    assert "owneridname" not in q.fetchxml


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT TOP 3 WITH TIES name FROM account ORDER BY revenue",
        "SELECT TOP 10 PERCENT name FROM account",
    ],
)
def test_top_with_ties_or_percent_is_refused_clearly(metadata, sql):
    with pytest.raises(UnsupportedSqlError, match="PERCENT / WITH TIES is not supported"):
        translate(sql, metadata, allow_local=True)


def test_update_top(metadata):
    stmt = parse_dml("UPDATE TOP (5) incident SET title = 'x' WHERE statecode = 0", metadata)
    assert stmt.read_sql.startswith("SELECT TOP 5 incident.incidentid")
    assert translate(stmt.read_sql, metadata, allow_local=True).local_remainder is not None


def test_raw_choice_sort_keeps_values_when_paged_locally(metadata):
    xml = translate(
        "SELECT c.fullname, c.statecode, a.name FROM contact c "
        "JOIN account a ON c.parentcustomerid = a.accountid ORDER BY c.statecode, a.name",
        metadata,
    ).fetchxml
    assert 'useraworderby="true"' in xml
    plan = fetchpaging.plan_paging(xml, metadata.get_entity)
    assert plan is not None
    assert plan.label_sorted == set(), "useraworderby sorts choices on their values"
    plan = fetchpaging.plan_paging(xml.replace(' useraworderby="true"', ""), metadata.get_entity)
    assert plan is None or plan.label_sorted == {"statecode"}


def test_insert_select_fills_the_target_of_a_single_target_lookup(metadata):
    stmt = parse_dml(
        "INSERT INTO contact (lastname, parentcustomerid) "
        "SELECT companyname, parentaccountid FROM lead WHERE statecode = 1",
        metadata,
    )
    read = translate(stmt.read_sql, metadata)
    rows = [
        {"lastname": "A", "parentcustomerid": "11111111-1111-1111-1111-111111111111"},
        {"lastname": "B", "parentcustomerid": None},
    ]
    single_target_refs(stmt, read.columns, metadata, rows)
    assert rows[0]["parentcustomerid"] == "account:11111111-1111-1111-1111-111111111111"
    assert rows[1]["parentcustomerid"] is None
