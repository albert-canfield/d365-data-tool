from __future__ import annotations

import os
import stat
import sys
from types import SimpleNamespace

import pytest

from d365tool.desktop import shim

APP = "/Applications/D365 Data Tools.app/Contents/MacOS/D365 Data Tools"


def test_posix_script_quotes_path():
    text = shim.posix_script([APP, "cli"])
    assert text.startswith("#!/bin/sh\n")
    assert f"exec '{APP}' cli \"$@\"" in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_posix_falls_back_to_user_bin(tmp_path):
    system_bin = tmp_path / "usr-local-bin"
    system_bin.mkdir()
    system_bin.chmod(0o555)
    user_bin = tmp_path / "home" / ".local" / "bin"
    try:
        res = shim.install_posix(
            [APP, "cli"], system_bin=system_bin, user_bin=user_bin, path_env="/usr/bin"
        )
    finally:
        system_bin.chmod(0o755)
    assert res.path == user_bin / "d365"
    assert res.path.stat().st_mode & stat.S_IXUSR
    assert not res.on_path
    assert "export PATH" in res.message()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_posix_uses_system_bin_when_writable(tmp_path):
    system_bin = tmp_path / "bin"
    system_bin.mkdir()
    res = shim.install_posix(
        [APP, "cli"], system_bin=system_bin, user_bin=tmp_path / "u", path_env=str(system_bin)
    )
    assert res.path == system_bin / "d365" and res.on_path
    assert "export PATH" not in res.message()


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 1
    KEY_WRITE = 2
    REG_SZ = 1
    REG_EXPAND_SZ = 2

    def __init__(self, path=None):
        self.values = {} if path is None else {"Path": (path, self.REG_EXPAND_SZ)}
        self.writes = []

    def OpenKey(self, root, sub, reserved, access):  # noqa: N802
        assert (root, sub) == ("HKCU", "Environment")
        fake = self

        class Key:
            def __enter__(self):
                return fake

            def __exit__(self, *a):
                return False

        return Key()

    def QueryValueEx(self, key, name):  # noqa: N802
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def SetValueEx(self, key, name, reserved, kind, value):  # noqa: N802
        self.values[name] = (value, kind)
        self.writes.append(value)


def test_windows_shim_and_path(tmp_path):
    reg = FakeWinreg(r"C:\Windows;C:\Tools")
    broadcasts = []
    exe = r"C:\Users\me\AppData\Local\Programs\D365 Data Tools\d365.exe"
    res = shim.install_windows(
        [exe], bin_dir=tmp_path / "bin", winreg_mod=reg, broadcast=lambda: broadcasts.append(1)
    )
    text = res.path.read_text(encoding="utf-8")
    assert res.path.name == "d365.cmd"
    assert f'"{exe}" %*' in text and text.startswith("@echo off")
    assert reg.values["Path"][0] == rf"C:\Windows;C:\Tools;{tmp_path / 'bin'}"
    assert broadcasts == [1]

    # second install: already on PATH, no registry write, no broadcast
    shim.install_windows(
        [exe], bin_dir=tmp_path / "bin", winreg_mod=reg, broadcast=lambda: broadcasts.append(1)
    )
    assert len(reg.writes) == 1 and broadcasts == [1]


def test_windows_path_created_when_missing():
    reg = FakeWinreg()
    assert shim.add_to_user_path(r"C:\x\bin", reg)
    assert reg.values["Path"] == (r"C:\x\bin", reg.REG_EXPAND_SZ)
    assert not shim.add_to_user_path("c:\\X\\bin\\", reg)


def test_windows_script_with_app_cli():
    text = shim.windows_script([r"C:\Program Files\D365\D365DataTools.exe", "cli"])
    assert '"C:\\Program Files\\D365\\D365DataTools.exe" cli %*' in text


def test_install_dispatches_per_platform(monkeypatch, tmp_path):
    got = SimpleNamespace(call=None)
    monkeypatch.setattr(
        shim, "install_windows", lambda argv, **k: setattr(got, "call", ("win", argv))
    )
    monkeypatch.setattr(
        shim, "install_posix", lambda argv, **k: setattr(got, "call", ("posix", argv))
    )
    shim.install(["x"], platform="win32")
    assert got.call == ("win", ["x"])
    shim.install(["y"], platform="darwin")
    assert got.call == ("posix", ["y"])


def test_windows_bin_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert shim.windows_bin_dir() == tmp_path / "D365 Data Tool" / "bin"
    assert os.path.basename(shim.windows_bin_dir()) == "bin"
