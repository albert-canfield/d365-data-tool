"""Install a `d365` command that runs the CLI bundled in the app."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from d365tool.desktop import APP_NAME, FOLDER_NAME, console_cli

SYSTEM_BIN = Path("/usr/local/bin")
HWND_BROADCAST = 0xFFFF
WM_SETTINGCHANGE = 0x001A
SMTO_ABORTIFHUNG = 0x0002


@dataclass
class ShimResult:
    path: Path
    on_path: bool
    notes: list[str] = field(default_factory=list)

    def message(self) -> str:
        lines = [f"Installed the d365 command at {self.path}."]
        lines += self.notes
        return "\n".join(lines)


def posix_script(argv: list[str]) -> str:
    cmd = " ".join(shlex.quote(a) for a in argv)
    return f'#!/bin/sh\n# Runs the {APP_NAME} command line.\nexec {cmd} "$@"\n'


def windows_script(argv: list[str]) -> str:
    """A .cmd file that runs `argv` with the caller's arguments.

    cmd.exe reads batch files in the console code page, so a path with non-ASCII
    characters (an accented user name under AppData) is read after switching to UTF-8,
    and the previous code page is restored afterwards."""
    cmd = subprocess.list2cmdline(argv)
    head = f"@echo off\r\nrem Runs the {APP_NAME} command line.\r\n"
    if cmd.isascii():
        return f"{head}{cmd} %*\r\n"
    return (
        f"{head}setlocal\r\n"
        'for /f "tokens=2 delims=:." %%a in (\'chcp\') do set "D365_CP=%%a"\r\n'
        "chcp 65001 >nul\r\n"
        f"{cmd} %*\r\n"
        'set "D365_RC=%ERRORLEVEL%"\r\n'
        "chcp %D365_CP% >nul\r\n"
        "exit /b %D365_RC%\r\n"
    )


def _writable(d: Path) -> bool:
    return d.is_dir() and os.access(d, os.W_OK)


def install_posix(
    argv: list[str],
    *,
    system_bin: Path = SYSTEM_BIN,
    user_bin: Path | None = None,
    path_env: str | None = None,
) -> ShimResult:
    user_bin = user_bin or Path.home() / ".local" / "bin"
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    target_dir = system_bin if _writable(system_bin) else user_bin
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "d365"
    target.write_text(posix_script(argv), encoding="utf-8")
    target.chmod(0o755)
    dirs = [Path(p) for p in path_env.split(os.pathsep) if p]
    on_path = any(_same(d, target_dir) for d in dirs)
    notes: list[str] = []
    if not on_path:
        notes.append(
            f"{target_dir} is not on your PATH. Add this line to ~/.zshrc (or ~/.bash_profile):\n"
            f'    export PATH="{target_dir}:$PATH"'
        )
    notes.append("Open a new terminal window and run: d365 --help")
    return ShimResult(target, on_path, notes)


def _same(a: Path, b: Path) -> bool:
    try:
        return a.expanduser().resolve() == b.expanduser().resolve()
    except OSError:
        return False


def windows_bin_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / FOLDER_NAME / "bin"


def add_to_user_path(directory: str, winreg_mod=None) -> bool:
    """Append `directory` to HKCU\\Environment\\Path. Returns True when it was added."""
    if winreg_mod is None:
        import winreg as winreg_mod  # type: ignore[no-redef]
    wr = winreg_mod
    with wr.OpenKey(wr.HKEY_CURRENT_USER, "Environment", 0, wr.KEY_READ | wr.KEY_WRITE) as key:
        try:
            current, kind = wr.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", wr.REG_EXPAND_SZ
        parts = [p for p in str(current).split(";") if p]
        if any(p.rstrip("\\").lower() == directory.rstrip("\\").lower() for p in parts):
            return False
        parts.append(directory)
        if kind not in (wr.REG_SZ, wr.REG_EXPAND_SZ):
            kind = wr.REG_EXPAND_SZ
        wr.SetValueEx(key, "Path", 0, kind, ";".join(parts))
    return True


def broadcast_environment_change() -> None:
    import ctypes
    from ctypes import wintypes

    result = wintypes.DWORD()
    ctypes.windll.user32.SendMessageTimeoutW(  # type: ignore[attr-defined]
        HWND_BROADCAST,
        WM_SETTINGCHANGE,
        0,
        "Environment",
        SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(result),
    )


def install_windows(
    argv: list[str],
    *,
    bin_dir: Path | None = None,
    winreg_mod=None,
    broadcast: Callable[[], None] | None = None,
) -> ShimResult:
    bin_dir = bin_dir or windows_bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / "d365.cmd"
    # newline="" keeps the CRLF line endings as they are (no CR CR LF on Windows).
    target.write_text(windows_script(argv), encoding="utf-8", newline="")
    added = add_to_user_path(str(bin_dir), winreg_mod)
    if added:
        (broadcast or broadcast_environment_change)()
    notes = ["Open a new Command Prompt or PowerShell window and run: d365 --help"]
    return ShimResult(target, True, notes)


def install(argv: list[str] | None = None, platform: str | None = None, **kwargs) -> ShimResult:
    platform = platform or sys.platform
    argv = argv or console_cli(platform=platform)
    if platform == "win32":
        return install_windows(argv, **kwargs)
    return install_posix(argv, **kwargs)
