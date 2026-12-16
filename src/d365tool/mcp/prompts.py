"""MCP prompts: short instruction messages that point at the tools and resources to use.
Listed only while MCP is active."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from d365tool.mcp.server import ServerContext, audited


def build_load_job(file_description: str, entity: str) -> str:
    return f"""\
Build a job that loads a file into the table `{entity}`.

The file: {file_description}

1. Read the resources `d365://schema/job`, `d365://examples/csv-to-dataverse-upsert` and \
`d365://help/fields/destination.dataverse`.
2. Call `describe_entity` for `{entity}` (and for the tables its lookups point at) to get \
attribute names, types, option values and alternate keys.
3. Write the job: a source for the file, optional SQL steps to shape the rows, and a Dataverse \
destination with `match`, `columns` (lookups and option labels where needed) and `checks` \
(not_null, unique, row_count) that stop the run on bad data.
4. Save it with `create_job` when the Jobs authoring tools are listed; it validates first. \
Otherwise show the YAML and call `validate_job`.
5. Call `validate_job`, then `dry_run_job`, and report the counts. Do not run it for real \
without asking."""


def explain_job(job: str) -> str:
    return f"""\
Explain the job `{job}`.

1. Read it with `get_job` (or find it with `list_jobs`) and call `validate_job` on it.
2. Describe, in order: what each source reads, what each step does to the rows, and what each \
destination writes (table, action, how rows are matched, how columns are mapped, how errors \
are handled).
3. Name the checks that guard the run and what they stop.
4. List risks: actions that delete or overwrite data, matching on non-unique fields, columns \
that are not mapped, and anything that depends on another job.
5. Offer a `dry_run_job` to see the counts; do not run the job for real."""


def convert_ssis_script(job: str, step: str) -> str:
    return f"""\
The step `{step}` of the job `{job}` holds a script that was carried over from an imported \
package. Rewrite it so the tool runs it natively.

1. Read the job with `get_job` and find the step; note which tables it reads and writes.
2. Work out what the script does, line by line, from its code and its comments.
3. Prefer, in this order: a SQL step, a built-in transform (see `d365://schema/job` and \
`d365://help/fields/step`), then a script step as the last resort.
4. Change only that step with `update_job`, keeping the table names other steps read.
5. Call `validate_job`, then `dry_run_job`, and compare the counts with what the old step \
produced. Report any difference."""


def review_dry_run(run_id: int) -> str:
    return f"""\
Review the dry run {run_id} and say whether the job is safe to run for real.

1. Call `run_status` with run_id {run_id}; it returns the counts, the reconciliation and the \
top errors first. Add `detail=true` only when you need the full report.
2. Check that every destination reconciles (each input row is written, unchanged, skipped, \
rejected or filtered) and that the creates, updates and deletes match what the job is meant \
to do.
3. Look at rejected and invalid rows with `data_viewer_rows` (a destination's `_errors` table); \
use `columns` and `max_rows` to keep the output small.
4. Check the warnings: placeholder ids, rows with no key, lookups that found nothing.
5. End with a verdict (safe, safe after a fix, or not safe), the reasons, and the next step. \
Do not run the job for real."""


def investigate_failed_run(run_id: int) -> str:
    return f"""\
Find out why run {run_id} failed and propose a fix.

1. Call `run_status` with run_id {run_id} for the status, counts and top errors.
2. Call `run_events` for the run (poll with `since`) and read the events around the first \
error: which node failed, after how many rows.
3. Look at the staged rows of that node with `data_viewer_rows` (use `columns` and `max_rows`).
4. Read the job (`get_job`, or `list_jobs`) and call `validate_job` to catch structural causes.
5. Explain the cause in plain words and propose the smallest change that fixes it; apply it \
with `update_job` only if asked. Then suggest a `dry_run_job`. Do not re-run anything that \
writes without asking."""


PROMPT_FUNCS: dict[str, Callable[..., str]] = {
    "build_load_job": build_load_job,
    "explain_job": explain_job,
    "convert_ssis_script": convert_ssis_script,
    "review_dry_run": review_dry_run,
    "investigate_failed_run": investigate_failed_run,
}


def register(server: MCPServer, ctx: ServerContext) -> None:
    async def render(name: str, args: dict[str, Any]) -> str:
        async def go() -> str:
            return PROMPT_FUNCS[name](**args)

        try:
            return await audited(ctx, "prompt", None, {"prompt": name, **args}, go)
        except ToolError as e:
            raise ValueError(str(e)) from e

    @server.prompt(
        name="build_load_job", description="Build a job that loads a described file into an entity."
    )
    async def build_load_job_prompt(file_description: str, entity: str) -> str:
        return await render(
            "build_load_job", {"file_description": file_description, "entity": entity}
        )

    @server.prompt(
        name="explain_job", description="Explain what a job does, step by step, and what to check."
    )
    async def explain_job_prompt(job: str) -> str:
        return await render("explain_job", {"job": job})

    @server.prompt(
        name="convert_ssis_script",
        description="Rewrite an imported script step as steps the tool runs natively.",
    )
    async def convert_ssis_script_prompt(job: str, step: str) -> str:
        return await render("convert_ssis_script", {"job": job, "step": step})

    @server.prompt(
        name="review_dry_run",
        description="Review a dry run's counts and reconciliation before a real run.",
    )
    async def review_dry_run_prompt(run_id: int) -> str:
        return await render("review_dry_run", {"run_id": run_id})

    @server.prompt(
        name="investigate_failed_run", description="Find why a run failed and propose a fix."
    )
    async def investigate_failed_run_prompt(run_id: int) -> str:
        return await render("investigate_failed_run", {"run_id": run_id})
