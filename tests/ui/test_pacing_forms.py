"""The "Throttling and retries" group of the environment and data connection forms."""

from __future__ import annotations

import re

import yaml
from conftest import TOKEN

from d365tool.config import (
    data_connections_path,
    get_data_connection,
    load_profiles,
    profiles_path,
)
from d365tool.ui import pacingform

ENV = {
    "csrf": TOKEN,
    "name": "contoso-prod",
    "kind": "dataverse",
    "auth": "azcli",
    "url": "https://contoso.crm.dynamics.com",
    "retention_days": "90",
}


def names(html: str) -> set[str]:
    return set(re.findall(r'name="(pacing_[a-z_]+)"', html))


def test_environment_form_shows_the_group_in_advanced(client):
    html = client.get("/connections/new").text
    adv = html.split('<span class="fsec-title">Advanced</span>', 1)[1]
    assert "Throttling and retries" in adv
    assert names(adv) == {f"pacing_{k}" for k in pacingform.BY_KEY}
    # each field shows for the products that use it
    assert 'data-when="kind=dataverse" for="pc-max-parallel"' not in html
    assert re.search(r'for="pc-max-parallel" data-when="kind=dataverse"', html)
    assert re.search(r'for="pc-batch-size" data-when="kind=dataverse fo bc"', html)
    assert "Empty: automatic. Starts at 4 at a time" in html
    assert 'max="52"' in html and 'max="1000"' in html


def test_environment_pacing_saves_to_the_profile(client):
    data = {
        **ENV,
        "pacing_max_parallel": "6",
        "pacing_adaptive": "fixed",
        "pacing_batch_size": "200",
        "pacing_requests_per_minute": "600",
        "pacing_max_retries": "",
        "pacing_outage_wait": "0",
    }
    r = client.post("/connections/add", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    p = load_profiles()["contoso-prod"].pacing
    assert p is not None
    assert p.model_dump(exclude_none=True) == {
        "max_parallel": 6,
        "adaptive": False,
        "batch_size": 200,
        "requests_per_minute": 600,
        "outage_wait": 0.0,
    }
    raw = yaml.safe_load(profiles_path().read_text(encoding="utf-8"))
    assert raw["profiles"]["contoso-prod"]["pacing"]["max_parallel"] == 6
    edit = client.get("/connections/contoso-prod/edit").text
    assert '<details class="fsec" open>' in edit
    assert 'name="pacing_max_parallel" type="number" min="1" max="52" step="1" ' in edit
    assert re.search(r'name="pacing_max_parallel"[^>]*value="6"', edit)
    assert re.search(r'name="pacing_outage_wait"[^>]*value="0"', edit)
    assert '<option value="fixed" selected>' in edit
    # clearing every field removes the block
    r = client.post(
        "/connections/contoso-prod/edit",
        data={k: v for k, v in ENV.items() if k != "name"},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    assert load_profiles()["contoso-prod"].pacing is None
    assert "pacing" not in profiles_path().read_text(encoding="utf-8")


def test_environment_pacing_validation(client):
    for field, value, msg in [
        ("pacing_max_parallel", "60", "Most requests at once: enter a whole number from 1 to 52."),
        ("pacing_batch_size", "0", "Rows per write batch: enter a whole number from 1 to 1,000."),
        ("pacing_requests_per_minute", "fast", "Requests per minute (cap): enter a whole number"),
        ("pacing_outage_wait", "-5", "Wait out an outage for (seconds): enter a number of seconds"),
    ]:
        r = client.post("/connections/add", data={**ENV, field: value})
        assert r.status_code == 400 and msg in r.text, (field, r.text[:200])
        # the typed value comes back
        assert f'value="{value}"' in r.text
    assert "contoso-prod" not in load_profiles()


def test_fields_a_product_does_not_use_are_ignored(client):
    data = {
        **ENV,
        "kind": "fo",
        "url": "https://contoso.operations.dynamics.com",
        "pacing_max_parallel": "8",
        "pacing_batch_size": "80",
    }
    r = client.post("/connections/add", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    p = load_profiles()["contoso-prod"].pacing
    assert p is not None and p.model_dump(exclude_none=True) == {"batch_size": 80}


def test_data_connection_form_shows_the_kinds_fields(client):
    http = client.get("/data-connections/new?kind=http").text
    assert "Throttling and retries" in http
    assert names(http) == {
        "pacing_requests_per_minute",
        "pacing_max_retries",
        "pacing_max_throttle_retries",
        "pacing_max_backoff",
        "pacing_outage_wait",
    }
    assert "Empty: the step&#39;s retries (3)" in http or "Empty: the step's retries (3)" in http
    pg = client.get("/data-connections/new?kind=postgres").text
    assert names(pg) == {"pacing_batch_size"}
    assert "Empty: 1,000 rows per insert" in pg
    for kind in ("sftp", "s3", "smtp", "sharepoint"):
        page = client.get(f"/data-connections/new?kind={kind}").text
        assert "Throttling and retries" not in page and not names(page), kind


def test_data_connection_pacing_round_trip(client):
    data = {
        "csrf": TOKEN,
        "name": "contoso-api",
        "kind": "http",
        "base_url": "https://api.contoso.com/v1",
        "http_auth": "none",
        "pacing_requests_per_minute": "120",
        "pacing_max_retries": "4",
        "pacing_batch_size": "999",  # not an http field: ignored
    }
    r = client.post("/data-connections/save", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    c = get_data_connection("contoso-api")
    assert c.pacing is not None
    assert c.pacing.model_dump(exclude_none=True) == {"requests_per_minute": 120, "max_retries": 4}
    raw = yaml.safe_load(data_connections_path().read_text(encoding="utf-8"))
    assert raw["connections"]["contoso-api"]["pacing"] == {
        "requests_per_minute": 120,
        "max_retries": 4,
    }
    edit = client.get("/data-connections/contoso-api/edit").text
    assert re.search(r'name="pacing_requests_per_minute"[^>]*value="120"', edit)
    bad = client.post(
        "/data-connections/save",
        data={**data, "editing": "contoso-api", "pacing_max_retries": "99"},
    )
    assert bad.status_code == 400
    assert "Retries after an error: enter a whole number from 0 to 50." in bad.text
    # empty fields: no pacing block
    plain = {k: v for k, v in data.items() if not k.startswith("pacing_")}
    r = client.post(
        "/data-connections/save", data={**plain, "editing": "contoso-api"}, follow_redirects=False
    )
    assert r.status_code == 303
    assert get_data_connection("contoso-api").pacing is None
    assert "pacing" not in data_connections_path().read_text(encoding="utf-8")


def test_field_help_popovers(client):
    html = client.get("/data-connections/new?kind=http").text
    assert 'aria-controls="fh-pc-requests-per-minute"' in html
    assert "/help/running-safely#pacing" in html
