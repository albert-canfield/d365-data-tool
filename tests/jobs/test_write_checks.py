"""Before writing, numbers are checked against the decimals their column keeps; after a real
run writes, the records are read back and compared with what was sent."""

from __future__ import annotations

import csv
import json
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
import respx
from openpyxl import load_workbook
from pydantic import ValidationError
from rich.console import Console

from d365tool.client import DataverseClient
from d365tool.config import AuthMode, Profile
from d365tool.jobs import load_job, reviewed
from d365tool.jobs.readme import needs_look
from d365tool.jobs.report import print_report
from d365tool.jobs.runner import RunOptions, run_job
from d365tool.metadata.models import AttributeMeta, EntityMeta, InMemoryMetadata
from d365tool.store import Store

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from write.batchfake import parse_parts, respond  # noqa: E402

URL = "https://contoso.crm.dynamics.com"
API = URL + "/api/data/v9.2/"
L1, L2, L3 = (f"1111111{n}-0000-0000-0000-000000000000" for n in (1, 2, 3))
STOP = (
    "x_price keeps 2 decimals in this environment; 1 row has more (2.226 would be stored as "
    "2.23); x_total keeps 2 decimals in this environment; 1 row has more (7.125 would be "
    "stored as 7.13). Round the values in the job, or change the field's precision in "
    "Dynamics (options: precision: round rounds them before writing, precision: warn writes "
    "them as they are)."
)

JOB = """\
job: line-prices
profile: dev
sources:
  input:
    type: csv
    path: ./lines.csv
destinations:
- name: fix_lines
  entity: x_line
  from: input
  action: update
  match: {primary_key: x_lineid}
  columns:
    x_lineid: id
    x_price: price
    x_total: total
"""


def entity(known: bool = True) -> EntityMeta:
    def money(name: str, source: int, places: int) -> AttributeMeta:
        if not known:
            return AttributeMeta(logical_name=name, attribute_type="Money")
        return AttributeMeta(
            logical_name=name,
            attribute_type="Money",
            precision=places,
            precision_source=source,
        )

    attrs = [
        AttributeMeta(logical_name="x_lineid", attribute_type="Uniqueidentifier"),
        AttributeMeta(logical_name="x_name", attribute_type="String", is_primary_name=True),
        money("x_price", 0, 2),
        # The record currency's precision: the organization's currency decimal precision.
        money("x_total", 2, 4),
    ]
    return EntityMeta(
        logical_name="x_line",
        entity_set_name="x_lines",
        primary_id_attribute="x_lineid",
        primary_name_attribute="x_name",
        attributes={a.logical_name: a for a in attrs},
        numeric_details=known,
    )


def _round(v: Any) -> float:
    return float(Decimal(str(v)).quantize(Decimal("0.01"), ROUND_HALF_UP))


class Lines:
    """The fake service: it keeps what is written, rounding money to 2 decimals as
    Dataverse does, and counts the reads after the first write."""

    def __init__(self) -> None:
        self.rows = {
            rid: {
                "x_lineid": rid,
                "x_name": f"Line {n}",
                "x_price": 1.0,
                "x_total": 1.0,
                "versionnumber": 1,
            }
            for n, rid in enumerate((L1, L2, L3), start=1)
        }
        self.targets: list[dict[str, Any]] = []
        self.reads_after = 0
        self.org_reads = 0
        self.fail_after_write = False

    def install(self, router: Any) -> None:
        router.get(API + "x_lines").mock(side_effect=self.read)
        router.get(API + "organizations").mock(side_effect=self.org)
        router.post(API + "x_lines/Microsoft.Dynamics.CRM.UpdateMultiple").mock(
            side_effect=self.update
        )
        router.post(API + "$batch").mock(side_effect=self.batch)

    def _store(self, rid: str, values: dict[str, Any]) -> None:
        self.targets.append({"x_lineid": rid, **values})
        row = self.rows[rid]
        for k, v in values.items():
            if not k.startswith("@"):
                row[k] = _round(v) if k in ("x_price", "x_total") else v
        row["versionnumber"] += 1

    def batch(self, request: httpx.Request) -> httpx.Response:
        answers: list[Any] = []
        for p in parse_parts(request):
            rid = p.path.split("(", 1)[1].rstrip(")")
            self._store(rid, p.body)
            answers.append((204, {}, None))
        return respond(answers)

    def org(self, request: httpx.Request) -> httpx.Response:
        self.org_reads += 1
        return httpx.Response(
            200, json={"value": [{"pricingdecimalprecision": 4, "currencydecimalprecision": 2}]}
        )

    def read(self, request: httpx.Request) -> httpx.Response:
        if self.targets:
            self.reads_after += 1
            if self.fail_after_write:
                return httpx.Response(400, json={"error": {"message": "read refused"}})
        root = ET.fromstring(request.url.params["fetchXml"])
        cond = root.find(".//condition[@operator='in']")
        values = cond.findall("value") if cond is not None else []
        wanted = {(v.text or "").lower() for v in values}
        out = [
            {**r, "@odata.etag": f'W/"{r["versionnumber"]}"'}
            for rid, r in self.rows.items()
            if rid in wanted
        ]
        return httpx.Response(200, json={"value": out})

    def update(self, request: httpx.Request) -> httpx.Response:
        for t in json.loads(request.content)["Targets"]:
            self._store(t["x_lineid"], {k: v for k, v in t.items() if k != "x_lineid"})
        return httpx.Response(204)


