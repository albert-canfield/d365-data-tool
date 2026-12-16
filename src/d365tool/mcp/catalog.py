"""What the server offers besides tools: resources and prompts (names and one-line
descriptions, shared by the server and the MCP page)."""

from __future__ import annotations

RESOURCES: list[tuple[str, str]] = [
    ("d365://schema/job", "JSON Schema of a job file, with descriptions and examples."),
    ("d365://schema/flow", "JSON Schema of a flow file."),
    ("d365://schema/checks", "JSON Schema of the `checks:` list."),
    ("d365://help/fields", "Help for every job and flow field: text, format and examples."),
    ("d365://help/fields/{prefix}", "The same, for one family of fields, e.g. source.csv."),
    ("d365://help/sql", "SQL cheat sheet: what runs on the server and what runs locally."),
    ("d365://help/fetchxml", "FetchXML cheat sheet with the filter operators."),
    ("d365://examples/{name}", "A small, valid example job or flow (see list_examples)."),
    ("d365://{profile}/entities", "Entities of an open environment."),
    (
        "d365://{profile}/entities/{logical_name}",
        "One entity's attributes, keys and relationships.",
    ),
]

PROMPTS: list[tuple[str, str]] = [
    ("build_load_job", "Build a job that loads a described file into an entity."),
    ("explain_job", "Explain what a job does, step by step, and what to check."),
    ("convert_ssis_script", "Rewrite an imported script step as steps the tool runs natively."),
    ("review_dry_run", "Read a dry run's counts and reconciliation and say if it is safe to run."),
    ("investigate_failed_run", "Find why a run failed and propose a fix."),
]

TIPS: list[str] = [
    "Use one server for all open environments; tools take a profile argument, which can be "
    "left out while exactly one environment is open.",
    "Keep writes behind approval: turn on Require approval in the app, so every execute_plan "
    "waits for you.",
    "Work in the order validate, then dry run, then run. validate_job and dry_run_job change "
    "no data.",
    "Ask for summaries first: dry_run_job and run_status return counts and the top errors; "
    "pass detail=true only when you need the full report.",
]
