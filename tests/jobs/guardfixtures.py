"""Price jobs for the guard tests: the `Accounts` fake of `applyfixtures` (credit limits
read with FetchXML, written through `$batch` or UpdateMultiple) with a job that sets each
account's new limit from a CSV of proposed limits."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from d365tool.jobs import load_job
from d365tool.jobs.models import Job

PROPOSED = """name,newlimit,quantity
Contoso A,1050,2
Contoso B,3000,1
Contoso C,2900,4
"""


def job_yaml(guards: list[dict[str, Any]], *, action: str = "update", extra: str = "") -> str:
    base = {
        "job": "price-guard",
        "profile": "dev",
        "sources": {
            "accounts": {
                "type": "dataverse",
                "fetchxml": (
                    "<fetch><entity name='account'><attribute name='accountid'/>"
                    "<attribute name='name'/><attribute name='creditlimit'/></entity></fetch>"
                ),
            },
            "proposed": {"type": "csv", "path": "proposed.csv"},
        },
        "steps": [
            {
                "name": "planned",
                "sql": "SELECT a.accountid, a.name, p.newlimit, p.quantity FROM accounts a "
                "JOIN proposed p ON p.name = a.name ORDER BY a.name",
            }
        ],
        "destinations": [
            {
                "name": "prices",
                "entity": "account",
                "from": "planned",
                "action": action,
                "match": {"primary_key": "accountid"},
                "columns": {"accountid": "accountid", "creditlimit": "newlimit"},
                "options": {"batch_size": 1, "concurrency": 1},
                "errors": {"mode": "redirect"},
                "guards": guards,
            }
        ],
    }
    if action == "create":
        base["destinations"][0]["match"] = {}
        base["destinations"][0]["columns"] = {"name": "name", "creditlimit": "newlimit"}
    return yaml.safe_dump(base, sort_keys=False) + extra


def price_job(tmp_path: Path, guards: list[dict[str, Any]], **kw: Any) -> Job:
    (tmp_path / "proposed.csv").write_text(kw.pop("proposed", PROPOSED), encoding="utf-8")
    return load_job(job_yaml(guards, **kw))
