"""The command line reports data-file problems in one line, not a traceback."""

from __future__ import annotations

import pytest

from d365tool.cli import app
from d365tool.cli._common import run_app
from d365tool.config import AuthMode, Profile, save_profiles, store_path
from d365tool.desktop import __main__ as entry
from d365tool.store import SCHEMA_VERSION, Store, notices
from d365tool.store.errors import RELEASES_URL


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("D365TOOL_HOME", str(tmp_path / "home"))
    notices.reset()
    save_profiles({"dev": Profile(url="https://org.crm.dynamics.com", auth=AuthMode.AZCLI)})
    yield
    notices.reset()


def _newer_store() -> None:
    with Store(store_path("dev")) as s:
        s.conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION + 1,))


def test_newer_store_is_one_line_and_exit_code_1(capsys):
    _newer_store()
    with pytest.raises(SystemExit) as ei:
        run_app(app, args=["runs", "--profile", "dev"], prog_name="d365")
    assert ei.value.code == 1
    err = capsys.readouterr().err
    lines = [ln for ln in err.splitlines() if ln.strip()]
    assert len(lines) == 1, err
    assert lines[0].startswith("Error:") and "newer version" in lines[0]
    assert RELEASES_URL in lines[0] and "Traceback" not in err


def test_packaged_cli_reports_it_the_same_way(capsys):
    _newer_store()
    assert entry.main(["cli", "runs", "--profile", "dev"]) == 1
    err = capsys.readouterr().err
    assert "newer version" in err and "Traceback" not in err


def test_store_notices_are_printed_as_warnings(capsys):
    path = store_path("dev")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a database" * 50)
    with pytest.raises(SystemExit) as ei:
        run_app(app, args=["runs", "--profile", "dev"], prog_name="d365")
    assert ei.value.code in (0, None)
    err = capsys.readouterr().err
    assert "Warning:" in err and "was damaged" in err
