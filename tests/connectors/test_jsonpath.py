from __future__ import annotations

import pytest

from d365tool.connectors import jsonpath
from d365tool.connectors.secrets import expand, redact

DOC = {
    "data": {
        "items": [
            {"id": 1, "name": "Contoso", "address": {"city": "Leeds", "geo": {"lat": 1.5}}},
            {"id": 2, "name": "Fabrikam", "tags": ["a", "b"], "active": True},
        ]
    },
    "links": {"next": "/api/items?page=2"},
    "odd.key": {"v": 7},
}


def test_paths():
    assert jsonpath.parse_path("$.data.items[0].name") == ["data", "items", 0, "name"]
    assert jsonpath.select(DOC, "data.items[1].name") == "Fabrikam"
    assert jsonpath.select(DOC, "data.items[-1].id") == 2
    assert jsonpath.select(DOC, "data.items[*].id") == [1, 2]
    assert jsonpath.select(DOC, '"odd.key".v') == 7
    assert jsonpath.select(DOC, "data.missing.x") is None
    assert jsonpath.select(DOC, "") is DOC
    with pytest.raises(jsonpath.PathError):
        jsonpath.parse_path("data.[")


def test_records_and_flatten():
    recs = jsonpath.records(DOC, "data.items")
    assert len(recs) == 2
    assert jsonpath.records(DOC, "links") == [{"next": "/api/items?page=2"}]
    assert jsonpath.records({"v": [1, 2]}, "v") == [{"value": 1}, {"value": 2}]
    flat = jsonpath.flatten(recs[0])
    assert flat == {"id": 1, "name": "Contoso", "address_city": "Leeds", "address_geo_lat": 1.5}
    assert jsonpath.flatten(recs[0], ".", max_depth=1)["address.geo"] == '{"lat": 1.5}'
    cols, rows = jsonpath.table(recs)
    assert cols == ["id", "name", "address_city", "address_geo_lat", "tags", "active"]
    assert rows[1]["tags"] == '["a", "b"]' and rows[1]["active"] == 1
    assert rows[1]["address_city"] is None
    cols, rows = jsonpath.table(recs, columns=["ID", "name"])
    assert rows[0] == {"ID": 1, "name": "Contoso"}


def test_nest():
    assert jsonpath.nest({"a.b": 1, "a.c": 2, "d": 3}) == {"a": {"b": 1, "c": 2}, "d": 3}


def test_secret_expansion():
    vals = {"keychain:svc/api": "s3cret", "keychain:svc/pwd": "pw"}
    assert expand("Bearer ${keychain:svc/api}", vals.__getitem__) == "Bearer s3cret"
    assert expand("keychain:svc/api", vals.__getitem__) == "s3cret"
    assert expand("plain", vals.__getitem__) == "plain"
    assert redact("Server=x;PWD=pw;Database=y") == "Server=x;PWD=***;Database=y"
