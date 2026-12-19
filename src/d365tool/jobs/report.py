"""Job run / dry-run reports: a rich table for the terminal and `dryrun.md` for the log folder."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from d365tool.jobs.runner import PLACEHOLDER_PREFIX, DestinationReport, JobReport
from d365tool.jobs.writecheck_run import stored_differently

OPS = ("create", "update", "upsert", "delete", "append", "write")


def read_back_line(d: DestinationReport) -> str | None:
    """ "read back: verified 760, differ 3 (3 records stored differently than sent; see
    ...)" for a destination a real run read back."""
    rb = d.read_back
    if not rb:
        return None
    if rb.get("error"):
        return f"read back: not verified ({rb['error']})"
    text = f"read back: verified {int(rb.get('verified') or 0):,}, differ {d.stored_differently:,}"
    if rb.get("not_found"):
        text += f", not found {int(rb['not_found']):,}"
    if d.stored_differently:
        text += f" ({stored_differently(d.stored_differently)}; see {rb.get('file')})"
    return text


def _when(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def _cell(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def _ops(d: DestinationReport) -> list[int]:
    return [d.counts.get(k, 0) for k in OPS]


def reconciled_line(rep: JobReport) -> str:
    """ "Reconciled ✓" when every destination accounted for every input row."""
    flag = rep.reconciled
    if flag is None:
        return "Reconciled: n/a (no destination checked)"
    if flag:
        return "Reconciled ✓ (every input row is written, unchanged, skipped, rejected or filtered)"
    bad = [d.label for d in rep.destinations if d.reconciled is False]
    return "Reconciled ✗ (" + ", ".join(bad) + ")"


def _kind(rep: JobReport) -> str:
    kind = "Dry run" if rep.dry_run else "Run"
    return kind + (" (local files only)" if rep.local_only else "")


def change_file_lines(rep: JobReport) -> list[str]:
    """`label: path (N rows)` for each change file the run wrote."""
    out = []
    for d in rep.destinations:
        if d.change_file:
            out.append(f"{d.label}: {d.change_file} ({d.change_rows} rows)")
        if d.rejected_file:
            out.append(f"{d.label}: {d.rejected_file} ({d.rejected_rows} rejected rows)")
    return out


def change_files_note(rep: JobReport) -> str:
    if rep.dry_run:
        return "proposed changes, nothing was written"
    if rep.local_only:
        return "nothing was sent to the environment"
    return "changes sent"


def reached_text(e: dict[str, Any] | None) -> str:
    """A source's "reached an output" cell (`JobReport.row_usage`)."""
    if not e:
        return ""
    if e.get("reached") is None:
        return e.get("note") or ""
    text = f"{e['reached']:,} of {e['read']:,}"
    if e.get("flagged"):
        return text + " (flagged)"
    if e.get("expect_unused") and e.get("unused"):
        return text + " (expected)"
    return text


GUARD_HEAD = ("Destination", "Guard", "Rule", "On fail", "Checked", "Failed", "Clamped", "Held")


def guard_rows(rep: JobReport) -> list[list[Any]]:
    """One line per guard rule of every destination that has guards."""
    out = []
    for d in rep.destinations:
        for g in d.guards:
            total = g.get("kind") == "total"
            out.append(
                [
                    d.label,
                    g.get("guard"),
                    g.get("rule")
                    + (f" = {g['value']}" if total and g.get("value") is not None else ""),
                    g.get("on_fail"),
                    g.get("checked", 0),
                    g.get("failed", 0),
                    "" if total else g.get("clamped", 0),
                    g.get("held", 0),
                ]
            )
    return out


def guard_line(rep: JobReport) -> str | None:
    """ "Guards: 3 failed, 1 clamped, 2 held back" over the run, when a destination has
    guards."""
    dests = [d for d in rep.destinations if d.guards]
    if not dests:
        return None
    failed = sum(int(g.get("failed") or 0) for d in dests for g in d.guards)
    clamped = sum(d.guard_clamped for d in dests)
    held = sum(d.held_by_guard for d in dests)
    text = f"Guards: {failed} failed, {clamped} rows clamped, {held} rows held back"
    stops = [d.label for d in dests if d.guard_stop]
    if stops:
        what = "a real run would stop" if rep.dry_run else "stopped"
        text += f"; {what}: {', '.join(stops)}"
    return text


def acting_label(rep: JobReport) -> str:
    a = rep.acting_as or {}
    return f"{a.get('name') or a.get('id')} ({a.get('id')})"


def render_markdown(rep: JobReport) -> str:
    kind = _kind(rep)
    out = [
        f"# {kind}: {rep.job}",
        "",
        f"Profile `{rep.profile}`, run {rep.run_id}, started {_when(rep.started_at)}, "
        f"status **{rep.status}**.",
    ]
    if rep.environment_errors:
        out += ["", "**Environment mismatch: a real run of this job is refused.**", ""]
        out += [f"- {_cell(m)}" for m in rep.environment_errors]
    if rep.acting_as:
        out += ["", f"Acting as {_cell(acting_label(rep))} (Run as on the profile)."]
    if rep.dry_run:
        out += [
            "",
            "Nothing was written to Dataverse or to output files. Dataverse sources were read "
            "for real. Records a create would make carry placeholder ids starting "
            f"`{PLACEHOLDER_PREFIX}` so that later destinations could be planned.",
        ]
    elif rep.local_only:
        out += [
            "",
            "Local files only: nothing was written to Dataverse, Finance & Operations or "
            "Business Central, and no business logic was switched off. Their destinations "
            "were planned and written as change files; file destinations and file actions "
            "ran for real. Records a create would make carry placeholder ids starting "
            f"`{PLACEHOLDER_PREFIX}`.",
        ]
    if rep.dry_run_inputs:
        out += ["", "## Dry-run inputs", ""]
        out += [f"- {_cell(e.get('note', ''))}." for e in rep.dry_run_inputs]
    lines = change_file_lines(rep)
    if lines:
        out += ["", "## Change files", "", f"{change_files_note(rep).capitalize()}.", ""]
        out += [f"- {_cell(x)}" for x in lines]
    if rep.vars:
        out += ["", "Vars: " + ", ".join(f"`{k}={v}`" for k, v in rep.vars.items())]
    if rep.resumed:
        out += ["", f"Resumed; done earlier and skipped: {', '.join(rep.skipped_nodes) or 'none'}."]
    out += ["", reconciled_line(rep)]
    gl = guard_line(rep)
    if gl:
        out += ["", gl + "."]
    if rep.errors:
        out += ["", "## Errors", ""] + [f"- {_cell(e)}" for e in rep.errors]
    if rep.warnings:
        out += ["", "## Warnings", ""] + [f"- {_cell(w)}" for w in rep.warnings]
    out += [
        "",
        "## Sources",
        "",
        "| Source | Type | Rows | Keys | Requests | Reached an output |",
        "|---|---|---|---|---|---|",
    ]
    for name, s in rep.sources.items():
        out.append(
            f"| {name} | {s.get('type', '')} | {s.get('rows', '')} | {s.get('keys', '')} | "
            f"{s.get('pages', '')} | {_cell(reached_text(rep.row_usage.get(name)))} |"
        )
    flagged = [(n, e) for n, e in rep.row_usage.items() if e.get("flagged")]
    if flagged:
        out += ["", "## Rows not used", ""]
        out += [
            f"- **{_cell(n)}**: {e['read']:,} rows read, {e['reached']:,} reached an output "
            f"(traced by `{_cell(e.get('key') or '')}`). Check the steps that read it; a "
            "lookup or reference source can say `expect_unused: true`."
            for n, e in flagged
        ]
    out += ["", "## Steps", "", "| Step | Rows |", "|---|---|"]
    out += [f"| {k} | {v} |" for k, v in rep.steps.items()]
    out += [
        "",
        "## Destinations",
        "",
        "| # | Destination | Target | Action | Status | Rows | Selected | Create | Update "
        "| Upsert | Delete | Append | Write | Skip | Invalid | Failed | Written "
        "| Placeholder ids |",
        "|" + "---|" * 18,
    ]
    for d in rep.destinations:
        ph = f"{d.placeholders_made} made" if d.placeholders_made else ""
        if d.placeholder_rows:
            ph += (", " if ph else "") + f"{d.placeholder_rows} rows use them"
        out.append(
            "| "
            + " | ".join(
                _cell(x)
                for x in [
                    d.index + 1,
                    d.label,
                    d.target,
                    d.action or "",
                    d.status,
                    d.rows_in,
                    d.rows_selected,
                    *_ops(d),
                    d.skipped,
                    d.invalid,
                    d.failed,
                    d.written,
                    ph,
                ]
            )
            + " |"
        )
    if rep.checks:
        out += [
            "",
            "## Checks",
            "",
            "| Table | Check | Severity | Result | Detail |",
            "|---|---|---|---|---|",
        ]
        for c in rep.checks:
            mark = "pass" if c.passed else "FAIL"
            detail = c.message + (f" (sample: `{c.sample_file}`)" if c.sample_file else "")
            out.append(
                f"| {_cell(c.table or c.node)} | {_cell(c.check)} | {c.severity} | {mark} | "
                f"{_cell(detail)} |"
            )
    grows = guard_rows(rep)
    if grows:
        out += [
            "",
            "## Guards",
            "",
            "| " + " | ".join(GUARD_HEAD) + " |",
            "|" + "---|" * len(GUARD_HEAD),
        ]
        out += ["| " + " | ".join(_cell(x) for x in r) + " |" for r in grows]
        for d in rep.destinations:
            for g in d.guards:
                for ex in g.get("examples") or []:
                    out.append(f"- {_cell(d.label)}, {_cell(g.get('guard'))}: {_cell(ex)}")
    out += profile_markdown(rep.profiles)
    recon = [d for d in rep.destinations if d.reconciliation]
    if recon:
        out += [
            "",
            "## Reconciliation",
            "",
            "| Destination | Input | Filtered | Written | Unchanged | Skipped | Rejected "
            "| Not sent | Held by guards | OK |",
            "|" + "---|" * 10,
        ]
        for d in recon:
            r = d.reconciliation
            vals = [r.get(k, 0) for k in ("input", "filtered", "written", "unchanged")]
            vals += [r.get(k, 0) for k in ("skipped", "rejected", "not_sent", "held_by_guard")]
            out.append(
                f"| {_cell(d.label)} | "
                + " | ".join(str(v) for v in vals)
                + f" | {'✓' if d.reconciled else '✗'} |"
            )
    for d in rep.destinations:
        if d.verify is not None:
            v = d.verify
            out += [
                "",
                f"Verify {_cell(d.label)}: {v.get('present', 0)} written records found, "
                f"{v.get('missing', 0)} missing, {v.get('sampled', 0)} sampled, "
                f"{len(v.get('differences') or [])} differences.",
            ]
    for d in rep.destinations:
        if not (d.warnings or d.errors or d.first_invalid or d.samples):
            continue
        out += ["", f"### {d.index + 1}. {d.label}", ""]
        out += [f"- **Error:** {_cell(e)}" for e in d.errors]
        out += [f"- Warning: {_cell(w)}" for w in d.warnings]
        if d.first_invalid:
            out += [
                "",
                f"First invalid rows (of {d.invalid}):",
                "",
                "| Row | Code | Message |",
                "|---|---|---|",
            ]
            out += [
                f"| {i['row']} | {_cell(i['code'])} | {_cell(i['message'])} |"
                for i in d.first_invalid
            ]
        if d.samples:
            out += ["", "Sample payloads:", "", "```json"]
            out += [json.dumps(s, default=str) for s in d.samples]
            out += ["```"]
    out += ["", f"Database with every table: `{rep.database}`", ""]
    return "\n".join(out)


def _profile_cells(c: dict[str, Any]) -> list[str]:
    top = ", ".join(f"{t.get('value')} ({t.get('count')})" for t in (c.get("top_values") or [])[:3])
    length = (
        f"{c.get('min_length')}-{c.get('max_length')}" if c.get("min_length") is not None else ""
    )
    vals = (
        c.get("column"),
        c.get("inferred_type"),
        c.get("null_pct"),
        c.get("distinct"),
        c.get("min"),
        c.get("max"),
        length,
        top,
    )
    return [str(x if x is not None else "") for x in vals]


PROFILE_HEAD = ("Column", "Type", "Empty %", "Distinct", "Min", "Max", "Length", "Top values")


def profile_markdown(profiles: dict[str, Any]) -> list[str]:
    """Markdown sections for the profiles of a run's profile steps."""
    out: list[str] = []
    for step, p in profiles.items():
        out += [
            "",
            f"## Profile: {_cell(step)} ({p.get('rows', 0)} rows of {_cell(p.get('table', ''))})",
            "",
            "| " + " | ".join(PROFILE_HEAD) + " |",
            "|" + "---|" * len(PROFILE_HEAD),
        ]
        for c in p.get("columns", []):
            out.append("| " + " | ".join(_cell(x) for x in _profile_cells(c)) + " |")
        keys = p.get("keys") or []
        if keys:
            text = "; ".join(f"{', '.join(k['columns'])} ({k['strength']})" for k in keys)
            out += ["", f"Candidate keys: {_cell(text)}."]
        deps = p.get("dependencies") or []
        if deps:
            text = "; ".join(
                f"{d['determinant']} -> {d['dependent']} ({d['strength']})" for d in deps
            )
            out += ["", f"Dependencies: {_cell(text)}."]
    return out


def print_profile(step: str, p: dict[str, Any], console: Console) -> None:
    t = Table(title=f"Profile {step}: {p.get('rows', 0)} rows of {p.get('table', '')}")
    for c in PROFILE_HEAD:
        t.add_column(c, justify="right" if c in ("Empty %", "Distinct") else "left")
    for c in p.get("columns", []):
        t.add_row(*(escape(x) for x in _profile_cells(c)))
    console.print(t)
    for k in p.get("keys") or []:
        console.print(
            escape(f"Candidate key: {', '.join(k['columns'])} (strength {k['strength']})"),
            soft_wrap=True,
        )
    for d in p.get("dependencies") or []:
        console.print(
            escape(f"{d['determinant']} -> {d['dependent']} (strength {d['strength']})"),
            soft_wrap=True,
        )


def print_report(rep: JobReport, console: Console) -> None:
    colour = {
        "ok": "green",
        "planned": "green",
        "completed_with_errors": "yellow",
        "stopped": "yellow",
    }.get(rep.status, "red")
    kind = _kind(rep)
    for m in rep.environment_errors:
        console.print(
            f"[bold red]ENVIRONMENT MISMATCH (a real run is refused):[/bold red] {escape(m)}",
            soft_wrap=True,
        )
    src = Table(title=f"{kind} {rep.run_id} of {rep.job} ({rep.profile}): sources and steps")
    for c in ("Table", "Kind", "Rows", "Requests", "Reached an output"):
        src.add_column(c, justify="right" if c in ("Rows", "Requests") else "left")
    for name, s in rep.sources.items():
        e = rep.row_usage.get(name)
        reached = escape(reached_text(e))
        if e and e.get("flagged"):
            reached = f"[yellow]{reached}[/yellow]"
        src.add_row(
            name,
            f"source ({s.get('type')})",
            str(s.get("rows", "")),
            str(s.get("pages", "")),
            reached,
        )
    for name, n in rep.steps.items():
        src.add_row(name, "step", str(n), "", "")
    console.print(src)
    for e in rep.dry_run_inputs:
        console.print(f"[cyan]Dry-run input:[/cyan] {escape(e.get('note', ''))}", soft_wrap=True)
    if rep.acting_as:
        console.print(f"Acting as {escape(acting_label(rep))} (Run as on the profile)")
    differ = rep.stored_differently
    title = f"Destinations: [{colour}]{rep.status}[/{colour}]"
    if differ:
        title += f" [yellow](warning: {stored_differently(differ)})[/yellow]"
    t = Table(title=title)
    t.add_column("#", justify="right")
    t.add_column("Destination")
    t.add_column("Target")
    t.add_column("Status")
    for c in ("Rows", "Create", "Update", "Upsert", "Delete", "File", "Skip", "Invalid", "Failed"):
        t.add_column(c, justify="right")
    t.add_column("Placeholders")
    for d in rep.destinations:
        c = d.counts
        ph = ""
        if d.placeholders_made:
            ph = f"{d.placeholders_made} made"
        if d.placeholder_rows:
            ph += (", " if ph else "") + f"{d.placeholder_rows} used"
        t.add_row(
            str(d.index + 1),
            escape(d.label),
            escape(f"{d.action or ''} {d.target}".strip()),
            d.status,
            str(d.rows_selected),
            *(str(c.get(k, 0) or "") for k in ("create", "update", "upsert", "delete")),
            str((c.get("append", 0) + c.get("write", 0)) or ""),
            str(d.skipped or ""),
            str(d.invalid or ""),
            str(d.failed or ""),
            ph,
        )
    console.print(t)
    for step, p in rep.profiles.items():
        print_profile(step, p, console)
    for d in rep.destinations:
        for e in d.errors:
            console.print(f"[red]Error[/red] {escape(d.label)}: {escape(e)}", soft_wrap=True)
        for w in d.warnings:
            console.print(
                f"[yellow]Warning[/yellow] {escape(d.label)}: {escape(w)}", soft_wrap=True
            )
        for i in d.first_invalid[:5]:
            console.print(
                escape(f"  invalid row {i['row']}: {i['code']}: {i['message']}"), soft_wrap=True
            )
        line = read_back_line(d)
        if line:
            loud = d.stored_differently or (d.read_back or {}).get("error")
            style = "bold yellow" if loud else ""
            console.print(f"{escape(d.label)}: {escape(line)}", soft_wrap=True, style=style)
    if rep.checks:
        ct = Table(title="Checks")
        for c in ("Table", "Check", "Severity", "Result", "Detail"):
            ct.add_column(c)
        for c in rep.checks:
            res = "[green]pass[/green]" if c.passed else "[red]FAIL[/red]"
            ct.add_row(
                escape(c.table or c.node), escape(c.check), c.severity, res, escape(c.message)
            )
        console.print(ct)
    for w in rep.warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(w)}", soft_wrap=True)
    for e in rep.errors:
        if not any(e.endswith(x) for d in rep.destinations for x in d.errors):
            console.print(f"[red]Error:[/red] {escape(e)}", soft_wrap=True)
    grows = guard_rows(rep)
    if grows:
        gt = Table(title="Guards")
        for c in GUARD_HEAD:
            gt.add_column(
                c, justify="right" if c in ("Checked", "Failed", "Clamped", "Held") else "left"
            )
        for r in grows:
            cells = [escape(str(x)) for x in r]
            if r[5]:
                cells[5] = f"[red]{cells[5]}[/red]"
            gt.add_row(*cells)
        console.print(gt)
        gl = guard_line(rep)
        if gl:
            console.print(escape(gl), soft_wrap=True)
    lines = change_file_lines(rep)
    if lines:
        console.print(f"Change files ({change_files_note(rep)}):", soft_wrap=True)
        for x in lines:
            console.print(f"  {escape(x)}", soft_wrap=True)
    line = reconciled_line(rep)
    style = "green" if rep.reconciled else "red" if rep.reconciled is False else "dim"
    console.print(f"[{style}]{escape(line)}[/{style}]", soft_wrap=True)
    if rep.status == "stopped":
        console.print(
            f"Stopped; continue with: d365 run <job file> --resume {rep.run_id}", soft_wrap=True
        )
    console.print(f"Logs: {escape(rep.log_dir)}", soft_wrap=True)
