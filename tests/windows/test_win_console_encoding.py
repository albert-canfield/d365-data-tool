"""Text encodings: legacy console code pages and the unspecified-encoding lint."""

from __future__ import annotations

import io
import sys
import tomllib
from pathlib import Path

import pytest
from rich.console import Console

# Imported before any test fakes win32 (Click picks its console module at import).
from d365tool import cli, oscompat
from d365tool.desktop import __main__ as entry

ROOT = Path(__file__).resolve().parents[2]
TEXT = "✓ done → next … ✗ │─┐"


def cp1252_stream() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_unspecified_encoding_rule_is_enabled():
    lint = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["ruff"][
        "lint"
    ]
    assert "PLW1514" in lint["extend-select"]
    # The rule is in preview; only explicitly named preview rules are switched on.
    assert lint["preview"] is True and lint["explicit-preview-rules"] is True


def test_legacy_code_page_fails_without_the_fix():
    out = cp1252_stream()
    with pytest.raises(UnicodeEncodeError):
        Console(file=out, force_terminal=False, legacy_windows=False).print(TEXT)


def test_windows_output_switches_to_utf8(on_windows):
    out, err = cp1252_stream(), cp1252_stream()
    oscompat.ensure_utf8_stdio([out, err])
    assert out.encoding == "utf-8" and err.encoding == "utf-8"
    Console(file=out, force_terminal=False, legacy_windows=False, width=200).print(TEXT)
    out.flush()
    assert TEXT in out.buffer.getvalue().decode("utf-8")


def test_other_platforms_are_left_alone(on_posix):
    out = cp1252_stream()
    oscompat.ensure_utf8_stdio([out])
    assert out.encoding == "cp1252"


def test_streams_without_reconfigure_are_skipped(on_windows):
    oscompat.ensure_utf8_stdio([None, object(), io.StringIO()])


def _fake_app(seen):
    # Click itself takes a Windows-console code path under win32; stand in for the app.
    def app(*args, **kwargs):
        seen.append((sys.stdout.encoding, sys.stderr.encoding))
        Console(file=sys.stdout, force_terminal=False, legacy_windows=False).print(TEXT)

    return app


def test_cli_main_forces_utf8_on_windows(on_windows, monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(sys, "stdout", cp1252_stream())
    monkeypatch.setattr(sys, "stderr", cp1252_stream())
    monkeypatch.setattr(cli, "app", _fake_app(seen))
    cli.main()
    assert seen == [("utf-8", "utf-8")]


def test_packaged_app_cli_forces_utf8_on_windows(on_windows, monkeypatch):
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(sys, "stdout", cp1252_stream())
    monkeypatch.setattr(sys, "stderr", cp1252_stream())
    monkeypatch.setattr(cli, "app", _fake_app(seen))
    assert entry.main(["cli", "version"]) == 0
    assert seen == [("utf-8", "utf-8")]


def test_az_check_decodes_output_as_utf8(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from d365tool.cli import app, doctor

    got = {}

    def fake_run(argv, **kw):
        got.update(kw)
        return type("P", (), {"returncode": 0, "stdout": "josé@contoso.test\n"})()

    monkeypatch.setattr(doctor.shutil, "which", lambda name: "C:\\az\\az.cmd")
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    r = CliRunner().invoke(app, ["profile", "add", "dev", "--url", "https://x.crm.dynamics.com"])
    assert r.exit_code == 0, r.output
    CliRunner().invoke(app, ["doctor", "--profile", "dev"])
    assert got.get("encoding") == "utf-8" and got.get("errors") == "replace"
    assert "text" not in got
