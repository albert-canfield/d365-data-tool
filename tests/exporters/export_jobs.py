"""Synthetic jobs (contoso / new_ names) covering every construct the exporter maps."""

from __future__ import annotations

from d365tool.jobs import load_job

ACCOUNTS = """
job: contoso-accounts
description: Load Contoso accounts
vars:
  region: EMEA
  threshold: 100
sources:
  accounts_csv:
    type: csv
    path: ./accounts.csv
    encoding: cp1252
    trim: true
    columns: [account_ref, name, region, revenue]
  contacts:
    type: dataverse
    fetchxml: |-
      <fetch>
        <entity name="contact">
          <attribute name="contactid" />
          <attribute name="new_accountref" />
        </entity>
      </fetch>
    columns: [contactid, new_accountref]
  targets_xlsx:
    type: xlsx
    path: ./targets.xlsx
    sheet: Targets
    columns: [account_ref, target]
steps:
- name: emea
  sql: SELECT * FROM accounts_csv WHERE "region" = :region
- name: shaped
  sql: |-
    SELECT *,
           upper(trim("name")) AS "name_upper",
           "revenue" * 1.1 AS "revenue_up",
           CASE WHEN "revenue" > :threshold THEN 'big' ELSE 'small' END AS "size"
    FROM emea
- name: by_region
  sql: |-
    SELECT "region", count(*) AS "n", sum("revenue") AS "total"
    FROM accounts_csv
    GROUP BY "region"
- name: ordered
  sql: SELECT "account_ref", "name" FROM shaped ORDER BY "account_ref"
- name: sorted_targets
  sql: SELECT "account_ref", "target" FROM targets_xlsx ORDER BY "account_ref"
- name: joined
  sql: |-
    SELECT l."account_ref", l."name", r."target"
    FROM ordered l
    LEFT JOIN sorted_targets r
      ON l."account_ref" = r."account_ref"
- name: all_refs
  sql: |-
    SELECT "account_ref" AS "ref" FROM accounts_csv
    UNION ALL
    SELECT "new_accountref" AS "ref" FROM contacts
- name: ranked
  sql: |-
    SELECT "account_ref", row_number() OVER (ORDER BY "account_ref") AS "rn"
    FROM accounts_csv
destinations:
- name: account_upsert
  entity: account
  from: shaped
  when: '"size" = ''big'''
  action: upsert
  match:
    alternate_key: new_accountref
    key_name: new_accountref_key
  columns:
    new_accountref: account_ref
    name: name_upper
    revenue: revenue_up
  options:
    batch_size: 50
    concurrency: 8
    ignore_unchanged: true
    bypass: [custom_sync, power_automate]
    disable_plugins: true
    strip_invalid_chars: true
  errors:
    mode: redirect
  output:
    record_id: SavedRecordId
    is_new: IsNew
- entity: new_accountlog
  from: account_upsert
  action: create
  columns:
    new_accountid: SavedRecordId
    new_name: name
- type: csv
  from: account_upsert_errors
  path: ./errors.csv
  columns:
    ref: account_ref
    message: ErrorMessage
- type: xlsx
  from: joined
  path: ./joined.xlsx
  sheet: Out
  mode: append
  columns:
    Account: account_ref
    Target: target
- type: csv
  from: by_region
  path: ./regions.csv
  delimiter: ;
  encoding: utf-8-sig
  columns:
    region: region
    n: n
    total: total
- type: csv
  from: all_refs
  path: ./refs.csv
  columns:
    ref: ref
- type: csv
  from: ranked
  path: ./ranked.csv
  columns:
    account_ref: account_ref
    rn: rn
post:
- action: rename
  from: ./errors.csv
  to: ./errors-done.csv
  overwrite: true
"""

FOLLOWUP = """
job: contoso-followup
enabled: false
after: [contoso-accounts]
sources:
  stale:
    type: dataverse
    fetchxml: >-
      <fetch><entity name="new_accountlog"><attribute name="new_accountlogid" />
      </entity></fetch>
    columns: [new_accountlogid]
destinations:
- entity: new_accountlog
  from: stale
  action: delete
  match:
    primary_key: new_accountlogid
  columns:
    new_accountlogid: new_accountlogid
  errors:
    mode: ignore
todo:
- component: Cleanup
  kind: review
  reason: confirm which logs are stale
  original: |-
    statecode = 1
"""


def jobs():
    return [load_job(ACCOUNTS), load_job(FOLLOWUP)]


DATA = {
    "accounts_csv": [
        {"account_ref": "A1", "name": " alpha ", "region": "EMEA", "revenue": 150},
        {"account_ref": "A2", "name": "beta", "region": "EMEA", "revenue": 50},
        {"account_ref": "A3", "name": "gamma", "region": "APAC", "revenue": 500},
        {"account_ref": "A4", "name": "delta", "region": "EMEA", "revenue": 900},
    ],
    "contacts": [
        {"contactid": "00000000-0000-0000-0000-0000000000a1", "new_accountref": "A1"},
        {"contactid": "00000000-0000-0000-0000-0000000000a2", "new_accountref": "A9"},
    ],
    "targets_xlsx": [
        {"account_ref": "A1", "target": "10"},
        {"account_ref": "A4", "target": "40"},
    ],
    "stale": [{"new_accountlogid": "00000000-0000-0000-0000-0000000000b1"}],
}
