"""Copy-ready, client-neutral configuration for starting `d365 mcp`, per install type."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

from d365tool.config import MCP_SERVER_NAME_RE

INSTALLS: list[tuple[str, str, str]] = [
    # (id, label, note)
    ("dev", "Development install", "Runs from the source checkout with uv."),
    ("tool", "uv tool / pipx", "`d365` on the PATH (uv tool install or pipx install)."),
    ("mac", "Desktop app (macOS)", "The app in the Applications folder."),
    ("win", "Desktop app (Windows)", "d365.exe from the app's install folder."),
]
INSTALL_IDS = tuple(i for i, _, _ in INSTALLS)
MAC_APP_EXE = "/Applications/D365 Data Tools.app/Contents/MacOS/D365 Data Tools"
WIN_INSTALL_DIR = r"Programs\D365 Data Tools"
WIN_PLACEHOLDER_HOME = r"C:\Users\YOUR-NAME\AppData\Local"


def repo_root() -> Path | None:
    """The source checkout this package runs from, if any (an editable dev install)."""
    import d365tool

    root = Path(d365tool.__file__).resolve().parents[2]
    return root if (root / "pyproject.toml").is_file() and (root / "src").is_dir() else None


def detect_install(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if getattr(sys, "frozen", False):
        return "win" if platform == "win32" else "mac"
    return "dev" if repo_root() is not None else "tool"


def win_exe() -> str:
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        return str(Path(sys.executable).with_name("d365.exe"))
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return str(PureWindowsPath(base or WIN_PLACEHOLDER_HOME, WIN_INSTALL_DIR, "d365.exe"))


def mac_exe() -> str:
    if getattr(sys, "frozen", False) and sys.platform == "darwin":
        return sys.executable
    return MAC_APP_EXE


def command(
    install: str,
    profile: str | None,
    *,
    repo: Path | str | None = None,
    jobs: Path | str | None = None,
) -> tuple[str, list[str]]:
    """The command and arguments an MCP client runs to start the server."""
    args = ["mcp"]
    if profile:
        args += ["--profile", profile]
    if jobs:
        args += ["--jobs", str(jobs)]
    if install == "dev":
        return "uv", [
            "--directory",
            str(repo or repo_root() or "PATH-TO-REPO"),
            "run",
            "d365",
            *args,
        ]
    if install == "tool":
        return "d365", args
    if install == "mac":
        return mac_exe(), ["cli", *args]
    if install == "win":
        return win_exe(), args
    raise ValueError(f"unknown install type '{install}'")


def shell_line(cmd: str, args: list[str], windows: bool) -> str:
    if windows:
        return subprocess.list2cmdline([cmd, *args])
    return shlex.join([cmd, *args])


def snippets(
    install: str,
    profile: str | None,
    *,
    name: str = "d365",
    repo: Path | str | None = None,
    jobs: Path | str | None = None,
    platform: str | None = None,
    http_port: int | None = None,
) -> list[dict[str, Any]]:
    """Generic client configuration. `profile` None serves every open environment;
    `http_port` adds the HTTP snippet (only offered when HTTP access is on)."""
    platform = platform or sys.platform
    if not MCP_SERVER_NAME_RE.fullmatch(name):
        raise ValueError("Server name may only contain letters, digits, '-' and '_'.")
    cmd, args = command(install, profile, repo=repo, jobs=jobs)
    windows = install == "win" or (install in ("dev", "tool") and platform == "win32")
    entry = {"command": cmd, "args": args}
    out: list[dict[str, Any]] = [
        {
            "id": "mcpservers",
            "title": "JSON configuration (mcpServers)",
            "where": "Paste into your MCP client's configuration file.",
            "lang": "json",
            "text": json.dumps({"mcpServers": {name: entry}}, indent=2),
        },
        {
            "id": "servers",
            "title": "JSON configuration (servers)",
            "where": 'For clients whose configuration file uses a top-level "servers" key.',
            "lang": "json",
            "text": json.dumps({"servers": {name: {"type": "stdio", **entry}}}, indent=2),
        },
        {
            "id": "command",
            "title": "Command to launch",
            "where": "The command and arguments, for clients that ask for them separately "
            "or start servers from a shell.",
            "lang": "shell",
            "text": shell_line(cmd, args, windows),
            "line_label": "Windows" if windows else "macOS / Linux",
        },
    ]
    if install in ("dev", "tool"):
        other_windows = not windows
        out[2]["alt"] = {
            "label": "Windows" if other_windows else "macOS / Linux",
            "text": shell_line(cmd, args, other_windows),
        }
    if http_port:
        url = f"http://127.0.0.1:{http_port}/mcp"
        out.append(
            {
                "id": "http",
                "title": "HTTP (URL and header)",
                "where": f"Start with `d365 mcp --transport http --port {http_port}`. Replace "
                "YOUR-TOKEN with the token from the HTTP access section.",
                "lang": "text",
                "text": f"URL: {url}\nAuthorization: Bearer YOUR-TOKEN",
            }
        )
    return out
