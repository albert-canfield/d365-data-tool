"""Renaming a node keeps the page link valid, and a stale link still opens the job."""

from __future__ import annotations

from conftest import TOKEN
from designer_fixtures import CHAINED, PEOPLE_CSV, write

HX = {"X-CSRF-Token": TOKEN, "HX-Request": "true"}


def test_rename_updates_the_page_link_and_stale_links_still_open(client, jobs_dir):
    write(jobs_dir, "data/people.csv", PEOPLE_CSV)
    write(jobs_dir, "people.yaml", CHAINED)
    form = {
        "csrf": TOKEN,
        "name": "contacts_in",
        "type": "csv",
        "f.path": "data/people.csv",
        "f.delimiter": ",",
        "f.encoding": "utf-8",
    }
    r = client.post("/jobs/node?job=people.yaml&node=source:people", data=form, headers=HX)
    assert r.status_code == 200
    assert "node=source%3Acontacts_in" in r.headers.get("HX-Replace-Url", "")

    stale = client.get("/jobs/edit?job=people.yaml&node=source:people&profile=dev")
    assert stale.status_code == 200
    assert "No node source" not in stale.text
