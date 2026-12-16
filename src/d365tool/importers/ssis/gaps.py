"""What each SSIS / KingswaySoft feature maps to in this tool, and what is still missing."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Gap:
    feature: str
    equivalent: str
    status: str  # exists | partial | planned | missing
    phase: str
    to_build: str


# Job runner (Phase 4) is needed by every converted job; it is listed once.
CATALOGUE: dict[str, Gap] = {
    "job_runner": Gap(
        "Running a converted package",
        "`d365 run job.yaml` (YAML job model exists: d365tool.jobs)",
        "planned",
        "4",
        "Runner: load sources into SQLite, run steps in execution_order(), call the write "
        "engine per destination, register d365tool.jobs.sqlfuncs, record a run.",
    ),
    "connection_crm": Gap(
        "Dynamics CRM connection manager",
        "Named profile (`d365 profile add`)",
        "exists",
        "0",
        "Nothing; set `profile:` in each job.",
    ),
    "dataverse_source": Gap(
        "KingswaySoft Dataverse Source",
        "`sources: {type: dataverse, fetchxml: ...}`",
        "partial",
        "1 / 4",
        "FetchXML paging exists (client.fetchxml); the runner must name columns as "
        "KingswaySoft did: linked attributes as `alias.attr`, lookups by logical name "
        "(not `_x_value`), and `<attr>name` formatted-value columns.",
    ),
    "fetchxml": Gap(
        "FetchXML query text",
        "Kept verbatim in the job",
        "exists",
        "1",
        "Nothing (no FetchXML -> SQL translation exists or is needed).",
    ),
    "flat_file_source": Gap(
        "Flat File Source (Premium)",
        "`sources: {type: csv}`",
        "partial",
        "4",
        "CSV reader exists for `d365 load` (write.readers); add encoding (cp1252), "
        "quote and skip-rows options and load into SQLite.",
    ),
    "excel_source": Gap(
        "Excel Source",
        "`sources: {type: xlsx}`",
        "partial",
        "4",
        "xlsx reader exists (write.readers); wire into the runner.",
    ),
    "derived_column": Gap(
        "Derived Column (Premium)",
        "SQL step (`SELECT *, expr AS col`)",
        "partial",
        "4",
        "Expressions are translated by the importer; the runner must execute steps.",
    ),
    "conditional_split": Gap(
        "Conditional Split",
        "WHERE clause on the next step, or destination `when:`",
        "partial",
        "4",
        "Runner support for `when:`.",
    ),
    "multicast": Gap(
        "Multicast",
        "Several steps/destinations read the same table",
        "partial",
        "4",
        "Nothing beyond the runner.",
    ),
    "sort": Gap("Sort", "SQL ORDER BY / DISTINCT", "partial", "4", "Runner only."),
    "merge_join": Gap("Merge Join", "SQL JOIN", "partial", "4", "Runner only."),
    "aggregate": Gap("Aggregate", "SQL GROUP BY", "partial", "4", "Runner only."),
    "union_all": Gap("Union All", "SQL UNION ALL", "partial", "4", "Runner only."),
    "data_conversion": Gap("Data Conversion", "SQL CAST", "partial", "4", "Runner only."),
    "service_lookup": Gap(
        "Premium Service Lookup (Dataverse)",
        "Dataverse source with `key_filter` + LEFT JOIN step",
        "missing",
        "3 / 4",
        "`key_filter`: fetch only records whose key is in the step's values (batched "
        "`in` conditions), so per-row lookups become one set query; GUIDs compared "
        "case-insensitively.",
    ),
    "lookup_join": Gap(
        "Lookup returning many fields",
        "LEFT JOIN in a SQL step",
        "partial",
        "4",
        "Runner only (the destination `lookup:` mapping covers single-GUID text lookups).",
    ),
    "lookup": Gap(
        "SSIS Lookup (SQL Server)",
        "None",
        "missing",
        "-",
        "Needs a SQL Server source; out of scope for Dataverse-only jobs.",
    ),
    "dataverse_destination": Gap(
        "KingswaySoft Dataverse Destination",
        "Job destination -> WriteSpec -> write engine",
        "partial",
        "2 / 4",
        "Write engine exists (`d365 load`); runner converts each destination "
        "(DataverseDestination.to_write_spec).",
    ),
    "action_create": Gap("Action: Create", "`action: create`", "exists", "2", "Nothing."),
    "action_update": Gap("Action: Update", "`action: update`", "exists", "2", "Nothing."),
    "action_upsert": Gap("Action: Upsert", "`action: upsert`", "exists", "2", "Nothing."),
    "action_delete": Gap("Action: Delete", "`action: delete`", "exists", "2", "Nothing."),
    "match_primary_key": Gap(
        "Matching on primary key", "`match: {primary_key}`", "exists", "2", "Nothing."
    ),
    "match_alternate_key": Gap(
        "Matching on an alternate key", "`match: {alternate_key}`", "exists", "2", "Nothing."
    ),
    "match_fields": Gap(
        "Matching on chosen fields", "`match: {fields}` (pre-lookup)", "exists", "2", "Nothing."
    ),
    "match_none": Gap("No matching (create)", "-", "exists", "2", "Nothing."),
    "destination_output": Gap(
        "Destination output (SavedRecordId / IsNew) feeding later components",
        "Named destination exposes a table with `output:` columns",
        "missing",
        "4",
        "Write engine already returns each row's record id (executor Outcome.record_id); "
        "the runner must write the rows + ids back to SQLite and order later steps after it.",
    ),
    "error_redirect": Gap(
        "Error output redirected to another component",
        "`errors: {mode: redirect}` + `<name>_errors` table",
        "partial",
        "2 / 4",
        "rejected.csv exists; expose failed rows (+ ErrorMessage) as a table for later "
        "destinations.",
    ),
    "error_ignore": Gap(
        "Error disposition: ignore failure",
        "`errors: {mode: ignore}`",
        "missing",
        "4",
        "Small: count failures, do not stop (WriteSpec only has fail/redirect).",
    ),
    "disable_logic": Gap(
        "Tentatively disable plug-ins / workflows / auditing",
        "`options: disable_plugins / disable_workflows / disable_auditing`",
        "exists",
        "3",
        "Nothing. The table's custom plug-in steps, classic workflows and auditing are "
        "switched off around the writes and back on afterwards, also after a crash "
        "(`d365 runs restore-logic`). `bypass: [custom_sync, custom_async]` is the "
        "per-request alternative for plug-ins.",
    ),
    "bypass": Gap(
        "Bypass Power Automate (SuppressCallbackRegistrationExpanderJob)",
        "`options.bypass: [power_automate]`",
        "exists",
        "2",
        "Nothing.",
    ),
    "flat_file_destination": Gap(
        "Flat File Destination",
        "`destinations: {type: csv}`",
        "missing",
        "4",
        "Small: write a table to CSV (export code exists for queries).",
    ),
    "excel_destination": Gap(
        "Excel Destination (append)",
        "`destinations: {type: xlsx, mode: append}`",
        "missing",
        "4",
        "Write/append rows to a sheet with openpyxl (query export writes new files only).",
    ),
    "script": Gap(
        "Script Component (C#)",
        "None; rewrite as SQL steps (or a future plug-in step)",
        "missing",
        "-",
        "Rewrite each script by hand; see the extracted source next to the job.",
    ),
    "file_system_task": Gap(
        "File System Task (rename .partial -> final)",
        "`post: [{action: rename}]`",
        "missing",
        "4",
        "Small: run file actions after destinations; write files atomically instead.",
    ),
    "precedence": Gap(
        "Control-flow order (precedence constraints)",
        "`after:` between jobs",
        "missing",
        "4",
        "Run several jobs in dependency order (a pipeline file or `d365 run a.yaml b.yaml`).",
    ),
    "variables": Gap(
        "Package variables",
        "`vars:` bound as SQL parameters",
        "planned",
        "4",
        "Runner binds vars as :name parameters.",
    ),
    "row_count": Gap("Row Count", "Run record counts", "partial", "4", "Runner only."),
    "unknown": Gap("Other components", "None", "missing", "-", "Review case by case."),
    "sql_step": Gap(
        "Script Component placeholder from `d365 ssis export`",
        "The SQL step it carries",
        "exists",
        "-",
        "Nothing; the step is read back unchanged.",
    ),
    "copy_column": Gap("Copy Column", "SQL column alias", "partial", "4", "Runner only."),
    "character_map": Gap(
        "Character Map",
        "SQL upper() / lower() and the width / kana / byte-reversal functions",
        "partial",
        "4",
        "Simplified / Traditional Chinese mapping has no equivalent.",
    ),
    "audit": Gap(
        "Audit",
        "audit_columns transform",
        "partial",
        "4",
        "PackageID, VersionID and TaskId have no equivalent.",
    ),
    "fuzzy_lookup": Gap(
        "Fuzzy Lookup",
        "fuzzy_lookup transform (_Similarity, _Confidence, _Similarity_<column>)",
        "partial",
        "4",
        "Load the reference table as a source (a placeholder step is made for it).",
    ),
    "fuzzy_grouping": Gap(
        "Fuzzy Grouping",
        "fuzzy_group transform (_key_in, _key_out, _score, <column>_clean, _Similarity_<column>)",
        "exists",
        "4",
        "Nothing.",
    ),
    "scd": Gap(
        "Slowly Changing Dimension",
        "scd transform (fixed, changing and historical attributes; inferred members)",
        "partial",
        "4",
        "Load the dimension table as a source (a placeholder step is made for it); the "
        "OLE DB Commands the wizard adds after it become placeholders.",
    ),
    "data_profiling": Gap(
        "Data Profiling Task",
        "profile transform (or `d365 data-profile`)",
        "partial",
        "4",
        "Run a job with a profile step over the profiled table; the XML output file "
        "becomes a JSON profile.",
    ),
    "row_sampling": Gap("Row Sampling", "sample transform", "partial", "4", "Selected rows only."),
    "percentage_sampling": Gap(
        "Percentage Sampling", "sample transform", "partial", "4", "Selected rows only."
    ),
    "oledb_source": Gap(
        "OLE DB Source",
        "None (TODO with the query)",
        "missing",
        "-",
        "Needs a relational source type; export the rows to CSV meanwhile.",
    ),
    "ado_source": Gap(
        "ADO.NET Source",
        "None (TODO with the query)",
        "missing",
        "-",
        "Needs a relational source type; export the rows to CSV meanwhile.",
    ),
    "oledb_destination": Gap(
        "OLE DB Destination",
        "None (TODO with the table and mapping)",
        "missing",
        "-",
        "Needs a relational destination type; write a CSV meanwhile.",
    ),
    "ado_destination": Gap(
        "ADO.NET Destination",
        "None (TODO with the table and mapping)",
        "missing",
        "-",
        "Needs a relational destination type; write a CSV meanwhile.",
    ),
    "kingswaysoft_json": Gap(
        "KingswaySoft JSON components",
        "None (TODO with the captured settings)",
        "missing",
        "-",
        "Rebuild with a step or an external script.",
    ),
    "kingswaysoft_http": Gap(
        "KingswaySoft HTTP / REST components",
        "None (TODO with the captured settings)",
        "missing",
        "-",
        "Rebuild with an external script.",
    ),
    "kingswaysoft_other": Gap(
        "Other KingswaySoft components",
        "None (TODO with the captured settings)",
        "missing",
        "-",
        "Review by hand.",
    ),
}


def gap_for(feature: str) -> Gap:
    return CATALOGUE.get(
        feature, Gap(feature, "None", "missing", "-", "Not catalogued; review by hand.")
    )
