# CLI reference

Everything in the app can also be done from a terminal with the `d365` command (from source: `uv run d365`). This page is generated from the command line itself, so it always matches the installed version. `d365 --help` and `d365 COMMAND --help` print the same information in the terminal.

Most commands take `--profile NAME` (`-p`) to choose the environment; without it the profile named `default`, or the only one, is used. Run commands that write ask for confirmation unless you pass `--yes`.

Exit codes: `0` for success; a failed job or flow exits with `1`, and a run that finds its lock held by another run exits with `3`.

<!-- cli-reference -->
