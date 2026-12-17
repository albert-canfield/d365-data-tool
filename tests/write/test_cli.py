from __future__ import annotations

import csv
import json
import uuid

import httpx
import pytest
import respx
from typer.testing import CliRunner

from d365tool.cli import app
from d365tool.client import DataverseClient
from d365tool.store import open_store

from .conftest import BASE, USER_ID, FakeTokens, all_meta

runner = CliRunner()
CREATE_URL = BASE + "contacts/Microsoft.Dynamics.CRM.CreateMultiple"


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    monkeypatch.setattr(
        "d365tool.cli.load.make_client",
        lambda p: DataverseClient(p, token_provider=FakeTokens(), http2=False),
    )


def add_profile(name: str = "dev", writes: bool = True) -> None:
    args = ["profile", "add", name, "--url", "https://org.crm.dynamics.com"]
    if writes:
        args.append("--allow-writes")
    r = runner.invoke(app, args)
    assert r.exit_code == 0, r.output
    with open_store(name) as s:
        for e in all_meta():
            s.put_meta_json(e.logical_name, e.entity_set_name, e.model_dump_json())


def write_csv(path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def ok_create(request: httpx.Request) -> httpx.Response:
    targets = json.loads(request.content)["Targets"]
    return httpx.Response(200, json={"Ids": [str(uuid.uuid4()) for _ in targets]})


@respx.mock
def test_dry_run_prints_plan_and_writes_nothing(tmp_path):
    add_profile()
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    f = tmp_path / "in.csv"
    write_csv(
        f,
        [
            {"LastName": "Smith", "gender": "Female"},
            {"LastName": "Jones", "gender": "Robot"},
        ],
    )
    r = runner.invoke(
        app,
        [
            "load",
            str(f),
            "--entity",
            "contact",
            "--action",
            "create",
            "--map",
            "LastName=lastname",
            "--map",
            "gender=gendercode",
            "--dry-run",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "To create" in r.output and "Invalid rows" in r.output
    assert "Robot" in r.output and "UNKNOWN_OPTION" in r.output
    assert "Dry run: nothing written" in r.output
    assert route.call_count == 0


@respx.mock
def test_load_runs_and_runs_command_shows_it(tmp_path):
    add_profile()
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastname": f"n{i}", "GenderCode": "male"} for i in range(3)])
    logs = tmp_path / "logs"
    r = runner.invoke(
        app,
        [
            "load",
            str(f),
            "-e",
            "contact",
            "-a",
            "create",
            "--logs",
            str(logs),
            "--bypass",
            "custom_sync,power_automate",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Created" in r.output and "Logs:" in r.output
    h = route.calls[0].request.headers
    assert h["mscrm.bypassbusinesslogicexecution"] == "CustomSync"
    ops = list(csv.DictReader((logs / "contact" / "1" / "operations.csv").open()))
    assert len(ops) == 3
    r = runner.invoke(app, ["runs"])
    assert r.exit_code == 0, r.output
    assert "load" in r.output and "contact" in r.output and "ok" in r.output
    r = runner.invoke(app, ["runs", "1"])
    assert r.exit_code == 0, r.output
    assert "created" in r.output and "operations" not in r.output
    assert f"Logs: {logs / 'contact' / '1'}" in r.output


def test_read_only_profile_refused(tmp_path):
    add_profile(writes=False)
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastname": "x"}])
    r = runner.invoke(app, ["load", str(f), "-e", "contact", "-a", "create"])
    assert r.exit_code == 1
    assert "read-only" in r.output


def test_unknown_column_suggests(tmp_path):
    add_profile()
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastnme": "x"}])
    r = runner.invoke(app, ["load", str(f), "-e", "contact", "-a", "create", "--dry-run"])
    assert r.exit_code == 1
    assert "lastnme" in r.output and "lastname" in r.output


def test_invalid_rows_block_real_run_in_fail_mode(tmp_path):
    add_profile()
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastname": "x", "gendercode": "robot"}])
    r = runner.invoke(app, ["load", str(f), "-e", "contact", "-a", "create"])
    assert r.exit_code == 1
    assert "--errors redirect" in r.output


@respx.mock
def test_confirm_above_1000(tmp_path):
    add_profile()
    route = respx.post(CREATE_URL).mock(side_effect=ok_create)
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastname": f"n{i}"} for i in range(1001)])
    r = runner.invoke(app, ["load", str(f), "-e", "contact", "-a", "create"], input="n\n")
    assert r.exit_code == 1
    assert "Write 1001 records" in r.output
    assert route.call_count == 0


@respx.mock
def test_xlsx_input_and_delete_by_key(tmp_path):
    from openpyxl import Workbook

    add_profile()
    wb = Workbook()
    ws = wb.active
    ws.append(["emailaddress1"])
    ws.append(["a@x.com"])
    ws.append([None])
    ws.append(["b@x.com"])
    f = tmp_path / "in.xlsx"
    wb.save(f)

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        assert "DELETE /api/data/v9.2/contacts(emailaddress1='a@x.com') HTTP/1.1" in body
        part = "--r\r\nContent-Type: application/http\r\nContent-Transfer-Encoding: binary\r\n\r\n"
        content = (part + "HTTP/1.1 204 No Content\r\n\r\n") * 2 + "--r--\r\n"
        return httpx.Response(
            200, headers={"Content-Type": "multipart/mixed; boundary=r"}, content=content.encode()
        )

    respx.post(BASE + "$batch").mock(side_effect=handler)
    r = runner.invoke(
        app,
        [
            "load",
            str(f),
            "-e",
            "contact",
            "-a",
            "delete",
            "--key",
            "emailaddress1",
            "--logs",
            str(tmp_path / "logs"),
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Deleted" in r.output


@respx.mock
def test_spec_file_drives_actions_and_errors_ignore(tmp_path):
    add_profile()
    batch = respx.post(BASE + "$batch").mock(
        return_value=httpx.Response(
            200,
            headers={"Content-Type": "multipart/mixed; boundary=b"},
            content=(
                b"--b\r\nContent-Type: application/http\r\n\r\nHTTP/1.1 204 No Content\r\n\r\n\r\n"
                b"--b--\r\n"
            ),
        )
    )
    f = tmp_path / "in.csv"
    write_csv(f, [{"id": "c1c1c1c1-0000-0000-0000-000000000001", "owner": USER_ID}])
    spec = tmp_path / "assign.yaml"
    spec.write_text(
        "entity: contact\n"
        "action: assign\n"
        "columns: {id: contactid}\n"
        "params: {principal: owner, principal_type: systemuser}\n"
    )
    r = runner.invoke(
        app,
        [
            "load",
            str(f),
            "--spec",
            str(spec),
            "--errors",
            "ignore",
            "-y",
            "--logs",
            str(tmp_path / "logs"),
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Assigned" in r.output
    assert batch.call_count == 1
    assert f"/systemusers({USER_ID})" in batch.calls[0].request.content.decode()


def test_spec_file_errors_are_reported(tmp_path):
    add_profile()
    f = tmp_path / "in.csv"
    write_csv(f, [{"id": "x"}])
    spec = tmp_path / "bad.yaml"
    spec.write_text("entity: contact\naction: merge\n")
    r = runner.invoke(app, ["load", str(f), "--spec", str(spec), "--dry-run"])
    assert r.exit_code != 0 and "params.subordinate" in r.output
    r = runner.invoke(
        app,
        [
            "load",
            str(f),
            "--entity",
            "contact",
            "--action",
            "create",
            "--errors",
            "loud",
            "--dry-run",
        ],
    )
    assert r.exit_code != 0 and "fail', 'redirect' or 'ignore'" in r.output


def test_load_refuses_non_dataverse_profiles(tmp_path):
    from typer.testing import CliRunner

    from d365tool.cli import app

    r = CliRunner()
    assert (
        r.invoke(
            app,
            [
                "profile",
                "add",
                "erp",
                "--kind",
                "fo",
                "--url",
                "https://contoso.operations.dynamics.com",
            ],
        ).exit_code
        == 0
    )
    f = tmp_path / "in.csv"
    f.write_text("name\nx\n", newline="\n")
    res = r.invoke(app, ["load", str(f), "-e", "custtable", "-a", "create", "-p", "erp"])
    assert res.exit_code == 1 and "fo profile" in res.output


def test_load_dry_run_with_value_options(tmp_path):
    add_profile()
    f = tmp_path / "in.csv"
    write_csv(f, [{"lastname": "L" * 70, "firstname": "A\x07na"}])
    args = ["load", str(f), "--entity", "contact", "--action", "create", "--dry-run"]
    r = runner.invoke(app, args)
    assert "TOO_LONG" in r.output
    r = runner.invoke(app, [*args, "--strip-invalid-chars", "--truncate-text"])
    assert r.exit_code == 0, r.output
    assert "1 text value(s) had invalid characters removed" in r.output
    assert "1 text value(s) were cut" in r.output