class Tokens:
    async def get_token(self) -> str:
        return "tok"

    def invalidate(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.fixture
def fake():
    dv = Lines()
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        dv.install(router)
        yield dv


@pytest.fixture
def work(tmp_path):
    d = tmp_path / "work"
    d.mkdir()
    with (d / "lines.csv").open("w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(
            [["id", "price", "total"], [L1, "2.226", "10.5"], [L2, "3.5", "7.125"], [L3, "1", "2"]]
        )
    return d


async def run(job_text: str, work: Path, tmp_path: Path, *, known: bool = True, **kw: Any):
    async def sleep(s: float) -> None:
        pass

    prof = Profile(url=URL, auth=AuthMode.AZCLI, allow_writes=True)
    client = DataverseClient(prof, token_provider=Tokens(), sleep=sleep, http2=False)
    store = Store(tmp_path / "store.sqlite")
    try:
        return await run_job(
            load_job(job_text),
            profile_name="dev",
            profile=prof,
            store=store,
            client=client,
            options=RunOptions(base_dir=work, log_root=tmp_path / "logs", **kw),
            metadata=InMemoryMetadata([entity(known)]),
        )
    finally:
        store.close()
        await client.aclose()


def with_options(**opts: Any) -> str:
    inner = ", ".join(f"{k}: {json.dumps(v)}" for k, v in opts.items())
    return JOB + f"  options: {{{inner}}}\n"


def readme_rows(path: str) -> list[list[Any]]:
    ws = load_workbook(path)["Read me"]
    return [list(r) for r in ws.iter_rows(values_only=True)]


def by_id(change_file: str) -> dict[str, dict[str, str]]:
    with open(change_file, encoding="utf-8", newline="") as fh:
        return {r["x_lineid"]: r for r in csv.DictReader(fh)}


# before writing


async def test_a_dry_run_says_a_real_run_would_stop_and_shows_the_stored_values(
    fake, work, tmp_path
):
    rep = await run(JOB, work, tmp_path, dry_run=True)
    assert rep.status == "planned", rep.errors
    assert fake.targets == [] and fake.org_reads == 1
    d = rep.destinations[0]
    assert d.precision_stop and d.precision_mode == "stop"
    assert f"a real run would stop: {STOP}" in d.warnings
    assert [f["field"] for f in d.precision] == ["x_price", "x_total"]
    assert d.precision[0] == {
        "field": "x_price",
        "decimals": 2,
        "rows": 1,
        "examples": [["2.226", "2.23"]],
    }
    rows = by_id(d.change_file)
    assert rows[L1]["x_price"] == "2.23" and "x_price 2.226 is stored as 2.23" in rows[L1]["note"]
    assert rows[L2]["x_total"] == "7.13" and "x_total 7.125 is stored as 7.13" in rows[L2]["note"]
    assert rows[L3]["x_price"] == "1" and "stored as" not in rows[L3]["note"]
    # The review's "(will be)" is the value as Dynamics stores it.
    ws = load_workbook(rep.review_file)["x_line"]
    head, *lines = [list(r) for r in ws.iter_rows(values_only=True)]
    line = next(r for r in lines if r[head.index("x_lineid")] == L1)
    assert line[head.index("x_price (will be)")] == "2.23"
    assert line[head.index("x_price (was)")] == "1.0"
    looked = [r for r in readme_rows(rep.review_file) if r[0] == "Field precision"]
    assert [r[:5] for r in looked] == [
        ["Field precision", "fix_lines: x_price", "stop", "a real run stops here", 1],
        ["Field precision", "fix_lines: x_total", "stop", "a real run stops here", 1],
    ]
    assert looked[0][5].startswith(
        "x_price keeps 2 decimals in this environment; 1 row has more (2.226 would be stored "
        "as 2.23)."
    )
    assert all(needs_look(r) for r in looked)
    # The dry run can't be applied.
    with Store(tmp_path / "store.sqlite") as store:
        why = reviewed.can_apply(store, store.get_run(rep.run_id), 24)
    assert why == "numbers with more decimals than their column keeps stop the dry run"


async def test_a_real_run_stops_before_sending_anything(fake, work, tmp_path):
    rep = await run(JOB, work, tmp_path)
    assert rep.status == "failed"
    assert fake.targets == []
    d = rep.destinations[0]
    assert d.precision_stop and d.errors == [STOP]
    assert rep.errors == [f"fix_lines: {STOP}"]
    log = (Path(rep.log_dir) / "run.log").read_text("utf-8")
    assert f"error: fix_lines: {STOP}" in log


async def test_warn_writes_the_values_as_given_and_the_read_back_allows_the_rounding(
    fake, work, tmp_path
):
    rep = await run(with_options(precision="warn"), work, tmp_path)
    assert rep.status == "ok", rep.errors
    sent = {t["x_lineid"]: t for t in fake.targets}
    assert sent[L1]["x_price"] == 2.226 and sent[L2]["x_total"] == 7.125
    d = rep.destinations[0]
    assert not d.precision_stop
    assert any(
        w.startswith("x_price keeps 2 decimals in this environment; 1 row has more, written as")
        for w in d.warnings
    )
    assert d.read_back["verified"] == 3 and d.read_back["differ"] == 0
    assert rep.stored_differently == 0 and fake.reads_after == 1
    log = (Path(rep.log_dir) / "run.log").read_text("utf-8")
    assert "fix_lines: read back: verified 3, differ 0" in log


async def test_round_rounds_half_up_before_writing(fake, work, tmp_path):
    rep = await run(with_options(precision="round"), work, tmp_path)
    assert rep.status == "ok", rep.errors
    sent = {t["x_lineid"]: t for t in fake.targets}
    assert sent[L1]["x_price"] == 2.23 and sent[L2]["x_total"] == 7.13
    assert sent[L3]["x_price"] == 1
    d = rep.destinations[0]
    assert any("rounded half up to 2 decimals before writing" in w for w in d.warnings)
    assert d.read_back == {
        "verified": 3,
        "differ": 0,
        "not_found": 0,
        "error": None,
        "file": None,
        "examples": [],
    }


async def test_a_dry_run_with_round_shows_the_rounded_value(fake, work, tmp_path):
    rep = await run(with_options(precision="round"), work, tmp_path, dry_run=True)
    d = rep.destinations[0]
    assert not d.precision_stop and rep.status == "planned"
    rows = by_id(d.change_file)
    assert rows[L1]["x_price"] == "2.23"
    assert "x_price rounded from 2.226 to 2.23" in rows[L1]["note"]
    looked = [r for r in readme_rows(rep.review_file) if r[0] == "Field precision"]
    assert looked[0][2:5] == ["round", "rounded", 1]


# after writing


async def test_records_stored_differently_are_reported(fake, work, tmp_path):
    # Without the columns' precision nothing is checked before writing; Dynamics rounds.
    rep = await run(JOB, work, tmp_path, known=False)
    assert rep.status == "ok", rep.errors
    assert fake.org_reads == 0
    d = rep.destinations[0]
    assert d.precision == [] and d.read_back["verified"] == 1 and d.read_back["differ"] == 2
    assert rep.stored_differently == 2
    assert "fix_lines: 2 records stored differently than sent" in rep.warnings
    assert any(w.startswith("2 records stored differently than sent") for w in d.warnings)
    log = (Path(rep.log_dir) / "run.log").read_text("utf-8")
    assert "fix_lines: read back: verified 1, differ 2" in log
    assert "finished: ok, warning: 2 records stored differently than sent" in log
    with open(d.read_back["file"], encoding="utf-8", newline="") as fh:
        lines = list(csv.reader(fh))
    assert lines == [
        ["row", "record", "column", "sent", "stored"],
        ["1", L1, "x_price", "2.226", "2.23"],
        ["2", L2, "x_total", "7.125", "7.13"],
    ]
    # A real run without change files still gets a workbook listing them.
    assert not rep.change_files and rep.review_file
    wb = load_workbook(rep.review_file)
    stored = [list(r) for r in wb["Stored differently"].iter_rows(values_only=True)]
    assert stored[0] == ["Destination", "Table", "Row", "Record", "Column", "Sent", "Stored"]
    assert stored[1] == ["fix_lines", "x_line", "1", L1, "x_price", "2.226", "2.23"]
    rows = readme_rows(rep.review_file)
    line = next(r for r in rows if r and r[0] == "Stored differently")
    assert line[1:5] == ["fix_lines", None, "needs a look", 2]
    assert "2 hold a value other than the one sent" in line[5] and needs_look(line)
    assert any(r and str(r[0]) == "1 item below needs a look." for r in rows)
    console = Console(record=True, width=200)
    print_report(rep, console)
    out = console.export_text()
    assert "ok (warning: 2 records stored differently than sent)" in out
    assert "fix_lines: read back: verified 1, differ 2 (2 records stored differently" in out


async def test_a_failed_read_back_is_a_warning(fake, work, tmp_path):
    fake.fail_after_write = True
    rep = await run(with_options(precision="round"), work, tmp_path)
    assert rep.status == "ok", rep.errors
    d = rep.destinations[0]
    assert d.read_back["error"] and d.read_back["verified"] == 0
    assert any(w.startswith("could not read back the written records") for w in d.warnings)
    assert rep.errors == [] and rep.stored_differently == 0


async def test_verify_writes_false_reads_nothing_back(fake, work, tmp_path):
    rep = await run(with_options(precision="round", verify_writes=False), work, tmp_path)
    assert rep.status == "ok", rep.errors
    assert fake.reads_after == 0 and rep.destinations[0].read_back is None


def test_the_options_take_only_their_values():
    with pytest.raises(ValidationError):
        load_job(with_options(precision="truncate"))
    d = load_job(JOB).destinations[0]
    assert d.options.precision == "stop" and d.options.verify_writes is True


async def test_applying_a_reviewed_dry_run_writes_its_rounded_values(fake, work, tmp_path):
    job = with_options(precision="round")
    dry = await run(job, work, tmp_path, dry_run=True)
    assert dry.status == "planned", dry.errors
    rep = await run(job, work, tmp_path, apply_dry_run=dry.run_id)
    assert rep.status == "ok", rep.errors
    sent = {t["x_lineid"]: t for t in fake.targets}
    assert sent[L1]["x_price"] == 2.23 and sent[L2]["x_total"] == 7.13
    d = rep.destinations[0]
    assert any("rounded half up to 2 decimals before writing" in w for w in d.warnings)
    assert d.read_back["verified"] == 3 and d.read_back["differ"] == 0


async def test_validate_warns_about_a_constant_with_too_many_decimals(work):
    from d365tool.jobs.validate import validate_job

    text = (
        JOB.replace(
            "destinations:",
            "steps:\n- name: priced\n  sql: SELECT id, 2.226 AS fixed FROM input\ndestinations:",
        )
        .replace("from: input", "from: priced")
        .replace("    x_price: price\n    x_total: total\n", "    x_price: fixed\n")
    )
    meta = entity()

    async def entity_of(name: str) -> EntityMeta | None:
        return meta if name.lower() == "x_line" else None

    findings = await validate_job(load_job(text), base_dir=work, entity_of=entity_of)
    msgs = [str(f) for f in findings if f.level == "warning"]
    assert any(
        "x_price keeps 2 decimals in this environment; the value 2.226 has more: a run stops "
        "before writing (precision: stop)" in m
        for m in msgs
    ), msgs
    assert not [f for f in findings if f.level == "error"]
