"""Generic jobs and files for the designer tests."""

from __future__ import annotations

import time
from pathlib import Path

CHAINED = """\
# Contoso nightly people load
job: contoso-people
profile: dev   # the dev profile
description: Load people from the HR export
sources:
  people:
    type: csv
    path: data/people.csv
  # existing accounts, only those the file mentions
  accounts:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="account">
          <attribute name="accountid" />
          <attribute name="accountnumber" />
        </entity>
      </fetch>
    key_filter: {attribute: accountnumber, from: clean, column: company_no}
steps:
- name: clean
  sql: SELECT trim(first) AS firstname, trim(last) AS lastname, company_no FROM people
- name: joined
  sql: |-
    SELECT c.*, a.accountid
    FROM clean c
    LEFT JOIN accounts a ON a.accountnumber = c.company_no
destinations:
- name: load_contacts
  entity: contact
  from: joined
  action: create
  columns:
    lastname: lastname
  errors: {mode: redirect}
- type: csv
  description: Failed rows
  from: load_contacts_errors
  path: out/failed.csv
- type: csv
  description: Created ids
  from: load_contacts
  path: out/created.csv
"""

PEOPLE_CSV = "first,last,company_no\nAda , Lovelace,C001\nGrace,Hopper ,C002\n"

LOAD_CSV = (
    "LastName,Gender,Birthday,Notes\n"
    "Lovelace,Female,1815-12-10,first\n"
    "Hopper,Female,1906-12-09,second\n"
    "Turing,Robot,1912-06-23,third\n"
)

SIMPLE = """\
job: contoso-load
profile: dev
sources:
  input:
    type: csv
    path: data/load.csv
destinations:
- description: Load contacts
  entity: contact
  from: input
  action: create
  columns: {}
"""


def write(jobs: Path, name: str, text: str) -> Path:
    p = jobs / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")
    return p


def wait_task(client, task_id: str, timeout: float = 20) -> str:
    """Poll the task fragment until it stops polling; returns the final HTML."""
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/jobs/task/{task_id}")
        assert r.status_code == 200
        if 'hx-trigger="every 1s"' not in r.text:
            return r.text
        time.sleep(0.05)
    raise AssertionError("task did not finish")
