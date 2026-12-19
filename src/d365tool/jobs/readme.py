"""The review workbook's Read me sheet: a plain-language account of a run.

What kind of run it was and where, what the job does (its `description` and
`review_notes`), every exception and edge case the run met (checks, guards, numbers with
more decimals than their column keeps, rejected rows, rows held back, records read back
stored differently than sent, rows not used, environment mismatches, records changed since
the review, dry-run inputs and the files that list exceptions) and how to read the other
sheets.

`readme(run, parts)` returns the content as plain data; `jobs.review` writes it as the
first sheet and keeps it in `review.json` for the app's preview.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from d365tool.jobs.review import Part, Run

SHEET = "Read me"
EXCEPTION_HEAD = ["Kind", "Where", "Severity / on fail", "Result", "Rows", "What it means"]

CHECK_MEANS = {
    "row_count": "the table's row count is in the expected range",
    "not_null": "the columns are never empty",
    "unique": "no two rows share the same values",
    "accepted_values": "every value is one of the accepted values",
    "references": "every value exists in the table it refers to",
    "expression": "the condition holds on every row",
    "sql": "the query finds no rows",
    "freshness": "the newest date is recent enough",
}
ON_FAIL_MEANS = {
    "stop": "the destination stops before anything is written",
    "review": "the row is held back for review (not written)",
    "skip": "the row is held back without a note",
    "clamp": "the nearest allowed value is written instead",
    "warn": "the row is written and reported",
}


@dataclass
class About:
    """What one job does: shown under "What the job does"."""

    title: str = ""
    description: str = ""
    notes: list[str] = field(default_factory=list)


def _n(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def kind_text(run: Run) -> str:
    """One sentence: what kind of run this was."""
    revert = run.revert or {}
    if run.dry_run:
        why = " (the environment is read-only)" if run.dry_reason == "read_only" else ""
        return (
            f"Dry run{why}: nothing was written anywhere. The sources were read and every "
            "change was simulated; the sheets show what a real run would do."
        )
    if run.local_only:
        return (
            "Local files only: nothing was written to the environment. The environment's "
            "changes were planned as on a dry run; file outputs were written."
        )
    if revert.get("reverted_by"):
        return _reverted_text(revert["reverted_by"])
    text = "Real run: the changes on the destination sheets were sent to the environment."
    if run.applied_from:
        text += f" It wrote the reviewed plan of dry run {run.applied_from}."
    return text


def _reverted_text(by: Any) -> str:
    return (
        f"Real run, since reverted: run {by} undid its changes. The sheets show what this run "
        "had written."
    )


def _where(task: str, text: str) -> str:
    return f"task {task}: {text}" if task else text


def _check_rows(run: Run) -> list[list[Any]]:
    out = []
    for c in run.checks:
        severity = str(c.get("severity") or "error")
        where = _where(str(c.get("task") or ""), f"{c.get('table') or c.get('node') or ''}")
        name = str(c.get("check") or c.get("type") or "check")
        means = CHECK_MEANS.get(str(c.get("type") or ""), "the check's condition holds")
        msg = str(c.get("message") or "").rstrip(".")
        if c.get("passed"):
            result, rows = "passed", None
            text = f"Checks that {means}. Passed: nothing to do."
        else:
            result, rows = "FAILED", _n(c.get("failing")) or None
            text = f"Checks that {means}. {msg + '. ' if msg else ''}"
            if severity == "error":
                text += (
                    "An error check stops a real run before it writes. Fix the data (or the "
                    "check) and dry run again."
                )
            else:
                text += "A warning only: the run carries on. Look at the rows it found."
            if c.get("sample_file"):
                text += f" Failing rows: {c['sample_file']}."
        out.append(["Check", f"{where} {name}".strip(), severity, result, rows, text])
    return out


def _guard_rows(run: Run, parts: list[Part]) -> list[list[Any]]:
    out = []
    for p in parts:
        where = _where(p.task, p.destination)
        for g in p.guards:
            on_fail = str(g.get("on_fail") or "")
            failed, held, clamped = _n(g.get("failed")), _n(g.get("held")), _n(g.get("clamped"))
            rule = str(g.get("rule") or "")
            if g.get("value") is not None and g.get("kind") == "total":
                rule += f" = {g['value']}"
            name = str(g.get("guard") or "guard")
            if g.get("field"):
                name += f" ({g['field']})"
            if failed:
                result = f"{failed:,} failed"
                text = f"Rule {rule}: on fail {ON_FAIL_MEANS.get(on_fail, on_fail)}."
                counts = [
                    f"{held:,} held back" if held else "",
                    f"{clamped:,} clamped" if clamped else "",
                ]
                counts = [c for c in counts if c]
                if counts:
                    text += " " + ", ".join(counts).capitalize() + "."
                examples = [str(x) for x in g.get("examples") or []][:3]
                if examples:
                    text += " For example: " + "; ".join(examples) + "."
                text += " See the Guards sheet and the 'guards' column of the destination sheet."
            else:
                result = "passed"
                text = f"Rule {rule}: every row checked passed."
                if _n(g.get("not_checked")):
                    text += (
                        f" {_n(g['not_checked']):,} rows could not be checked (no current value)."
                    )
            out.append(["Guard", f"{where}: {name}", on_fail, result, failed or None, text])
        if p.guard_stop:
            what = "a real run stops here" if run.dry_run else "the run stopped here"
            out.append(
                [
                    "Guard stop",
                    where,
                    "stop",
                    what,
                    None,
                    "A guard with on_fail stop failed, so nothing is written to this "
                    "destination. Fix the data or the guard and dry run again.",
                ]
            )
    return out


def _part_rows(run: Run, parts: list[Part]) -> list[list[Any]]:
    out = []
    for p in parts:
        where = _where(p.task, p.destination)
        if p.rejected:
            out.append(
                [
                    "Rejected rows",
                    where,
                    "",
                    "not sent",
                    p.rejected,
                    "These rows would not be sent (an invalid value, a missing key or "
                    "lookup): the Rejected sheet has each row's reason. Fix the input and "
                    "dry run again.",
                ]
            )
        if p.held:
            out.append(
                [
                    "Held by guards",
                    where,
                    "",
                    "not written",
                    p.held,
                    "Rows a guard held back: listed on the destination sheet with what the "
                    "guard found ('guards' column). Check them; correct the data or the guard "
                    "to let them through.",
                ]
            )
        if p.changed_since:
            out.append(
                [
                    "Changed since review",
                    where,
                    "",
                    "not written",
                    p.changed_since,
                    "These records changed in the environment after the dry run read them, "
                    "so they were not written"
                    + (f"; listed in {p.changed_file}" if p.changed_file else "")
                    + ". Dry run again to review the current values.",
                ]
            )
    return out


PRECISION_MEANS = {
    "stop": "so nothing is written to this destination",
    "warn": "they are written as they are and Dynamics stores them rounded",
    "round": "they are rounded half up to the column's decimals before writing",
}


def _precision_rows(run: Run) -> list[list[Any]]:
    out = []
    for p in run.precision:
        mode = str(p.get("mode") or "stop")
        for f in p.get("findings") or []:
            where = _where(str(p.get("task") or ""), f"{p.get('destination')}: {f.get('field')}")
            n, rows = _n(f.get("decimals")), _n(f.get("rows"))
            ex = (f.get("examples") or [["", ""]])[0]
            if mode == "stop":
                result = "a real run stops here" if run.dry_run else "the run stopped here"
                then = (
                    "Round the values in the job, or change the field's precision in "
                    "Dynamics, and dry run again."
                )
            else:
                result = "stored rounded" if mode == "warn" else "rounded"
                then = "The destination sheet shows the stored value; its note the value given."
            text = (
                f"{f.get('field')} keeps {n} decimal{'' if n == 1 else 's'} in this "
                f"environment; {rows:,} row{' has' if rows == 1 else 's have'} more "
                f"({ex[0]} {'would be' if mode == 'stop' else 'is'} stored as {ex[1]}). "
                f"precision: {mode}: {PRECISION_MEANS.get(mode, mode)}. {then}"
            )
            out.append(["Field precision", where, mode, result, rows, text])
    return out


def _read_back_rows(run: Run) -> list[list[Any]]:
    out = []
    for b in run.read_back:
        where = _where(str(b.get("task") or ""), str(b.get("destination") or ""))
        verified, differ = _n(b.get("verified")), _n(b.get("differ"))
        missing = _n(b.get("not_found"))
        if b.get("error"):
            out.append(
                [
                    "Read back",
                    where,
                    "warning",
                    "not checked",
                    None,
                    f"The records written could not be read back ({b['error']}), so the "
                    "values stored were not compared with the ones sent. Check a few records "
                    "in Dynamics.",
                ]
            )
            continue
        total = verified + differ + missing
        if differ:
            ex = (b.get("examples") or [{}])[0]
            text = (
                f"After writing, the run read back the {total:,} records it wrote: "
                f"{differ:,} hold a value other than the one sent"
                + (
                    f" (for example {ex.get('column')}: sent {ex.get('sent')}, stored "
                    f"{ex.get('stored')})"
                    if ex
                    else ""
                )
                + ". The Stored differently sheet lists each value. Dynamics may keep fewer "
                "decimals than were sent, or a plug-in, workflow or business rule changed "
                "the record."
            )
            out.append(["Stored differently", where, "", "needs a look", differ, text])
        elif missing:
            out.append(
                [
                    "Read back",
                    where,
                    "",
                    "not found",
                    missing,
                    f"{missing:,} of the {total:,} records written were not found when read "
                    "back (deleted since, or not readable by this user).",
                ]
            )
        else:
            out.append(
                [
                    "Read back",
                    where,
                    "",
                    "passed",
                    verified or None,
                    f"After writing, the run read back the {verified:,} records it wrote: "
                    "every value is stored as sent.",
                ]
            )
    return out


def _usage_rows(run: Run) -> list[list[Any]]:
    out = []
    for name, e in run.row_usage.items():
        unused = _n(e.get("unused"))
        if not unused or e.get("note") == "no destination reads it":
            continue
        reached = f"{_n(e.get('reached')):,} of {_n(e.get('read')):,} rows read reached an output."
        if e.get("flagged"):
            result = "flagged"
            text = (
                f"{reached} Check the steps that read it: a join or filter may drop rows it "
                "shouldn't. A lookup or reference source can say expect_unused: true."
            )
        elif e.get("expect_unused"):
            result = "expected"
            text = f"{reached} Expected: the source is marked expect_unused."
        else:
            result = ""
            text = f"{reached} The other rows were left out by the job's steps (filters, joins)."
        out.append(["Rows not used", name, "", result, unused, text])
    return out


def _file_rows(run: Run) -> list[list[Any]]:
    out = []
    for f in run.exception_files:
        rows = _n(f.get("rows"))
        where = _where(str(f.get("task") or ""), str(f.get("destination") or ""))
        text = str(f.get("description") or "Lists exceptions to follow up").rstrip(".") + "."
        if f.get("path"):
            text += f" File: {f['path']}"
            if f.get("real_path") and f["real_path"] != f["path"]:
                text += f" (the dry-run copy; a real run writes {f['real_path']})"
            elif run.dry_run and not f.get("real_path"):
                text += " (a preview in the run folder; a real run writes the file)"
            text += "."
        if not rows:
            text += " No rows: nothing to follow up."
        out.append(["Exception list", where, "", f"{rows:,} rows", rows, text])
    return out


def exception_rows(run: Run, parts: list[Part]) -> tuple[list[list[Any]], int]:
    """(rows of the exceptions table, how many of them need attention)."""
    mismatch = [
        [
            "Environment mismatch",
            "",
            "error",
            "a real run is refused",
            None,
            f"{m}. Run it on the job's own environment, or set cross_environment: true when "
            "this is on purpose.",
        ]
        for m in run.environment_errors
    ]
    inputs = [
        [
            "Dry-run input",
            "",
            "",
            "",
            None,
            f"{x.rstrip('.')}. The source read a dry-run copy an earlier task of this flow "
            "dry run made, not the real file.",
        ]
        for x in run.dry_run_inputs
    ]
    checks = _check_rows(run)
    guards = _guard_rows(run, parts)
    rows = mismatch + checks + guards + _precision_rows(run) + _part_rows(run, parts)
    rows += _read_back_rows(run) + _usage_rows(run) + _file_rows(run) + inputs
    return rows, sum(1 for r in rows if needs_look(r))


def needs_look(row: list[Any]) -> bool:
    """An exceptions row a reviewer should look at (shown in red): a failure, rows left
    out or not written, a mismatch, or an exception list with rows."""
    if row[0] == "Exception list":
        return bool(row[4])
    return row[0] != "Dry-run input" and str(row[3]) not in ("passed", "expected", "")


def how_to_read(run: Run, parts: list[Part]) -> list[list[str]]:
    real = not run.dry_run and not run.local_only
    sheets = [s for p in parts for s in p.sheets]
    out = [
        [
            "Summary",
            "The run, its environment and mode; one line per destination with the "
            + ("counts done" if real else "planned counts")
            + ", changed, unchanged and rejected rows; then Rows not used per source.",
        ]
    ]
    if sheets:
        text = (
            "One row per record: action and key, then for every column '<column> (was)', "
            "its value in the environment now (empty for a create), beside '<column> (will "
            "be)', the value the run writes, as Dynamics stores it. A shaded cell is a value "
            "that changes. "
            "'changed' lists the columns that change; 'note' says when a row is unchanged, "
            "new or held back."
        )
        if real:
            text += " 'result' and 'error' say what happened to each row."
        out.append([", ".join(sheets[:6]) + (", ..." if len(sheets) > 6 else ""), text])
    if any(p.guards for p in parts):
        out.append(
            [
                "Guards",
                "One line per guard rule: rows checked, passed, failed (in red), clamped and "
                "held back, with examples.",
            ]
        )
    if any(p.rejected for p in parts):
        out.append(["Rejected", "The rows that would not be sent, with the code and reason."])
    if any(b.get("differ") for b in run.read_back):
        out.append(
            [
                "Stored differently",
                "After the run wrote, each value read back from a record that differs from "
                "the one sent: row, record, column, sent and stored.",
            ]
        )
    out.append(
        [
            "Tip",
            "Every sheet's header row has filters: filter 'changed' for non-empty values to "
            "see only the rows that change.",
        ]
    )
    return out


def readme(run: Run, parts: list[Part]) -> dict[str, Any]:
    """The Read me content: facts, what the job does, exceptions and how to read the rest."""
    from d365tool.jobs.review import _when

    env = run.environment_url or ""
    if run.profile:
        env = f"{env} (profile {run.profile})" if env else f"profile {run.profile}"
    facts = [
        ["This run", kind_text(run)],
        ["Environment", env or "not recorded"],
        ["Flow" if run.kind == "flow" else "Job", run.name],
        ["Run", f"{run.run_id}" + (f", started {_when(run.started_at)}" if run.started_at else "")],
    ]
    about: list[list[str]] = []
    for a in run.about:
        prefix = f"{a.title}: " if a.title else ""
        if a.description:
            about.append([f"{prefix}what it does" if prefix else "What it does", a.description])
        for n in a.notes:
            about.append([f"{prefix}review note" if prefix else "Review note", n])
    if not about:
        about.append(
            [
                "",
                "The job has no description or review_notes. Its owner can add review_notes "
                "(business rules and edge cases) to show them here.",
            ]
        )
    rows, attention = exception_rows(run, parts)
    if attention:
        lead = (
            f"{attention} item{'' if attention == 1 else 's'} below need"
            f"{'s' if attention == 1 else ''} a look"
            + (" before a real run." if run.dry_run else ".")
        )
    else:
        lead = "Nothing needs attention: no check or guard failed and no row was left out."
    return {
        "title": SHEET,
        "kind": kind_text(run),
        "facts": facts,
        "about": about,
        "exceptions": {
            "lead": lead,
            "attention": attention,
            "columns": EXCEPTION_HEAD,
            "rows": rows,
            "look": [needs_look(r) for r in rows],
        },
        "how": how_to_read(run, parts),
    }


def reverted(content: dict[str, Any], revert: dict[str, Any] | None) -> dict[str, Any]:
    """The Read me of a real run reverted after its workbook was written: says so."""
    if not revert or not revert.get("reverted_by") or not content:
        return content
    text = _reverted_text(revert["reverted_by"])
    facts = [[k, text if k == "This run" else v] for k, v in content.get("facts") or []]
    return {**content, "kind": text, "facts": facts}
