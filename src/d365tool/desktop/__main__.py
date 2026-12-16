"""Entry point of the packaged app.

<app>                 open the desktop window
<app> cli <args...>   run the `d365` command line (used by schedules and the d365 shim)
<app> --smoke-test    start the UI server, fetch one page, print OK and exit (no window)
"""

from __future__ import annotations

import sys
from pathlib import Path


def _clean(argv: list[str]) -> list[str]:
    # Finder used to pass a process serial number on older macOS versions.
    return [a for a in argv if not a.startswith("-psn_")]


def is_console_exe(executable: str | None = None) -> bool:
    """The Windows build's console `d365.exe` always runs the command line."""
    if not getattr(sys, "frozen", False) and executable is None:
        return False
    return Path(executable or sys.executable).stem.lower() == "d365"


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        # Script steps re-launch this executable with --d365-script-worker.
        from d365tool.jobs.script_worker import run_if_worker

        run_if_worker()
    args = _clean(sys.argv[1:] if argv is None else list(argv))
    if is_console_exe():
        args = ["cli", *args]
    if args and args[0] == "cli":
        from d365tool.cli import app
        from d365tool.cli._common import run_app
        from d365tool.oscompat import ensure_utf8_stdio

        ensure_utf8_stdio()

        try:
            run_app(app, args=args[1:], prog_name="d365")
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        return 0
    if args and args[0] == "--smoke-test":
        from d365tool.desktop.app import smoke_test

        return smoke_test()
    if args and args[0] in ("--version", "-V"):
        from d365tool import __version__

        print(__version__)
        return 0
    from d365tool.desktop import native

    problem = native.webview2_problem()
    if problem:
        native.show_message(native.APP_NAME, problem, warning=True)
        return 1
    from d365tool.desktop.app import run

    rc = run()
    return rc if isinstance(rc, int) else 0


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
